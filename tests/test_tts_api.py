import asyncio
import io
import json
import threading
import unittest
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asgiref.testing import ApplicationCommunicator

from shared.settings import settings
from worker_tts.api import chunks, create_app
from worker_tts.main import TTSService


class SpeechTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch.object(settings, "tts_cache_enabled", False), patch("worker_tts.main.TTSModule") as model:
            self.service = TTSService()
            self.model = model.return_value
        self.model.sample_rate = 24000
        self.model.synthesize.return_value = b"\x01\x00" * 10
        self.publish = self.service.nats_client.publish = AsyncMock()
        self.app = create_app(self.service)
        self.worker = asyncio.create_task(self.service._worker())

    async def asyncTearDown(self):
        self.worker.cancel()
        await asyncio.gather(self.worker, return_exceptions=True)

    async def request(self, data, method="POST", mime=b"application/json"):
        body = json.dumps(data).encode()
        client = ApplicationCommunicator(self.app, {
            "type": "http", "method": method, "path": "/api/v1/tts/synthesize",
            "query_string": b"", "headers": [(b"content-type", mime),
                                            (b"content-length", str(len(body)).encode())],
        })
        await client.send_input({"type": "http.request", "body": body})
        start = await client.receive_output(timeout=3)
        response = bytearray()
        while True:
            message = await client.receive_output()
            response.extend(message["body"])
            if not message.get("more_body"):
                break
        await client.wait()
        return start["status"], dict(start["headers"]), bytes(response)

    async def test_wav(self):
        status, headers, body = await self.request({"text": "Привет", "sample_rate": 8000})
        self.assertEqual(status, 200)
        self.assertEqual(headers[b"Content-Type"], b"audio/wav")
        with wave.open(io.BytesIO(body)) as wav:
            self.assertEqual(wav.getparams()[:4], (1, 2, 8000, 10))
            self.assertEqual(wav.readframes(10), self.model.synthesize.return_value)
        self.model.synthesize.assert_called_once_with("Привет", 8000)
        self.publish.assert_not_called()

    async def test_priorities_between_chunks(self):
        entered, release = threading.Event(), threading.Event()

        def run(text, rate):
            entered.set()
            release.wait(3)
            return b"\x01\x00"

        self.model.synthesize.side_effect = run
        text = "Длинная фраза. " * 22
        pending = asyncio.create_task(self.request({"text": text}))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            for name in ("ticket_status", "registration"):
                data = dict(call_id=name, text=name, playback_id="p")
                if name == "ticket_status":
                    data["scenario"] = name
                await self.service.handle_text_message(SimpleNamespace(data=json.dumps(data).encode()))
        finally:
            release.set()
        status, _, body = await pending
        self.assertEqual(status, 200)
        parts = list(chunks(text))
        self.assertGreater(len(parts), 1)
        self.assertEqual([call.args[0] for call in self.model.synthesize.call_args_list],
                         [parts[0], "registration", "ticket_status", *parts[1:]])
        with wave.open(io.BytesIO(body)) as wav:
            self.assertEqual(wav.getnframes(), len(parts))
        self.assertEqual(self.publish.await_count, 2)
        meta, pcm = self.publish.await_args.args[1].split(b"\n", 1)
        self.assertEqual(json.loads(meta)["playback_id"], "p")
        self.assertEqual(pcm, b"\x01\x00")

    async def test_limits(self):
        for data in ({"text": " "}, {"text": "я"*2001}, {"text": "А", "format": "mp3"},
                     {"text": "Б", "sample_rate": 1}, {"text": "В", "priority": 0}):
            self.assertEqual((await self.request(data))[0], 400)
        self.assertEqual((await self.request({}, "GET"))[0], 405)
        self.assertEqual((await self.request({}, mime=b"text/plain"))[0], 415)
        self.service.http_slots = asyncio.Semaphore(0)
        self.assertEqual((await self.request({"text": "А"}))[0], 429)
        self.model.synthesize.assert_not_called()

    async def test_recovery(self):
        self.model.synthesize.side_effect = ValueError()
        self.assertEqual((await self.request({"text": "Ошибка"}))[0], 503)
        self.model.synthesize.side_effect = None
        self.assertEqual((await self.request({"text": "Привет"}))[0], 200)

    async def test_timeout_skips_queued_job(self):
        self.worker.cancel()
        with patch.object(settings, "tts_http_timeout", 0.02):
            self.assertEqual((await self.request({"text": "Старый"}))[0], 504)
        self.worker = asyncio.create_task(self.service._worker())
        self.assertEqual((await self.request({"text": "Новый"}))[0], 200)
        self.model.synthesize.assert_called_once_with("Новый", 24000)
