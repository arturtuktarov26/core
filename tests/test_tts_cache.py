import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from shared.phrases import ADDRESS_CONFIRM_PHRASE, CACHEABLE_PHRASES, GREETING_PHRASE
from shared.schemas import TTSRequest
from shared.settings import settings
from worker_tts.cache import PhraseCache
from worker_tts.main import TTSService


class CacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            settings, tts_model_dir=root, tts_model_filename="voice.pt", tts_mode="both",
            tts_cache_dir=root / "cache", tts_cache_enabled=True, tts_cache_preload=True,
        ))
        self.weights = root / "voice.pt"
        self.weights.write_bytes(b"v1")
        self.model = self.enterContext(patch("worker_tts.main.TTSModule")).return_value
        self.model.sample_rate = 24000
        self.model.speaker = "voice"
        self.model.accentor.available = True
        self.pcm = self.model.synthesize.return_value = bytes(480)
        self.service = TTSService()
        self.publish = self.service.nats_client.publish = AsyncMock()
        self.worker = asyncio.create_task(self.service._worker())

    async def asyncTearDown(self):
        self.worker.cancel()
        await asyncio.gather(self.worker, return_exceptions=True)

    async def call(self, key, text=GREETING_PHRASE):
        request = TTSRequest(call_id=str(key), playback_id=f"p{key}", text=text)
        await self.service.handle_text_message(SimpleNamespace(data=request.model_dump_json().encode()))

    async def test_preload_and_restart(self):
        self.service._preload()
        await self.service.jobs.join()
        self.assertEqual(self.model.synthesize.call_count, len(CACHEABLE_PHRASES))
        self.publish.assert_not_called()
        restarted = TTSService()
        restarted._preload()
        self.assertTrue(restarted.jobs.empty())
        self.assertEqual(restarted.cache.memory, dict.fromkeys(CACHEABLE_PHRASES, self.pcm))

    async def test_three_calls_bypass_busy_model(self):
        self.service.cache.store(GREETING_PHRASE, self.pcm)
        entered, release = threading.Event(), threading.Event()

        def blocked(text, rate):
            entered.set()
            release.wait(3)
            return self.pcm

        self.model.synthesize.side_effect = blocked
        http = asyncio.create_task(self.service.synthesize_chunk(GREETING_PHRASE, 24000))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            await asyncio.gather(*(self.call(i) for i in range(3)))
            self.assertEqual(self.publish.await_count, 3)
            for i, call in enumerate(self.publish.await_args_list):
                subject, payload = call.args
                meta, audio = payload.split(b"\n", 1)
                meta = json.loads(meta)
                self.assertEqual(subject, f"{settings.tts_nats_publish}.{i}")
                self.assertEqual((meta["call_id"], meta["playback_id"]), (str(i), f"p{i}"))
                self.assertEqual(meta["extra"]["audio_duration"], 0.01)
                self.assertEqual(audio, self.pcm)
        finally:
            release.set()
            await http
        self.model.synthesize.assert_called_once()

    async def test_lazy_and_private_text(self):
        with patch.object(settings, "tts_cache_preload", False):
            self.service._preload()
        await asyncio.gather(*(self.call(i) for i in range(3)))
        await self.service.jobs.join()
        self.model.synthesize.assert_called_once()
        await self.call(4, ADDRESS_CONFIRM_PHRASE.format(addr="дом 7"))
        await self.call(5, "Заявка номер один. Статус — открыта.")
        await self.service.synthesize_chunk(CACHEABLE_PHRASES[1], 24000)
        self.assertEqual(list(self.service.cache.memory), [GREETING_PHRASE])
        self.assertEqual(len(list(settings.tts_cache_dir.rglob("*.wav"))), 1)

    async def test_invalidation_and_damaged_file(self):
        self.service.cache.store(GREETING_PHRASE, self.pcm)
        for field, value in (("speaker", "other"), ("sample_rate", 8000)):
            with patch.object(self.model, field, value):
                self.assertIsNone(PhraseCache(self.model).load(GREETING_PHRASE))
        self.weights.write_bytes(b"v2")
        self.assertIsNone(PhraseCache(self.model).load(GREETING_PHRASE))
        self.weights.write_bytes(b"v1")
        path = next(settings.tts_cache_dir.rglob("*.wav"))
        path.write_bytes(path.read_bytes()[:-2])
        self.service.cache = PhraseCache(self.model)
        await self.call(1)
        await self.service.jobs.join()
        self.model.synthesize.assert_called_once()
        self.assertEqual(PhraseCache(self.model).load(GREETING_PHRASE), self.pcm)

    async def test_disabled_and_http_only(self):
        with patch.object(settings, "tts_cache_enabled", False):
            self.assertIsNone(TTSService().cache)
        with patch.object(settings, "tts_mode", "http"):
            self.assertIsNone(TTSService().cache)
