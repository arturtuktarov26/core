import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from shared.phrases import GREETING_PHRASE
from shared.schemas import TTSRequest
from worker_mind.main import MindService
from worker_vad.main import VADService


class CallStartTests(unittest.IsolatedAsyncioTestCase):
    async def test_minimal_start(self):
        await self.check_start({})

    async def test_start_with_playback_events(self):
        await self.check_start({"extra": {"playback_events": True, "barge_in": False}})

    async def check_start(self, options):
        with patch("worker_vad.main.VADModule"), patch("worker_mind.main.DialogueStore"):
            vad = VADService()
            mind = MindService()
        self.addAsyncCleanup(mind._cleanup_call, "abc-123")
        vad.nats_client = AsyncMock()
        mind.nats_client = AsyncMock()
        data = {"call_id": "abc-123", "action": "start_call", **options}
        msg = SimpleNamespace(data=json.dumps(data).encode(), reply="_INBOX.test")

        await vad.handle_control_message(msg)
        await mind.handle_control(msg)

        topic, response = vad.nats_client.publish.await_args.args
        self.assertEqual(topic, msg.reply)
        self.assertEqual(json.loads(response), {"status": "ok", "audio_topic": "audio.in.abc-123"})
        vad.nats_client.subscribe.assert_awaited_once_with(
            subject="audio.in.abc-123", callback=vad.handle_audio_message
        )
        topic, payload = mind.nats_client.publish.await_args.args
        self.assertEqual(topic, mind.nats_tts)
        request = TTSRequest.model_validate_json(payload)
        self.assertEqual(request.call_id, "abc-123")
        self.assertEqual(request.text, GREETING_PHRASE)
        self.assertEqual(bool(request.playback_id), bool(options))
