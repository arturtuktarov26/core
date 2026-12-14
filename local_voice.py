"""Use the laptop microphone and speakers as a gateway for a test call."""

import argparse
import asyncio
import json
from uuid import uuid4


async def run(barge_in: bool, card: dict | None = None) -> bool:
    import nats
    import numpy as np
    import sounddevice as sd
    from nats.errors import NoRespondersError, TimeoutError as NatsTimeoutError

    from shared.schemas import (
        AudioMetadata,
        ControlAction,
        ControlMessage,
        IncidentAnalysisRequest,
        NotificationResult,
        STTResult,
    )
    from shared.settings import settings

    sd.check_input_settings(channels=1, dtype="int16", samplerate=settings.stt_rate)
    sd.check_output_settings(channels=1, dtype="int16", samplerate=settings.tts_sample_rate)

    call_id = f"mic-{uuid4().hex}"
    controls = settings.calls_nats_control
    options = {"playback_events": True, "barge_in": barge_in}
    result_subject = settings.eds_dialogue_subject
    if card is not None:
        options.update(scenario="ticket_status", payload=card)
        result_subject = settings.notification_result_subject
    playing_id = None
    stopped_ids = set()
    first_prompt = asyncio.Event()
    call_finished = asyncio.Event()
    result_received = asyncio.Event()
    successful = False
    start_sent = False
    call_accepted = False
    finished_by_service = False

    async def on_closed():
        call_finished.set()
        first_prompt.set()

    nc = await nats.connect(
        servers=[settings.nats_url], allow_reconnect=False, closed_cb=on_closed
    )

    def control_payload(action, playback_id=None, extra=None):
        return ControlMessage(
            call_id=call_id, action=action, playback_id=playback_id, extra=extra or {}
        ).model_dump_json().encode()

    async def on_control(msg):
        nonlocal finished_by_service
        control = ControlMessage.model_validate_json(msg.data)
        if control.call_id != call_id:
            return
        if control.action == ControlAction.STOP_PLAYBACK and control.playback_id:
            stopped_ids.add(control.playback_id)
            if control.playback_id == playing_id:
                sd.stop()
                print("Проигрывание остановлено.", flush=True)
        elif control.action in (ControlAction.DISCONNECT, ControlAction.TRANSFER_TO_OPERATOR):
            finished_by_service = True
            print(f"Исход звонка: {control.action.value}", flush=True)
            call_finished.set()
            first_prompt.set()

    async def on_audio(msg):
        nonlocal playing_id
        header, pcm = msg.data.split(b"\n", 1)
        meta = AudioMetadata.model_validate_json(header)
        playback_id = meta.playback_id
        if playback_id in stopped_ids or call_finished.is_set():
            return

        playing_id = playback_id
        try:
            samples = np.frombuffer(pcm, dtype="<i2")
            sd.play(samples, samplerate=meta.extra["sample_rate"])
            await nc.publish(controls, control_payload(ControlAction.PLAYBACK_STARTED, playback_id))
            first_prompt.set()
            await asyncio.to_thread(sd.wait)
        except Exception as error:
            print(f"Ошибка проигрывания: {error}", flush=True)
            sd.stop()
            await nc.publish(controls, control_payload(ControlAction.PLAYBACK_FAILED, playback_id))
        else:
            await nc.publish(controls, control_payload(ControlAction.PLAYBACK_FINISHED, playback_id))
        finally:
            playing_id = None

    async def on_text(msg):
        text = STTResult.model_validate_json(msg.data).text
        if text:
            print(f"Абонент: {text}", flush=True)

    async def on_result(msg):
        nonlocal successful
        if card is not None:
            result = NotificationResult.model_validate_json(msg.data)
            if result.call_id != call_id:
                return
            print(f"Результат уведомления: {result.outcome}", flush=True)
            successful = result.outcome == "played"
        else:
            dialogue = IncidentAnalysisRequest.model_validate_json(msg.data)
            if dialogue.call_id != call_id:
                return
            successful = True
        result_received.set()

    try:
        await nc.subscribe(controls, cb=on_control)
        await nc.subscribe(f"{settings.tts_nats_publish}.{call_id}", cb=on_audio)
        await nc.subscribe(f"{settings.stt_nats_publish}.{call_id}", cb=on_text)
        await nc.subscribe(result_subject, cb=on_result)
        await nc.flush()

        print(f"Локальный звонок {call_id}. Ctrl+C для выхода.", flush=True)
        with sd.RawInputStream(
            samplerate=settings.stt_rate, blocksize=settings.stt_chunk, channels=1, dtype="int16"
        ) as microphone:
            start_sent = True
            try:
                reply = await nc.request(
                    controls,
                    control_payload(
                        ControlAction.START_CALL,
                        extra=options,
                    ),
                    timeout=5,
                )
            except (NoRespondersError, NatsTimeoutError) as error:
                raise RuntimeError(
                    "VAD не подтвердил звонок. Проверьте запуск голосовых сервисов."
                ) from error
            response = json.loads(reply.data)
            if response.get("error") == "invalid_payload":
                raise RuntimeError("Проверьте номер заявки и текст статуса.")
            if response.get("status") != "ok" or not response.get("audio_topic"):
                raise RuntimeError("VAD не сообщил канал для входящего аудио.")
            audio_input = response["audio_topic"]
            call_accepted = True

            async def send_audio():
                while not call_finished.is_set():
                    pcm, overflow = await asyncio.to_thread(microphone.read, settings.stt_chunk)
                    if call_finished.is_set():
                        return
                    if overflow:
                        print("Микрофон пропустил часть звука.", flush=True)
                    meta = AudioMetadata(call_id=call_id, playback_id=playing_id)
                    packet = meta.model_dump_json().encode() + b"\n" + bytes(pcm)
                    await nc.publish(audio_input, packet)

            capture = asyncio.create_task(send_audio())
            try:
                try:
                    await asyncio.wait_for(
                        first_prompt.wait(), settings.mind_playback_start_timeout + 5
                    )
                except asyncio.TimeoutError as error:
                    raise RuntimeError("Бот не начал разговор. Проверьте Mind, TTS и их логи.") from error
                await asyncio.shield(capture)
            finally:
                call_finished.set()
                await capture
    finally:
        sd.stop()
        try:
            if not nc.is_closed:
                if start_sent and not finished_by_service:
                    await nc.publish(controls, control_payload(ControlAction.STOP_CALL))
                    await nc.flush()
                if call_accepted and not result_received.is_set():
                    try:
                        await asyncio.wait_for(result_received.wait(), timeout=5)
                    except asyncio.TimeoutError:
                        pass
        finally:
            await nc.close()

    if result_received.is_set():
        print(f"Результат {call_id} получен на {result_subject}.", flush=True)
    else:
        print(
            f"Публикация результата {call_id} на {result_subject} не подтверждена.",
            flush=True,
        )
    return successful


def main():
    parser = argparse.ArgumentParser(description="Тестовый звонок с микрофона через NATS")
    parser.add_argument("--barge-in", action="store_true", help="перебивать бота, используя наушники")
    parser.add_argument("--scenario", choices=["registration", "ticket_status"], default="registration")
    parser.add_argument("--ticket-number")
    parser.add_argument("--status")
    args = parser.parse_args()
    card = None
    if args.scenario == "ticket_status":
        card = {
            "ticket_number": args.ticket_number if args.ticket_number is not None else "001234",
            "status": args.status if args.status is not None else "В работе",
        }
    elif args.ticket_number is not None or args.status is not None:
        parser.error("Укажите --scenario ticket_status для передачи карточки")
    try:
        if not asyncio.run(run(args.barge_in, card)):
            raise SystemExit(1)
    except KeyboardInterrupt:
        pass
    except RuntimeError as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    main()
