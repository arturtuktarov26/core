import asyncio
import json
import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Optional
from uuid import uuid4

from loguru import logger

from shared.base_service import BaseMicroservice
from shared.logger import setup_logger
from shared.settings import settings
from shared.schemas import (
    CallAudioOptions,
    ControlAction,
    ControlMessage,
    DialogueOutcome,
    EdsDialogueFinished,
    IncidentAnalysisRequest,
    NotificationResult,
    STTResult,
    TTSRequest,
    DialogStep,
)
from worker_mind.state_machine import DialogManager
from worker_mind.storage import DialogueStore
from worker_mind.utterance_buffer import UtteranceBuffer
from nats.js.errors import NotFoundError
from worker_mind.consts import (
    CRITICAL_WORDS,
    OPERATOR_WORDS,
    TURN_DELAY_LONG,
    TURN_DELAY_MEDIUM,
    TURN_DELAY_SHORT,
)


@dataclass
class PendingPlayback:
    playback_id: str
    outcome: Optional[DialogueOutcome]
    announces_status: bool = False
    started: bool = False


class MindService(BaseMicroservice):
    def __init__(self):
        super().__init__("Mind")
        self.nats_results = getattr(settings, "stt_nats_publish", "stt.results")
        self.nats_tts = getattr(settings, "tts_nats_listen", "tts.text")
        self.nats_calls = getattr(settings, "calls_nats_control", "calls.control")
        self.nats_queue = "mind.workers"

        self.dialog_manager = DialogManager()
        self._watchdog_task = None
        self._outbox_task = None
        self._outbox_ready = asyncio.Event()
        self.store = DialogueStore(settings.eds_dialogue_db)

        self.active_subscriptions = {}
        self.utterances: dict[str, UtteranceBuffer] = {}
        self.turn_timeouts = {}
        self.silence_timeouts = {}
        self.speech_start_timeouts = {}
        self.call_audio_options: dict[str, CallAudioOptions] = {}
        self.pending_playbacks: dict[str, PendingPlayback] = {}
        self.playback_timeouts: dict[str, asyncio.Task] = {}

    @staticmethod
    def _cancel_timeout(timeouts, call_id):
        task = timeouts.pop(call_id, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _save_dialogue(self, call_id: str, outcome: DialogueOutcome) -> None:
        state = self.dialog_manager.states.get(call_id)
        if state is None or state.step == DialogStep.FINISHED:
            return
        if state.notification:
            state.step = DialogStep.FINISHED
            return
        buffer = self.utterances.get(call_id)
        if buffer and buffer.pending:
            state.current_answer.append(buffer.consume())
        event = state.finish(outcome)
        self.store.save(event)
        state.step = DialogStep.FINISHED
        self._outbox_ready.set()

    async def _publish_dialogues(self) -> None:
        jetstream = self.nats_client.nc.jetstream()
        stream_ready = False
        while True:
            try:
                self._outbox_ready.clear()
                if not stream_ready:
                    try:
                        await jetstream.stream_info(settings.eds_dialogue_stream)
                    except NotFoundError:
                        await jetstream.add_stream(
                            name=settings.eds_dialogue_stream,
                            subjects=[settings.eds_dialogue_subject],
                        )
                    stream_ready = True

                pending = self.store.pending()
                for event_id, payload in pending:
                    event = EdsDialogueFinished.model_validate_json(payload)
                    dialogue = "\n".join(
                        f"{'Оператор' if message.role == 'assistant' else 'Заявитель'}: {message.text}"
                        for message in event.messages
                    )
                    request = IncidentAnalysisRequest(
                        call_id=event.call_id,
                        completed_dialogue=dialogue,
                    )
                    await jetstream.publish(
                        settings.eds_dialogue_subject,
                        request.model_dump_json().encode("utf-8"),
                        stream=settings.eds_dialogue_stream,
                        headers={"Nats-Msg-Id": event_id},
                    )
                    self.store.mark_sent(event_id)
                if pending:
                    continue
                await self._outbox_ready.wait()
            except Exception as error:
                stream_ready = False
                logger.warning("Ошибка отправки диалогов ЕДС: {}", type(error).__name__)
                await asyncio.sleep(2)

    async def _cleanup_call(self, call_id: str, reason: str = "unknown"):
        if (
            call_id not in self.dialog_manager.states
            and call_id not in self.active_subscriptions
            and call_id not in self.turn_timeouts
            and call_id not in self.silence_timeouts
            and call_id not in self.speech_start_timeouts
        ):
            return

        logger.info(f"[{call_id}] Очистка ресурсов. Причина: {reason}")

        self.utterances.pop(call_id, None)
        self.call_audio_options.pop(call_id, None)
        self._pop_playback(call_id)
        if call_id in self.turn_timeouts:
            self._cancel_timeout(self.turn_timeouts, call_id)
        if call_id in self.silence_timeouts:
            self._cancel_timeout(self.silence_timeouts, call_id)
        if call_id in self.speech_start_timeouts:
            self._cancel_timeout(self.speech_start_timeouts, call_id)
        if call_id in self.active_subscriptions:
            sub = self.active_subscriptions.pop(call_id)
            try:
                await sub.unsubscribe()
            except Exception as e:
                logger.warning(f"[{call_id}] Ошибка отписки от NATS: {e}")
        state = self.dialog_manager.states.pop(call_id, None)
        if state and state.notification:
            notification = state.notification
            outcome = {
                "completed": "played" if notification.playback_completed else "interrupted",
                "client_hangup": "interrupted",
                "service_shutdown": "interrupted",
                "watchdog_timeout": "timeout",
            }.get(reason, reason)
            await self._publish_notification(NotificationResult(
                call_id=call_id,
                ticket_number=notification.card.ticket_number,
                status=notification.card.status,
                outcome=outcome,
                playback_completed=notification.playback_completed,
            ))

    async def _publish_notification(self, result: NotificationResult) -> None:
        await self.nats_client.publish(
            settings.notification_result_subject, result.model_dump_json().encode()
        )

    async def _watchdog_loop(self):
        try:
            while True:
                await asyncio.sleep(60)
                now = time.time()
                stale_calls = []

                for call_id, state in self.dialog_manager.states.items():
                    if state.step != DialogStep.FINISHED and now - state.last_active > 180:
                        stale_calls.append(call_id)

                for call_id in stale_calls:
                    logger.error(
                        f"[{call_id}] Обнаружен зомби-звонок (нет связи > 3 мин). Принудительное удаление!"
                    )
                    self._save_dialogue(call_id, DialogueOutcome.TIMEOUT)
                    await self._send_control(call_id, ControlAction.TRANSFER_TO_OPERATOR)
                    await self._cleanup_call(call_id, reason="watchdog_timeout")
        except asyncio.CancelledError as e:
            logger.info(f"Watchdog остановлен: {e}")

    def _start_turn_timeout(self, call_id: str, delay: float = 3.0):
        if call_id in self.turn_timeouts:
            self.turn_timeouts[call_id].cancel()
        self.turn_timeouts[call_id] = asyncio.create_task(
            self._wait_turn(call_id, delay)
        )

    def _start_silence_timeout(self, call_id: str):
        if call_id in self.silence_timeouts:
            self.silence_timeouts[call_id].cancel()
        self.silence_timeouts[call_id] = asyncio.create_task(
            self._wait_silence(call_id, settings.mind_silence_timeout)
        )

    def _start_speech_start_timeout(self, call_id: str):
        if call_id in self.speech_start_timeouts:
            self.speech_start_timeouts[call_id].cancel()

        vad_hard_limit_seconds = (
            settings.vad_hard_limit_chunks * settings.stt_chunk / settings.stt_rate
        )
        delay = max(vad_hard_limit_seconds + 2.0, 8.0)
        self.speech_start_timeouts[call_id] = asyncio.create_task(
            self._wait_stt_after_speech_start(call_id, delay)
        )

    async def _wait_turn(self, call_id: str, delay: float):
        try:
            await asyncio.sleep(delay)
            await self._execute_dialog_step(
                call_id, self.dialog_manager.process_complete_answer
            )
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception(
                f"[{call_id}] Критическая ошибка в фоновой задаче _wait_turn"
            )
        finally:
            if self.turn_timeouts.get(call_id) is asyncio.current_task():
                self.turn_timeouts.pop(call_id, None)

    async def _wait_silence(self, call_id: str, delay: float):
        try:
            await asyncio.sleep(delay)
            await self._execute_dialog_step(
                call_id, self.dialog_manager.process_silence
            )
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception(
                f"[{call_id}] Критическая ошибка в фоновой задаче _wait_silence"
            )
        finally:
            if self.silence_timeouts.get(call_id) is asyncio.current_task():
                self.silence_timeouts.pop(call_id, None)

    async def _wait_stt_after_speech_start(self, call_id: str, delay: float):
        try:
            await asyncio.sleep(delay)

            state = self.dialog_manager.states.get(call_id)
            if not state or state.step == DialogStep.FINISHED:
                return

            buffer = self.utterances.get(call_id)
            if buffer and buffer.pending:
                # Missing audio must not become a confirmed, truncated answer.
                state.current_answer.append(buffer.consume())
                state.consume_answer()
                await self._execute_dialog_step(call_id, self.dialog_manager.process_silence)
                return

            if state.current_answer:
                logger.warning(
                    f"[{call_id}] No STT result after speech start; processing buffered answer."
                )
                await self._execute_dialog_step(
                    call_id, self.dialog_manager.process_complete_answer
                )
            elif call_id not in self.pending_playbacks:
                logger.warning(
                    f"[{call_id}] No STT result after speech start; asking silence prompt."
                )
                await self._execute_dialog_step(
                    call_id, self.dialog_manager.process_silence
                )
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception(
                f"[{call_id}] Critical error in background task _wait_stt_after_speech_start"
            )
        finally:
            task = self.speech_start_timeouts.get(call_id)
            if task is asyncio.current_task():
                self.speech_start_timeouts.pop(call_id, None)

    def _pop_playback(self, call_id: str) -> Optional[PendingPlayback]:
        self._cancel_timeout(self.playback_timeouts, call_id)
        return self.pending_playbacks.pop(call_id, None)

    async def _stop_playback(self, call_id: str) -> None:
        playback = self._pop_playback(call_id)
        if playback:
            await self._send_control(call_id, ControlAction.STOP_PLAYBACK, playback.playback_id)

    def _start_playback_timeout(self, call_id: str, playback_id: str, delay: float) -> None:
        self._cancel_timeout(self.playback_timeouts, call_id)
        self.playback_timeouts[call_id] = asyncio.create_task(
            self._wait_playback(call_id, playback_id, delay)
        )

    async def _wait_playback(self, call_id: str, playback_id: str, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            await self._handle_playback_event(
                ControlMessage(
                    action=ControlAction.PLAYBACK_FAILED,
                    extra={"reason": "timeout"},
                    call_id=call_id,
                    playback_id=playback_id,
                )
            )
        except Exception:
            logger.exception("[{}] Ошибка обработки тайм-аута проигрывания", call_id)

    async def _handle_playback_event(self, control: ControlMessage) -> None:
        call_id = control.call_id
        playback = self.pending_playbacks.get(call_id)
        if playback is None or playback.playback_id != control.playback_id:
            return

        if control.action == ControlAction.PLAYBACK_STARTED:
            if not playback.started:
                playback.started = True
                self._start_playback_timeout(
                    call_id, playback.playback_id, settings.mind_playback_finish_timeout
                )
            return

        if control.action == ControlAction.PLAYBACK_FAILED:
            self._pop_playback(call_id)
            logger.warning("[{}] Ошибка проигрывания {}", call_id, playback.playback_id)
            try:
                self._save_dialogue(call_id, DialogueOutcome.TRANSFERRED)
            except sqlite3.Error:
                logger.exception("[{}] Не удалось сохранить диалог ЕДС", call_id)
            try:
                await self._send_control(call_id, ControlAction.STOP_PLAYBACK, playback.playback_id)
            except Exception:
                logger.exception("[{}] Не удалось отправить команду остановки аудио", call_id)
            try:
                if call_id in self.dialog_manager.states:
                    await self._send_control(call_id, ControlAction.TRANSFER_TO_OPERATOR)
            finally:
                reason = control.extra.get("reason")
                if reason not in ("timeout", "tts_failed"):
                    reason = "playback_failed"
                await self._cleanup_call(call_id, reason=reason)
            return

        self._pop_playback(call_id)
        state = self.dialog_manager.states.get(call_id)
        if state and state.notification and playback.announces_status:
            state.notification.playback_completed = True
        if playback.outcome:
            await self._finish_call(call_id, playback.outcome)
        elif call_id not in self.speech_start_timeouts and call_id not in self.turn_timeouts:
            self._start_silence_timeout(call_id)

    async def handle_control(self, msg) -> None:
        try:
            payload_dict = json.loads(msg.data.decode("utf-8"))
            control = ControlMessage(**payload_dict)
            action = control.action
            call_id = control.call_id

            if action == ControlAction.START_CALL:
                if call_id in self.active_subscriptions:
                    logger.warning(
                        f"[{call_id}] Вызов уже обрабатывается этим контейнером."
                    )
                    return

                try:
                    options, card = CallAudioOptions.from_start(control.extra)
                except ValueError:
                    logger.warning("[{}] Некорректные данные start_call", call_id)
                    if control.extra.get("scenario") == "ticket_status":
                        await self._publish_notification(
                            NotificationResult(call_id=call_id, outcome="invalid_payload")
                        )
                    return
                personal_topic = f"{self.nats_results}.{call_id}"
                logger.info(
                    f"[{call_id}] Новый звонок. Прослушка STT: '{personal_topic}'"
                )

                sub = await self.nats_client.subscribe(
                    subject=personal_topic, callback=self.handle_stt_result
                )
                self.active_subscriptions[call_id] = sub
                self.call_audio_options[call_id] = options
                if settings.enable_utterance_buffer:
                    self.utterances[call_id] = UtteranceBuffer()

                await self._execute_dialog_step(
                    call_id, self.dialog_manager.process_start, card
                )

            elif action == ControlAction.USER_SPEECH_START:
                state = self.dialog_manager.states.get(call_id)
                if state is None or state.step == DialogStep.FINISHED:
                    return
                playback = self.pending_playbacks.get(call_id)
                if playback and control.playback_id and control.playback_id != playback.playback_id:
                    return
                buffer = self.utterances.get(call_id)
                utterance_id = control.extra.get("utterance_id")
                if buffer and utterance_id and not buffer.start(utterance_id):
                    return
                state.last_active = time.time()
                if call_id in self.silence_timeouts:
                    self._cancel_timeout(self.silence_timeouts, call_id)

                if call_id in self.turn_timeouts:
                    logger.info(
                        f"[{call_id}] Пользователь начал говорить. Отмена таймера ответа."
                    )
                    self._cancel_timeout(self.turn_timeouts, call_id)

                self._start_speech_start_timeout(call_id)
                options = self.call_audio_options.get(call_id)
                if options and options.barge_in:
                    await self._stop_playback(call_id)

            elif action in (
                ControlAction.PLAYBACK_STARTED,
                ControlAction.PLAYBACK_FINISHED,
                ControlAction.PLAYBACK_FAILED,
            ):
                await self._handle_playback_event(control)

            elif action == ControlAction.STOP_CALL:
                logger.info(f"[{call_id}] Получена команда завершения звонка.")
                self._save_dialogue(call_id, DialogueOutcome.CALLER_HANGUP)
                await self._cleanup_call(call_id, reason="client_hangup")

        except Exception:
            logger.exception("Ошибка при обработке управляющего сообщения (control)")

    async def handle_stt_result(self, msg) -> None:
        try:
            payload_dict = json.loads(msg.data.decode("utf-8"))
            stt_result = STTResult(**payload_dict)
            call_id = stt_result.call_id
            text = stt_result.text.strip()

            state_obj = self.dialog_manager.states.get(call_id)
            if state_obj is None or state_obj.step == DialogStep.FINISHED:
                return

            buffer = self.utterances.get(call_id)
            if buffer and stt_result.utterance_id:
                if not buffer.add(stt_result):
                    return
                state_obj.last_active = time.time()
                self._cancel_timeout(self.turn_timeouts, call_id)
                self._cancel_timeout(self.silence_timeouts, call_id)
                if not buffer.complete:
                    if set(re.findall(r"[а-яё]+", text.lower())) & (CRITICAL_WORDS | OPERATOR_WORDS):
                        state_obj.current_answer.append(buffer.consume())
                        await self._execute_dialog_step(call_id, self.dialog_manager.process_complete_answer)
                    else:
                        self._start_speech_start_timeout(call_id)
                    return
                text = buffer.consume()

            self._cancel_timeout(self.speech_start_timeouts, call_id)
            self._cancel_timeout(self.silence_timeouts, call_id)

            if not text:
                logger.info(f"[{call_id}] STT вернул пустой текст.")
                if state_obj.current_answer:
                    if call_id in self.silence_timeouts:
                        self._cancel_timeout(self.silence_timeouts, call_id)
                    await self._execute_dialog_step(
                        call_id, self.dialog_manager.process_complete_answer
                    )
                elif call_id not in self.pending_playbacks:
                    self._start_silence_timeout(call_id)
                return

            state_obj.current_answer.append(text)
            state_obj.last_active = time.time()

            if state_obj.step in [
                DialogStep.ADDRESS,
                DialogStep.NAME,
                DialogStep.CONFIRM_ADDRESS,
            ]:
                turn_delay = TURN_DELAY_LONG
            elif state_obj.step == DialogStep.WHAT_HAPPENED:
                turn_delay = TURN_DELAY_MEDIUM
            else:
                turn_delay = TURN_DELAY_SHORT
            self._start_turn_timeout(call_id, turn_delay)

        except Exception:
            logger.exception("Ошибка при обработке результата STT")

    async def _send_control(
        self, call_id: str, action: ControlAction, playback_id: Optional[str] = None
    ) -> None:
        message = ControlMessage(action=action, call_id=call_id, playback_id=playback_id)
        await self.nats_client.publish(self.nats_calls, message.model_dump_json().encode())

    async def _finish_call(self, call_id: str, outcome: DialogueOutcome) -> None:
        if call_id not in self.dialog_manager.states:
            return
        action = (
            ControlAction.DISCONNECT
            if outcome == DialogueOutcome.COMPLETED
            else ControlAction.TRANSFER_TO_OPERATOR
        )
        try:
            await self._send_control(call_id, action)
        finally:
            await self._cleanup_call(call_id, reason=outcome.value)

    async def _request_playback(
        self, call_id: str, text: str, outcome: Optional[DialogueOutcome], announces_status: bool
    ) -> None:
        self._cancel_timeout(self.turn_timeouts, call_id)
        self._cancel_timeout(self.silence_timeouts, call_id)
        try:
            await self._stop_playback(call_id)
        except Exception:
            logger.exception("[{}] Не удалось отправить команду остановки аудио", call_id)
        if call_id not in self.dialog_manager.states:
            return

        playback_id = uuid4().hex
        self.pending_playbacks[call_id] = PendingPlayback(playback_id, outcome, announces_status)
        self._start_playback_timeout(call_id, playback_id, settings.mind_playback_start_timeout)
        state = self.dialog_manager.states[call_id]
        request = TTSRequest(
            call_id=call_id,
            text=text,
            playback_id=playback_id,
            scenario="ticket_status" if state.notification else "registration",
        )
        try:
            await self.nats_client.publish(self.nats_tts, request.model_dump_json().encode())
        except Exception:
            logger.exception("[{}] Не удалось отправить запрос TTS", call_id)
            await self._handle_playback_event(
                ControlMessage(
                    action=ControlAction.PLAYBACK_FAILED,
                    call_id=call_id,
                    playback_id=playback_id,
                )
            )

    async def _execute_dialog_step(self, call_id: str, processor_func, *args):
        state = self.dialog_manager.states.get(call_id)
        if processor_func != self.dialog_manager.process_start and (
            state is None or state.step == DialogStep.FINISHED
        ):
            return
        result = processor_func(call_id, *args)

        if result.outcome:
            try:
                self._save_dialogue(call_id, result.outcome)
            except sqlite3.Error:
                logger.error("[{}] Не удалось сохранить диалог ЕДС", call_id)
                await self._send_control(call_id, ControlAction.TRANSFER_TO_OPERATOR)
                await self._cleanup_call(call_id, reason="storage_error")
                return
            self._cancel_timeout(self.turn_timeouts, call_id)
            self._cancel_timeout(self.silence_timeouts, call_id)
            self._cancel_timeout(self.speech_start_timeouts, call_id)

        if result.reply_text:
            options = self.call_audio_options.get(call_id)
            if options and options.playback_events:
                await self._request_playback(
                    call_id, result.reply_text, result.outcome, result.announces_status
                )
                return
            request = TTSRequest(call_id=call_id, text=result.reply_text)
            await self.nats_client.publish(self.nats_tts, request.model_dump_json().encode())

        if result.outcome:
            if result.reply_text:
                await asyncio.sleep(min(len(result.reply_text) * 0.08 + 1.0, 5.0))
            await self._finish_call(call_id, result.outcome)
        elif result.reply_text:
            self._start_silence_timeout(call_id)

    async def setup(self) -> None:
        self._outbox_task = self._loop.create_task(self._publish_dialogues())
        self._watchdog_task = self._loop.create_task(self._watchdog_loop())
        await self.nats_client.subscribe(
            subject=self.nats_calls,
            callback=self.handle_control,
            queue=self.nats_queue,
        )

    async def shutdown(self) -> None:
        if self._watchdog_task:
            self._watchdog_task.cancel()

        if self._outbox_task:
            self._outbox_task.cancel()
            await asyncio.gather(self._outbox_task, return_exceptions=True)

        active_calls = list(self.active_subscriptions.keys())
        for call_id in active_calls:
            self._save_dialogue(call_id, DialogueOutcome.INTERRUPTED)
            await self._cleanup_call(call_id, reason="service_shutdown")

        await super().shutdown()


async def main():
    setup_logger(settings.logging_level, "data/logs/mind.log")
    service = MindService()
    await service.run()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.warning("Остановка по сигналу пользователя (Ctrl+C)")
