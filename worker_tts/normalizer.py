import re
from num2words import num2words
from loguru import logger


class TextNormalizer:
    def __init__(self):
        self.number_pattern = re.compile(r"\d+(?:\.\d+)?")

    def _replace_number(self, match):
        num_str = match.group(0)
        try:
            return num2words(num_str, lang="ru")
        except Exception as e:
            logger.warning(f"Не удалось конвертировать число '{num_str}': {e}")
            return num_str

    def normalize(self, text: str) -> str:
        if not text:
            return text

        try:
            result = self.number_pattern.sub(self._replace_number, text)
            result = re.sub(r"\s+", " ", result).strip()

            return result
        except Exception as e:
            logger.error(f"Ошибка при нормализации текста: {e}")
            return text
