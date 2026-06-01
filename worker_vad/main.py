import asyncio
import json
import time

import numpy as np
from loguru import logger

from shared.base_service import BaseMicroservice
from shared.logger import setup_logger
from shared.settings import settings
from shared.schemas import ControlAction, ControlMessage, AudioMetadata
from worker_vad.vad import VADModule


class VADService(BaseMicroservice):
    def __init__(self):
        super().__init__("VAD")
        self.nats_control = getattr(settings, "calls_nats_control", "calls.control")
        self.nats_publish = settings.vad_nats_publish
        self.nats_queue = settings.vad_nats_queue

        self.vad_module = VADModule()
        self.vad_module.on_speech_detected_callback = self.on_speech_detected
        self.vad_module.on_speech_start_callback = self.on_speech_start

        self.active_subscriptions = {}  # call_id -> NATS Subscription

    def on_speech_start(self, meta: AudioMetadata) -> None:
        msg = ControlMessage(
            action=ControlAction.USER_SPEECH_START, call_id=meta.call_id
        )
        self.publish_sync(self.nats_control, msg.model_dump_json().encode("utf-8"))
        logger.debug(f"[{meta.call_id}] Сигнал начало речи передан в Mind")

    def on_speech_detected(
        self, full_speech: np.ndarray, meta: AudioMetadata, reason: str
    ) -> None:
        meta.vad_detected_at = time.time()
        meta.vad_reason = reason

        payload_meta = meta.model_dump_json().encode("utf-8")
        payload = payload_meta + b"\n" + full_speech.tobytes()

        logger.success(
            f"[{meta.call_id}] Отправлено в STT [{reason}]: "
            f"{round(len(full_speech) / settings.stt_rate, 2)}с (Размер: {len(payload) // 1024}КБ)"
        )

        self.publish_sync(self.nats_publish, payload)

    async def handle_control_message(self, msg) -> None:
        try:
            payload_dict = json.loads(msg.data.decode("utf-8"))
            control = ControlMessage(**payload_dict)
            action = control.action
            call_id = control.call_id

            if action == ControlAction.START_CALL:
                personal_topic = f"audio.in.{call_id}"

                if call_id in self.active_subscriptions:
                    logger.warning(
                        f"[{call_id}] Вызов уже обрабатывается этим контейнером."
                    )
                else:
                    logger.info(
                        f"[{call_id}] Принят вызов. Создана прямая подписка на: {personal_topic}"
                    )
                    sub = await self.nats_client.subscribe(
                        subject=personal_topic, callback=self.handle_audio_message
                    )
                    self.active_subscriptions[call_id] = sub
                if msg.reply:
                    reply_payload = json.dumps(
                        {"status": "ok", "audio_topic": personal_topic}
                    ).encode("utf-8")
                    await self.nats_client.publish(msg.reply, reply_payload)

            elif action in [ControlAction.STOP_CALL, ControlAction.DISCONNECT]:
                logger.info(f"[{call_id}] Завершение вызова по команде ({action}).")

                if call_id in self.active_subscriptions:
                    sub = self.active_subscriptions.pop(call_id)
                    await sub.unsubscribe()

                self.vad_module.remove_state(call_id)

                if msg.reply:
                    await self.nats_client.publish(msg.reply, b'{"status": "ok"}')

            elif action == ControlAction.MUTE_VAD:
                duration = float(control.extra.get("duration", 0.0))
                if duration > 0:
                    state = self.vad_module._get_state(call_id)
                    state.ignore_until = (
                        time.time() + duration + 0.3
                    )  # на сетевые задержки
                    logger.info(
                        f"[{call_id}] VAD отключен на {round(duration, 2)}с (звучит синтез)"
                    )

        except Exception as e:
            logger.error(f"Ошибка при обработке control-сообщения: {e}")

    async def handle_audio_message(self, msg) -> None:
        try:
            # split_data = msg.data.split(b"\n", 1)
            split_data = ['']

            topic_parts = msg.subject.split(".")
            call_id = topic_parts[-1] if len(topic_parts) >= 3 else "default"

            if len(split_data) == 2:
                meta_bytes, audio_bytes = split_data
                meta_dict = json.loads(meta_bytes.decode("utf-8"))
                meta = AudioMetadata(**meta_dict)
                meta.call_id = call_id
            else:
                meta = AudioMetadata(call_id=call_id)
                audio_bytes = msg.data

            meta.received_at = time.time()

            audio_bytes = audio_bytes[: len(audio_bytes) & ~1]
            audio_int16 = np.frombuffer(audio_bytes, dtype=np.int16)

            try:
                audio_float32 = audio_int16.astype(np.float32) / 32768.0
            except ValueError:
                return

            self.vad_module.audio_queue.put((audio_float32, meta))

        except Exception as e:
            logger.error(f"Ошибка при обработке входящего аудио (VAD): {e}")

    async def setup(self) -> None:
        self.vad_module.start_worker()
        await self.nats_client.subscribe(
            subject=self.nats_control,
            callback=self.handle_control_message,
            queue=self.nats_queue,
        )

    async def shutdown(self) -> None:
        self.vad_module.stop_worker()

        for call_id, sub in list(self.active_subscriptions.items()):
            try:
                await sub.unsubscribe()
            except Exception:
                pass
        self.active_subscriptions.clear()

        await super().shutdown()


async def main():
    setup_logger(settings.logging_level, "data/logs/vad.log")
    service = VADService()
    await service.run()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.warning("VAD микросервис остановлен")
