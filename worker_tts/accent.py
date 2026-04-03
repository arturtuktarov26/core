import os
from loguru import logger
from shared.settings import settings
from ruaccent import RUAccent


class Accentor:
    def __init__(self):
        self.accentor = None

        model_dir = settings.accent_model_dir
        model_size = settings.accent_model_size

        os.makedirs(model_dir, exist_ok=True)

        try:
            logger.info(
                f"Инициализация RUAccent (size={model_size}, dir={model_dir})..."
            )
            self.accentor = RUAccent()
            self.accentor.load(
                omograph_model_size=model_size,
                use_dictionary=True,
                device="CPU",
                workdir=str(model_dir),
            )
            self.available = True
            logger.success(f"RUAccent успешно загружен ({model_size})")
        except Exception as e:
            logger.error(f"Ошибка при инициализации RUAccent: {e}")
            self.available = False

    def add_stress(self, text: str) -> str:
        if not self.accentor:
            return text

        try:
            return self.accentor.process_all(text)
        except Exception as e:
            logger.warning(f"Ошибка при расстановке ударений: {e}")
            return text
