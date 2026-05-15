import asyncio
import json
import time

from loguru import logger

from shared.base_service import BaseMicroservice
from shared.logger import setup_logger
from shared.settings import settings
from shared.schemas import AudioMetadata, TTSRequest, ControlAction, ControlMessage
from worker_tts.tts import TTSModule


class TTSService(BaseMicroservice):
    def __init__(self):
        super().__init__("TTS")
        self.nats_listen = getattr(settings, "tts_nats_listen", "tts.text")
        self.nats_publish = getattr(settings, "tts_nats_publish", "audio.out")
        self.nats_queue = getattr(settings, "tts_nats_queue", "tts.workers")
        self.nats_control = getattr(settings, "calls_nats_control", "calls.control")

        self.tts_module = TTSModule()

    def on_tts_result(self, audio_bytes: bytes, meta: AudioMetadata) -> None:
        meta.synthesized_at = time.time()

        payload_meta = meta.model_dump_json().encode("utf-8")
        payload = payload_meta + b"\n" + audio_bytes

        publish_topic = f"{self.nats_publish}.{meta.call_id}"
        self.publish_sync(publish_topic, payload)

        audio_duration = float(meta.extra.get("audio_duration", 0))
        if audio_duration > 0:
            control_msg = ControlMessage(
                action=ControlAction.MUTE_VAD,
                call_id=meta.call_id,
                extra={"duration": audio_duration}
            )
            self.publish_sync(self.nats_control, control_msg.model_dump_json().encode("utf-8"))

       

    async def handle_text_message(self, msg) -> None:
        try:
            payload_dict = json.loads(msg.data.decode("utf-8"))
            tts_req = TTSRequest(**payload_dict)
            call_id = tts_req.call_id
            text = tts_req.text

            meta = AudioMetadata(call_id=call_id)
            self.tts_module.text_queue.put((text, meta))

        except Exception as e:
            logger.error(f"Ошибка при разборе входящего текстового сообщения: {e}")

    async def setup(self) -> None:
        self.tts_module.on_result_callback = self.on_tts_result
        self.tts_module.start_worker()

        await self.nats_client.subscribe(
            subject=self.nats_listen,
            callback=self.handle_text_message,
            queue=self.nats_queue,
        )

    async def shutdown(self) -> None:
        self.tts_module.text_queue.put(None)
        await super().shutdown()


async def main():
    setup_logger(settings.logging_level, "data/logs/tts.log")
    service = TTSService()
    await service.run()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.warning("Микросервис TTS остановлен")
