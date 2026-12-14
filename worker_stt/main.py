import asyncio
import json
import time

import numpy as np
from loguru import logger

from shared.base_service import BaseMicroservice
from shared.logger import setup_logger
from shared.settings import settings
from shared.schemas import AudioMetadata, STTResult
from worker_stt.stt import STTModule


class STTService(BaseMicroservice):
    def __init__(self):
        super().__init__("STT")
        self.nats_listen = settings.stt_nats_listen
        self.nats_publish = settings.stt_nats_publish
        self.nats_queue = settings.stt_nats_queue

        self.stt_module = STTModule()
        self.stt_module.on_result_callback = self.on_stt_result

    def on_stt_result(self, text: str, meta: AudioMetadata) -> None:
        result = STTResult(
            call_id=meta.call_id,
            utterance_id=meta.utterance_id,
            segment_index=meta.segment_index,
            is_final=meta.is_final,
            text=text,
            completed_at=time.time(),
            received_at=meta.received_at,
            extra=meta.extra,
        )

        payload = result.model_dump_json().encode("utf-8")
        publish_topic = f"{self.nats_publish}.{meta.call_id}"
        
        self.publish_sync(publish_topic, payload)

    async def handle_audio_message(self, msg) -> None:
        try:
            meta_bytes, audio_bytes = msg.data.split(b"\n", 1)

            meta_dict = json.loads(meta_bytes.decode("utf-8"))
            meta = AudioMetadata(**meta_dict)
            meta.received_at = time.time()

            audio_int16 = np.frombuffer(audio_bytes, dtype=np.int16)
            audio_float32 = audio_int16.astype(np.float32) / 32768.0

            self.stt_module.audio_queue.put((audio_float32, meta))
        except Exception as e:
            logger.error(f"Ошибка при обработке входящего аудио-сообщения: {e}")

    async def setup(self) -> None:
        self.stt_module.start_worker()
        await self.nats_client.subscribe(
            subject=self.nats_listen,
            callback=self.handle_audio_message,
            queue=self.nats_queue,
        )

    async def shutdown(self) -> None:
        self.stt_module.audio_queue.put(None)
        await super().shutdown()


async def main():
    setup_logger(settings.logging_level, "data/logs/stt.log")
    service = STTService()
    await service.run()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.warning("Микросервис остановлен")
