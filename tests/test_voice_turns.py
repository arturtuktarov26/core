import queue
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np

from shared.schemas import AudioMetadata, CallAudioOptions, ControlMessage, DialogStep, STTResult
from shared.settings import settings
from worker_mind.main import MindService
from worker_mind.state_machine import DialogManager
from worker_mind.utterance_buffer import UtteranceBuffer
from worker_stt.main import STTService
from worker_vad.vad import VADModule


class AddressTests(unittest.TestCase):
    def setUp(self):
        self.manager = DialogManager()
        self.manager.process_start("x")
        self.state = self.manager.states["x"]
        self.answer("Нет отопления")
        self.answer("Липецк, улица Ленина, дом 12")

    def answer(self, text):
        self.state.current_answer.append(text)
        return self.manager.process_complete_answer("x")

    def test_partial_corrections(self):
        self.answer("Да, но дом 15")
        self.answer("Нет, квартира сорок два")
        self.assertEqual(self.state.address_raw, "Липецк, улица Ленина, дом 15, квартира сорок два")
        self.assertFalse(self.state.address_confirmed)
        reply = self.answer("И ещё корпус два")
        self.assertIn("дом 15, корпус два, квартира сорок два", reply.reply_text)
        self.assertIsNone(reply.outcome)
        self.answer("Да, всё правильно")
        self.assertTrue(self.state.address_confirmed)
        self.assertEqual(self.state.step, DialogStep.NAME)

    def test_street(self):
        self.answer("Улица Пушкина, остальное верно")
        self.assertEqual(self.state.address_raw, "Липецк, улица Пушкина, дом 12")

    def test_implicit_house(self):
        self.state.address_raw = "Липецк, Ленина двенадцать"
        self.answer("Нет, дом 15Б")
        self.assertEqual(self.state.address_raw, "Липецк, Ленина, дом 15Б")

    def test_ambiguous(self):
        before = self.state.address_raw
        self.answer("Да, но дом 15 или 16")
        self.answer("Да")
        self.assertFalse(self.state.address_confirmed)
        self.assertEqual(self.state.address_raw, before)

    def test_unknown(self):
        self.answer("Не помню")
        self.assertEqual(self.state.step, DialogStep.ADDRESS)
        self.assertTrue(self.state.address_landmark_requested)

    def test_legacy(self):
        with patch.object(settings, "enable_address_correction", False):
            self.answer("Нет, дом 15")
            self.assertEqual(self.state.address_raw, "дом 15")


class TurnTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch("worker_mind.main.DialogueStore"):
            self.mind = MindService()
        self.mind.nats_client.publish = AsyncMock()
        self.mind.dialog_manager.process_start("x")
        self.state = self.mind.dialog_manager.states["x"]
        self.mind.utterances["x"] = UtteranceBuffer()

    async def asyncTearDown(self):
        await self.mind._cleanup_call("x")

    async def segment(self, index, text, final=False, key="a"):
        result = STTResult(call_id="x", text=text, completed_at=1, utterance_id=key,
                           segment_index=index, is_final=final)
        await self.mind.handle_stt_result(SimpleNamespace(data=result.model_dump_json().encode()))

    async def test_order_and_duplicates(self):
        await self.segment(2, "", True)
        await self.segment(1, "отопления")
        await self.segment(1, "отопления")
        self.assertNotIn("x", self.mind.turn_timeouts)
        await self.segment(0, "нет")
        await self.segment(0, "нет")
        await self.mind.turn_timeouts["x"]
        self.assertEqual(self.state.description, "нет отопления")

    async def test_missing_segment(self):
        await self.segment(1, "да", True)
        await self.mind._wait_stt_after_speech_start("x", 0)
        await self.segment(0, "нет")
        self.assertIsNone(self.state.description)
        self.assertEqual(self.state.retries, 1)
        self.assertFalse(self.state.current_answer)

    async def test_next_start_before_previous_result(self):
        for key in ("a", "b"):
            event = ControlMessage(action="user_speech_start", call_id="x", extra={"utterance_id": key})
            await self.mind.handle_control(SimpleNamespace(data=event.model_dump_json().encode()))
        await self.segment(0, "воды", True, "b")
        self.assertFalse(self.state.current_answer)
        await self.segment(0, "нет", True)
        self.assertEqual(self.state.current_answer, ["нет воды"])

    async def test_operator(self):
        self.mind.call_audio_options["x"] = CallAudioOptions(playback_events=True)
        await self.segment(0, "Соедините с оператором")
        self.assertEqual(self.state.step, DialogStep.FINISHED)

    async def test_legacy(self):
        await self.segment(0, "нет воды", True, None)
        self.assertEqual(self.state.current_answer, ["нет воды"])


class SegmentationTests(unittest.TestCase):
    def test_legacy_segments(self):
        with patch.object(settings, "enable_utterance_buffer", False):
            results, starts = self.segment_audio(10)
            self.assertTrue(all(result.is_final and not result.utterance_id for result in results))
            self.assertEqual(starts, [None, None])

    def test_segments(self):
        for seconds in (3, 10, 20, 30):
            with self.subTest(seconds=seconds):
                self.check_segments(seconds)

    def check_segments(self, seconds):
        results, starts = self.segment_audio(seconds)
        self.assertEqual(len(starts), 1)
        self.assertTrue(starts[0])
        self.assertEqual({r.utterance_id for r in results}, set(starts))
        self.assertEqual([r.segment_index for r in results], list(range(len(results))))
        self.assertEqual([r.is_final for r in results], [False] * (len(results) - 1) + [True])
        if seconds > 6:
            self.assertGreater(len(results), 1)

    def segment_audio(self, seconds):
        starts, results = [], []
        stt = STTService.__new__(STTService)
        stt.nats_publish = "stt.results"
        stt.publish_sync = lambda topic, payload: results.append(STTResult.model_validate_json(payload))
        vad = VADModule.__new__(VADModule)
        vad.audio_queue = queue.Queue()
        vad._stop_event = threading.Event()
        vad._lock = threading.Lock()
        vad.states = {}
        vad.base_vad_model = FakeVAD()
        vad.on_speech_start_callback = lambda meta: starts.append(meta.utterance_id)
        vad.on_speech_detected_callback = lambda audio, meta, reason: stt.on_stt_result("часть", meta)
        speech = np.ones(settings.stt_chunk, dtype=np.float32) * 0.5
        for index in range(int(seconds * settings.stt_rate / settings.stt_chunk)):
            frame = speech if not 130 <= index < 139 else np.zeros_like(speech)
            vad.audio_queue.put((frame, AudioMetadata(call_id="x")))
        for _ in range(settings.vad_min_silence_chunks + 1):
            vad.audio_queue.put((np.zeros_like(speech), AudioMetadata(call_id="x")))
        vad.audio_queue.put(None)
        vad._process_queue()
        return results, starts


class FakeVAD:
    def reset_states(self):
        pass

    def __call__(self, tensor, rate):
        return tensor.max() * 2
