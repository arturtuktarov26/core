import copy
import queue
import threading
import time
from typing import Any
from collections import deque
from loguru import logger

import numpy as np
import torch

from shared.settings import settings
from shared.schemas import AudioMetadata


class StreamState:
    def __init__(self, base_model, call_id: str):
        self.call_id = call_id
        self.vad_model = copy.deepcopy(base_model)
        self.vad_model.reset_states()

        self.audio_buffer = []
        self.pre_buffer = deque(maxlen=settings.vad_pre_speech_chunks)
        self.is_speaking = False
        self.silence_counter = 0
        self.last_active = time.time()
        self.ignore_until = 0.0


class VADModule:
    def __init__(self):
        self.audio_queue = queue.Queue()
        self.on_speech_detected_callback = None
        self.on_speech_start_callback = None

        self._stop_event = threading.Event()
        self._worker_thread = None

        logger.info(
            f"Загрузка базовой VAD модели ({settings.vad_model_name}) в {settings.vad_model_dir}..."
        )
        torch.hub.set_dir(settings.vad_model_dir)
        self.base_vad_model, _ = torch.hub.load(
            repo_or_dir=settings.vad_repo,
            model=settings.vad_model_name,
            force_reload=False,
            trust_repo=True,
        )
        self.base_vad_model.eval()

        self.states = {}  # call_id -> StreamState
        self._lock = threading.Lock()

        self._cleanup_thread = threading.Thread(target=self._cleanup_loop, daemon=True)

    def start_worker(self):
        self._stop_event.clear()
        self._worker_thread = threading.Thread(target=self._process_queue, daemon=True)
        self._worker_thread.start()
        self._cleanup_thread.start()

    def _get_state(self, call_id: str) -> StreamState:
        with self._lock:
            if call_id not in self.states:
                logger.info(f"Создано новое VAD-состояние для звонка: {call_id}")
                self.states[call_id] = StreamState(self.base_vad_model, call_id)
            return self.states[call_id]

    def _process_queue(self):
        while not self._stop_event.is_set():
            try:
                item = self.audio_queue.get(timeout=0.5)
                if item is None:
                    break

                audio_float32, meta = item
                call_id = (
                    meta.call_id
                    if isinstance(meta, AudioMetadata)
                    else meta.get("call_id", "default")
                )

                state = self._get_state(call_id)
                state.last_active = time.time()

                if time.time() < state.ignore_until:
                    audio_float32 = np.zeros_like(audio_float32)

                tensor_chunk = torch.from_numpy(audio_float32)
                prob = state.vad_model(tensor_chunk, settings.stt_rate).item()

                audio_int16 = (audio_float32 * 32768.0).astype(np.int16)

                if prob > settings.vad_threshold:
                    if not state.is_speaking:
                        state.is_speaking = True
                        state.silence_counter = 0
                        logger.debug(f"[{call_id}] Начало речи")

                        if self.on_speech_start_callback:
                            try:
                                self.on_speech_start_callback(meta)
                            except Exception as e:
                                logger.error(f"Ошибка в callback on_speech_start: {e}")

                        state.audio_buffer.extend(list(state.pre_buffer))
                        state.pre_buffer.clear()

                    state.audio_buffer.append(audio_int16)
                    state.silence_counter = 0

                    if len(state.audio_buffer) >= settings.vad_hard_limit_chunks:
                        self._emit_speech(state, meta, "Hard-limit")

                else:
                    if state.is_speaking:
                        state.audio_buffer.append(audio_int16)
                        state.silence_counter += 1

                        if state.silence_counter > settings.vad_min_silence_chunks:
                            state.is_speaking = False
                            logger.debug(f"[{call_id}] Пауза")
                            self._emit_speech(state, meta, "Пауза", reset_pre=True)

                        elif (
                            len(state.audio_buffer) > settings.vad_soft_limit_chunks
                            and state.silence_counter > settings.vad_micro_pause_chunks
                        ):
                            logger.debug(f"[{call_id}] Софт-лимит")
                            self._emit_speech(state, meta, "Soft-limit", reset_pre=True)
                            state.is_speaking = False
                    else:
                        state.pre_buffer.append(audio_int16)

            except queue.Empty:
                continue
            except Exception as e:
                logger.error(f"Ошибка в цикле VAD worker: {e}")

    def _emit_speech(
        self, state: StreamState, meta: Any, reason: str, reset_pre: bool = False
    ):
        if not state.audio_buffer:
            return

        full_speech = np.concatenate(state.audio_buffer)

        if self.on_speech_detected_callback:
            try:
                self.on_speech_detected_callback(full_speech, meta, reason)
            except Exception as e:
                logger.error(f"Ошибка в callback on_speech_detected: {e}")

        state.audio_buffer = []
        if reset_pre:
            state.pre_buffer.clear()

    def _cleanup_loop(self):
        while not self._stop_event.is_set():
            time.sleep(10)
            now = time.time()
            to_delete = []

            with self._lock:
                for call_id, state in self.states.items():
                    if now - state.last_active > 30:
                        to_delete.append(call_id)

                for call_id in to_delete:
                    state = self.states[call_id]
                    if state.is_speaking and state.audio_buffer:
                        meta = AudioMetadata(call_id=call_id)
                        logger.debug(
                            f"[{call_id}] Отправка хвоста перед удалением стейта"
                        )
                        self._emit_speech(
                            state, meta, "Хвост-отключение", reset_pre=True
                        )

                    logger.debug(
                        f"Удаление неактивного VAD-состояния для звонка: {call_id}"
                    )
                    del self.states[call_id]

    def remove_state(self, call_id: str):
        with self._lock:
            if call_id in self.states:
                state = self.states[call_id]
                if state.is_speaking and state.audio_buffer:
                    meta = AudioMetadata(call_id=call_id)
                    logger.debug(
                        f"[{call_id}] Отправка хвоста перед удалением стейта (по команде)"
                    )
                    self._emit_speech(state, meta, "Окончание-звонка", reset_pre=True)
                logger.debug(f"Явное удаление VAD-состояния для звонка: {call_id}")
                del self.states[call_id]

    def stop_worker(self):
        self._stop_event.set()
        if self._worker_thread:
            self.audio_queue.put(None)
            self._worker_thread.join()
