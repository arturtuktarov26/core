import os

import numpy as np
import torch
from loguru import logger

from shared.settings import settings

from worker_tts.accent import Accentor
from worker_tts.normalizer import TextNormalizer


class TTSModule:
    def __init__(self):
        self.device = torch.device("cpu")
        torch.set_num_threads(settings.tts_num_threads)

        model_dir = settings.tts_model_dir
        model_dir.mkdir(parents=True, exist_ok=True)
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
            raise

        self.normalizer = TextNormalizer()
        self.accentor = Accentor()

    def synthesize(self, text: str, sample_rate: int) -> bytes:
        normalized = self.normalizer.normalize(text)
        stressed = self.accentor.add_stress(normalized)
        with torch.no_grad():
            audio = self.model.apply_tts(
                text=stressed, speaker=self.speaker, sample_rate=sample_rate
            )
        samples = audio.numpy()
        if not samples.size or not np.isfinite(samples).all():
            raise ValueError("Invalid synthesized audio")
        return (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()
