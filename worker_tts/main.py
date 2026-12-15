import asyncio
import itertools
import time
from dataclasses import dataclass
from enum import IntEnum

from loguru import logger

from shared.base_service import BaseMicroservice
from shared.logger import setup_logger
from shared.phrases import CACHEABLE_PHRASES
from shared.schemas import AudioMetadata, ControlAction, ControlMessage, TTSRequest
from shared.settings import settings
from worker_tts.cache import PhraseCache
from worker_tts.tts import TTSModule


class Priority(IntEnum):
    CALL = 0
    NOTIFICATION = 1
    HTTP = 2
    PRELOAD = 3


@dataclass
class Job:
    text: str
    rate: int
    meta: AudioMetadata | None = None
    result: asyncio.Future | None = None


class TTSService(BaseMicroservice):
    def __init__(self):
        super().__init__("TTS")
        self.tts_module = TTSModule()
        self.cache = None
        if settings.tts_cache_enabled and settings.tts_mode != "http":
            self.cache = PhraseCache(self.tts_module)
        self.jobs = asyncio.PriorityQueue()
        self.sequence = itertools.count()
        self.http_slots = asyncio.Semaphore(settings.tts_http_max_requests)

    def _preload(self):
        if self.cache is None or not settings.tts_cache_preload:
            return
        for text in CACHEABLE_PHRASES:
            if self.cache.load(text) is None:
                job = Job(text, self.tts_module.sample_rate)
                self.jobs.put_nowait((Priority.PRELOAD, next(self.sequence), job))
        logger.info("Кеш TTS: загружено {} из {} фраз", len(self.cache.memory), len(CACHEABLE_PHRASES))

    async def synthesize_chunk(self, text: str, rate: int) -> bytes:
        result = asyncio.get_running_loop().create_future()
        job = Job(text, rate, result=result)
        self.jobs.put_nowait((Priority.HTTP, next(self.sequence), job))
        return await result

    async def handle_text_message(self, msg):
        try:
            request = TTSRequest.model_validate_json(msg.data)
        except ValueError:
            logger.warning("Некорректный запрос TTS в NATS")
            return
        priority = Priority.NOTIFICATION if request.scenario == "ticket_status" else Priority.CALL
        meta = AudioMetadata(call_id=request.call_id, playback_id=request.playback_id)
        job = Job(request.text, self.tts_module.sample_rate, meta=meta)
        if self.cache is not None and request.text in self.cache.memory:
            await self._deliver(job, self.cache.memory[request.text], 0.0)
            return
        self.jobs.put_nowait((priority, next(self.sequence), job))

    def _render(self, job):
        cacheable = self.cache is not None and job.result is None and job.text in CACHEABLE_PHRASES
        if cacheable:
            # Another call or a preload job may have filled the cache while we waited.
            pcm = self.cache.load(job.text)
            if pcm is not None:
                return pcm
        pcm = self.tts_module.synthesize(job.text, job.rate)
        if cacheable:
            self.cache.store(job.text, pcm)
        return pcm

    def _failed(self, meta):
        if meta is not None and meta.playback_id:
            control = ControlMessage(
                action=ControlAction.PLAYBACK_FAILED,
                extra={"reason": "tts_failed"},
                call_id=meta.call_id,
                playback_id=meta.playback_id,
            )
            self.publish_sync(settings.calls_nats_control, control.model_dump_json().encode())

    async def _deliver(self, job, pcm, elapsed):
        job.meta.extra.update(infer_time=elapsed, sample_rate=job.rate, audio_duration=len(pcm) / (2 * job.rate))
        try:
            await self._publish_audio(pcm, job.meta)
        except Exception as error:
            logger.error("Ошибка отправки TTS: {}", type(error).__name__)
            self._failed(job.meta)

    async def _publish_audio(self, pcm: bytes, meta: AudioMetadata):
        meta.synthesized_at = time.time()
        payload = meta.model_dump_json().encode() + b"\n" + pcm
        await self.nats_client.publish(f"{settings.tts_nats_publish}.{meta.call_id}", payload)
        if meta.playback_id is None:
            control = ControlMessage(
                action=ControlAction.MUTE_VAD,
                call_id=meta.call_id,
                extra={"duration": meta.extra["audio_duration"]},
            )
            await self.nats_client.publish(settings.calls_nats_control, control.model_dump_json().encode())

    async def _worker(self):
        while True:
            priority, _, job = await self.jobs.get()
            try:
                if job.result is not None and job.result.cancelled():
                    continue
                start = time.monotonic()
                pcm = await asyncio.to_thread(self._render, job)
                elapsed = time.monotonic() - start
                duration = len(pcm) / (2 * job.rate)
                logger.info("TTS {} | аудио {:.2f} с | синтез {:.3f} с", priority.name, duration, elapsed)
                if job.result is not None:
                    if not job.result.done():
                        job.result.set_result(pcm)
                elif job.meta is not None:
                    await self._deliver(job, pcm, elapsed)
            except Exception as error:
                logger.error("Ошибка TTS {}: {}", priority.name, type(error).__name__)
                if job.result is not None:
                    if not job.result.done():
                        job.result.set_exception(RuntimeError("Ошибка синтеза"))
                else:
                    self._failed(job.meta)
            finally:
                self.jobs.task_done()

    async def _listen_nats(self):
        await self.nats_client.connect()
        await self.nats_client.subscribe(
            subject=settings.tts_nats_listen,
            callback=self.handle_text_message,
            queue=settings.tts_nats_queue,
        )
        logger.success("TTS слушает {}", settings.tts_nats_listen)
        await asyncio.Event().wait()

    async def run(self):
        self._loop = asyncio.get_running_loop()
        self._preload()
        tasks = [asyncio.create_task(self._worker())]
        try:
            if settings.tts_mode != "http":
                tasks.append(asyncio.create_task(self._listen_nats()))
            if settings.tts_mode != "nats":
                from worker_tts.api import serve

                tasks.append(asyncio.create_task(serve(self)))
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.shutdown()


async def main():
    setup_logger(settings.logging_level, "data/logs/tts.log")
    await TTSService().run()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.warning("Микросервис TTS остановлен")
