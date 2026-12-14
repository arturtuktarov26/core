import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from shared.schemas import ControlMessage, STTResult
from shared.settings import settings
from worker_mind.main import MindService


class TicketStatusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch("worker_mind.main.DialogueStore"):
            self.mind = MindService()
        self.mind.nats_client.publish = AsyncMock()
        self.mind.nats_client.subscribe = AsyncMock()
        self.card = {"ticket_number": "001-23/4", "status": "В работе", "name": "Иван"}

    async def asyncTearDown(self):
        for call_id in list(self.mind.active_subscriptions):
            await self.mind._cleanup_call(call_id, "service_shutdown")

    def messages(self, topic):
        calls = self.mind.nats_client.publish.await_args_list
        return [json.loads(payload) for (subject, payload), _ in calls if subject == topic]

    async def control(self, action, call_id="x", **kwargs):
        event = ControlMessage(action=action, call_id=call_id, **kwargs)
        await self.mind.handle_control(SimpleNamespace(data=event.model_dump_json().encode()))

    async def start(self):
        await self.control("start_call", extra={"scenario": "ticket_status", "payload": self.card})

    async def finish_audio(self):
        key = self.mind.pending_playbacks["x"].playback_id
        await self.control("playback_started", playback_id=key)
        await self.control("playback_finished", playback_id=key)

    async def answer(self, text):
        result = STTResult(call_id="x", text=text, completed_at=1)
        await self.mind.handle_stt_result(SimpleNamespace(data=result.model_dump_json().encode()))
        await self.mind.turn_timeouts["x"]

    def check_result(self, outcome, played):
        result, = self.messages(settings.notification_result_subject)
        self.assertEqual(result["outcome"], outcome)
        self.assertEqual(result["playback_completed"], played)
        self.mind.store.save.assert_not_called()

    async def test_repeat_then_decline(self):
        await self.start()
        first = self.messages(self.mind.nats_tts)[0]["text"]
        self.assertIn("ноль ноль один, дефис, два три, дробь, четыре", first)
        self.assertIn("В работе", first)
        self.assertNotIn("Иван", first)
        await self.finish_audio()
        await self.answer("Да, повторите")
        repeat = self.messages(self.mind.nats_tts)[-1]["text"]
        self.assertIn("В работе", repeat)
        self.assertNotIn("Здравствуйте", repeat)
        await self.finish_audio()
        await self.answer("Нет, спасибо")
        self.assertFalse(self.messages(settings.notification_result_subject))
        await self.finish_audio()
        self.assertEqual(self.messages(self.mind.nats_calls)[-1]["action"], "disconnect")
        self.check_result("played", True)

    async def test_interrupted(self):
        await self.start()
        await self.control("playback_finished", playback_id="old")
        await self.control("stop_call")
        self.check_result("interrupted", False)

    async def test_failure(self):
        await self.start()
        key = self.mind.pending_playbacks["x"].playback_id
        await self.control("playback_failed", playback_id=key, extra={"reason": "tts_failed"})
        self.check_result("tts_failed", False)

    async def test_invalid(self):
        self.card.pop("status")
        await self.start()
        self.check_result("invalid_payload", False)
        self.assertFalse(self.messages(self.mind.nats_tts))

    async def test_silence(self):
        await self.start()
        for _ in range(2):
            await self.finish_audio()
            await self.mind._execute_dialog_step("x", self.mind.dialog_manager.process_silence)
        await self.finish_audio()
        self.check_result("played", True)

    async def test_concurrent_registration(self):
        await self.start()
        await self.control("start_call", call_id="y")
        await self.control("stop_call")
        self.check_result("interrupted", False)
        await self.control("stop_call", call_id="y")
        self.assertEqual(self.mind.store.save.call_args.args[0].call_id, "y")
