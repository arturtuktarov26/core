import asyncio
import json
import time

from loguru import logger

from shared.base_service import BaseMicroservice
from shared.logger import setup_logger
from shared.settings import settings
from shared.schemas import (
    ControlAction,
    ControlMessage,
    IncidentAnalysisRequest,
    STTResult,
    TTSRequest,
    DialogStep,
)
from worker_mind.state_machine import DialogManager
from worker_mind.consts import (
    TURN_DELAY_LONG,
    TURN_DELAY_MEDIUM,
    TURN_DELAY_SHORT,
)


class MindService(BaseMicroservice):
    def __init__(self):
        super().__init__("Mind")
        self.nats_results = getattr(settings, "stt_nats_publish", "stt.results")
        self.nats_tts = getattr(settings, "tts_nats_listen", "tts.text")
        self.nats_calls = getattr(settings, "calls_nats_control", "calls.control")
        self.nats_queue = "mind.workers"

        self.dialog_manager = DialogManager()
        self._watchdog_task = None

        self.active_subscriptions = {}
        self.turn_timeouts = {}
        self.silence_timeouts = {}
        self.speech_start_timeouts = {}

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

        if call_id in self.turn_timeouts:
            self.turn_timeouts.pop(call_id).cancel()
        if call_id in self.silence_timeouts:
            self.silence_timeouts.pop(call_id).cancel()
        if call_id in self.speech_start_timeouts:
            self.speech_start_timeouts.pop(call_id).cancel()
        if call_id in self.active_subscriptions:
            sub = self.active_subscriptions.pop(call_id)
            try:
                await sub.unsubscribe()
            except Exception as e:
                logger.warning(f"[{call_id}] Ошибка отписки от NATS: {e}")
        self.dialog_manager.remove_state(call_id)

    async def _watchdog_loop(self):
        try:
            while True:
                await asyncio.sleep(60)
                now = time.time()
                stale_calls = []

                for call_id, state in self.dialog_manager.states.items():
                    if now - state.last_active > 180:
                        stale_calls.append(call_id)

                for call_id in stale_calls:
                    logger.error(
                        f"[{call_id}] Обнаружен зомби-звонок (нет связи > 3 мин). Принудительное удаление!"
                    )
                    msg = ControlMessage(
                        action=ControlAction.DISCONNECT, call_id=call_id
                    )
                    await self.nats_client.publish(
                        self.nats_calls,
                        msg.model_dump_json().encode("utf-8"),
                    )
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

    async def _wait_stt_after_speech_start(self, call_id: str, delay: float):
        try:
            await asyncio.sleep(delay)

            state = self.dialog_manager.states.get(call_id)
            if not state or state.step == DialogStep.FINISHED:
                return

            if state.current_answer:
                logger.warning(
                    f"[{call_id}] No STT result after speech start; processing buffered answer."
                )
                await self._execute_dialog_step(
                    call_id, self.dialog_manager.process_complete_answer
                )
            else:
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

                personal_topic = f"{self.nats_results}.{call_id}"
                logger.info(
                    f"[{call_id}] Новый звонок. Прослушка STT: '{personal_topic}'"
                )

                sub = await self.nats_client.subscribe(
                    subject=personal_topic, callback=self.handle_stt_result
                )
                self.active_subscriptions[call_id] = sub

                self.dialog_manager.get_state(call_id)
                await self._execute_dialog_step(
                    call_id, self.dialog_manager.process_start
                )

            elif action == ControlAction.USER_SPEECH_START:
                if call_id in self.silence_timeouts:
                    self.silence_timeouts.pop(call_id).cancel()

                if call_id in self.turn_timeouts:
                    logger.info(
                        f"[{call_id}] Пользователь начал говорить. Отмена таймера ответа."
                    )
                    self.turn_timeouts.pop(call_id).cancel()

                self._start_speech_start_timeout(call_id)

            elif action == ControlAction.STOP_CALL:
                logger.info(f"[{call_id}] Получена команда завершения звонка.")
                await self._cleanup_call(call_id, reason="client_hangup")

        except Exception:
            logger.exception("Ошибка при обработке управляющего сообщения (control)")

    async def handle_stt_result(self, msg) -> None:
        try:
            payload_dict = json.loads(msg.data.decode("utf-8"))
            stt_result = STTResult(**payload_dict)
            call_id = stt_result.call_id
            text = stt_result.text.strip()

            if call_id in self.speech_start_timeouts:
                self.speech_start_timeouts.pop(call_id).cancel()

            if call_id in self.silence_timeouts:
                self.silence_timeouts.pop(call_id).cancel()

            state_obj = self.dialog_manager.get_state(call_id)
            if state_obj.step == DialogStep.FINISHED:
                return

            if not text:
                logger.info(f"[{call_id}] STT вернул пустой текст.")
                if state_obj.current_answer:
                    if call_id in self.silence_timeouts:
                        self.silence_timeouts.pop(call_id).cancel()
                    await self._execute_dialog_step(
                        call_id, self.dialog_manager.process_complete_answer
                    )
                else:
                    self._start_silence_timeout(call_id)
                return

            self.dialog_manager.append_text(call_id, text)

            if state_obj.step in [
                DialogStep.ADDRESS,
                DialogStep.NAME,
                DialogStep.CONFIRM_ADDRESS,
            ]:
                turn_delay = TURN_DELAY_LONG
            elif state_obj.step in [DialogStep.WHAT_HAPPENED, DialogStep.ADD_INFO]:
                turn_delay = TURN_DELAY_MEDIUM
            else:
                turn_delay = TURN_DELAY_SHORT
            self._start_turn_timeout(call_id, turn_delay)

        except Exception:
            logger.exception("Ошибка при обработке результата STT")

    async def _execute_dialog_step(self, call_id: str, processor_func):
        result = processor_func(call_id)

        if not any(
            [
                result["reply_text"],
                result["transfer_to_operator"],
                result["completed_dialogue"],
            ]
        ):
            return

        if result.get("full_answer"):
            logger.success(f"[{call_id}] Ответ: '{result['full_answer']}'")

        if result["transfer_to_operator"]:
            if result["reply_text"]:
                logger.info(f"[{call_id}] Бот: {result['reply_text']}")
                tts_req = TTSRequest(call_id=call_id, text=result["reply_text"])
                await self.nats_client.publish(
                    self.nats_tts,
                    tts_req.model_dump_json().encode("utf-8"),
                )
                sleep_time = min(len(result["reply_text"]) * 0.08 + 1.0, 5.0)
                await asyncio.sleep(sleep_time)

            logger.warning(
                f"[{call_id}] Угроза жизни/Запрос оператора! Выполняю перевод..."
            )
            msg = ControlMessage(
                action=ControlAction.TRANSFER_TO_OPERATOR, call_id=call_id
            )
            await self.nats_client.publish(
                self.nats_calls,
                msg.model_dump_json().encode("utf-8"),
            )
            await self._cleanup_call(call_id, reason="transfer_to_operator")
            return

        if result["reply_text"]:
            logger.info(f"[{call_id}] Бот: {result['reply_text']}")
            tts_req = TTSRequest(call_id=call_id, text=result["reply_text"])
            await self.nats_client.publish(
                self.nats_tts,
                tts_req.model_dump_json().encode("utf-8"),
            )
            self._start_silence_timeout(call_id)

        if result["completed_dialogue"]:
            logger.success(f"[{call_id}] Диалог завершён:\n{result['completed_dialogue']}")
            analysis_request = IncidentAnalysisRequest(
                call_id=call_id,
                completed_dialogue=result["completed_dialogue"],
            )
            await self.nats_client.publish(
                "incidents.new",
                analysis_request.model_dump_json().encode("utf-8"),
            )

            if call_id in self.active_subscriptions:
                sub = self.active_subscriptions.pop(call_id)
                try:
                    await sub.unsubscribe()
                except Exception:
                    pass

            if call_id in self.silence_timeouts:
                self.silence_timeouts.pop(call_id).cancel()
            if call_id in self.speech_start_timeouts:
                self.speech_start_timeouts.pop(call_id).cancel()

            if result.get("reply_text"):
                sleep_time = min(len(result["reply_text"]) * 0.08 + 1.0, 5.0)
                logger.debug(
                    f"[{call_id}] Жду {round(sleep_time, 1)}с, чтобы бот договорил прощание..."
                )
                await asyncio.sleep(sleep_time)

            msg = ControlMessage(action=ControlAction.DISCONNECT, call_id=call_id)
            await self.nats_client.publish(
                self.nats_calls,
                msg.model_dump_json().encode("utf-8"),
            )
            await self._cleanup_call(call_id, reason="form_completed")

    async def setup(self) -> None:
        self._watchdog_task = self._loop.create_task(self._watchdog_loop())
        await self.nats_client.subscribe(
            subject=self.nats_calls,
            callback=self.handle_control,
            queue=self.nats_queue,
        )

    async def shutdown(self) -> None:
        if self._watchdog_task:
            self._watchdog_task.cancel()

        active_calls = list(self.active_subscriptions.keys())
        for call_id in active_calls:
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
