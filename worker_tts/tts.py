import os
import queue
import threading
import time

import numpy as np
import torch
from loguru import logger

from shared.settings import settings
from shared.schemas import AudioMetadata

from worker_tts.accent import Accentor
from worker_tts.normalizer import TextNormalizer


class TTSModule:
    def __init__(self):
        self.text_queue = queue.Queue()
        self.device = torch.device("cpu")
        torch.set_num_threads(settings.tts_num_threads)

        model_dir = settings.tts_model_dir
        local_file = os.path.join(model_dir, settings.tts_model_filename)

        logger.info(
            f"Инициализация TTSModule. Загрузка Silero (speaker='{settings.tts_speaker}')..."
        )

        try:
            if not os.path.isfile(local_file):
                logger.info(
                    f"Файл модели не найден ({local_file}). Скачиваем с silero.ai..."
                )
                torch.hub.download_url_to_file(settings.tts_model_url, local_file)
                logger.success(f"Модель успешно скачана: {local_file}")
            else:
                logger.info(f"Использую кэшированную модель: {local_file}")

            self.model = torch.package.PackageImporter(local_file).load_pickle(
                "tts_models", "model"
            )
            self.model.to(self.device)
            self.speaker = settings.tts_speaker
            self.sample_rate = settings.tts_sample_rate

            logger.success(
                f"TTS модуль (Silero v5, speaker='{self.speaker}', "
                f"sample_rate={self.sample_rate}Hz) успешно загружен!"
            )
        except Exception as e:
            logger.error(f"Не удалось загрузить Silero TTS модель: {e}")
            logger.warning(
                f"Убедитесь, что {local_file} существует или доступен интернет."
            )
            self.model = None

        self.on_result_callback = None
        self.normalizer = TextNormalizer()
        self.accentor = Accentor()

    def _normalize_text(self, text: str) -> str:
        return self.normalizer.normalize(text)

    def _add_stress(self, text: str) -> str:
        return self.accentor.add_stress(text)

    def _worker(self):
        while True:
            item = self.text_queue.get()
            if item is None:
                logger.info("TTS воркер получил команду на завершение. Остановка...")
                break

            text, meta = item

            if not self.model:
                logger.error("Синтезатор не инициализирован, игнорирую задачу.")
                self.text_queue.task_done()
                continue

            logger.debug(f"Начато озвучивание: '{text}'")

            normalized_text = self._normalize_text(text)
            if normalized_text != text:
                logger.debug(f"Текст после нормализации: '{normalized_text}'")

            stressed_text = self._add_stress(normalized_text)
            if stressed_text != normalized_text:
                logger.debug(f"Текст с ударениями: '{stressed_text}'")

            infer_start = time.time()
            try:
                with torch.no_grad():
                    audio_tensor = self.model.apply_tts(
                        text=stressed_text,
                        speaker=self.speaker,
                        sample_rate=self.sample_rate,
                    )

                samples_np = audio_tensor.numpy()
                audio_int16 = (samples_np * 32767).astype(np.int16)
                audio_bytes = audio_int16.tobytes()

                infer_time = time.time() - infer_start
                audio_duration = len(samples_np) / self.sample_rate

                logger.info(
                    f"Синтезировано: '{text[:30]}...' | "
                    f"Длина аудио: {round(audio_duration, 2)}с | "
                    f"Инференс: {round(infer_time, 3)}с"
                )

                if self.on_result_callback:
                    if isinstance(meta, AudioMetadata):
                        meta.extra["infer_time"] = infer_time
                        meta.extra["sample_rate"] = self.sample_rate
                        meta.extra["audio_duration"] = audio_duration
                    else:
                        meta["infer_time"] = str(infer_time)
                        meta["sample_rate"] = self.sample_rate
                        meta["audio_duration"] = str(audio_duration)
                    self.on_result_callback(audio_bytes, meta)

            except Exception as e:
                logger.error(f"Ошибка при генерации TTS: {e}")

            self.text_queue.task_done()

    def start_worker(self):
        logger.info("Запуск фонового TTS воркера...")
        self.worker_thread = threading.Thread(target=self._worker, daemon=True)
        self.worker_thread.start()
