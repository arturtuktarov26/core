import hashlib
import json
import tempfile
import wave
from pathlib import Path

from loguru import logger

from shared.phrases import CACHEABLE_PHRASES
from shared.settings import settings


class PhraseCache:
    """Only PCM is shared. Each playback gets fresh metadata."""

    def __init__(self, model):
        self.memory: dict[str, bytes] = {}
        self.rate = model.sample_rate
        self.directory = None
        try:
            with (settings.tts_model_dir / settings.tts_model_filename).open("rb") as file:
                digest = hashlib.file_digest(file, "sha256").hexdigest()
            identity = ("pcm16-v1", digest, model.speaker, self.rate,
                        settings.accent_model_size, model.accentor.available)
            version = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
            directory = settings.tts_cache_dir / version
            directory.mkdir(parents=True, exist_ok=True)
            self.directory = directory
        except OSError as error:
            logger.warning("Кеш TTS доступен только в памяти: {}", error)

    def _path(self, text: str) -> Path:
        return self.directory / (hashlib.sha256(text.encode()).hexdigest() + ".wav")

    def load(self, text: str) -> bytes | None:
        if text not in CACHEABLE_PHRASES:
            return None
        if text in self.memory or self.directory is None:
            return self.memory.get(text)
        try:
            with wave.open(str(self._path(text)), "rb") as wav:
                if wav.getparams()[:3] != (1, 2, self.rate):
                    return None
                count = wav.getnframes()
                if not 0 < count <= 60 * self.rate:
                    return None
                pcm = wav.readframes(count)
                if len(pcm) != count * 2:
                    return None
        except FileNotFoundError:
            return None
        except (OSError, EOFError, wave.Error, RuntimeError) as error:
            logger.warning("Не удалось прочитать WAV из кеша TTS: {}", error)
            return None
        self.memory[text] = pcm
        return pcm

    def store(self, text: str, pcm: bytes):
        if text not in CACHEABLE_PHRASES or not pcm or len(pcm) % 2:
            return
        self.memory[text] = pcm
        if self.directory is None:
            return
        try:
            with tempfile.NamedTemporaryFile(dir=self.directory, delete_on_close=False) as tmp:
                with wave.open(tmp, "wb") as wav:
                    wav.setparams((1, 2, self.rate, 0, "NONE", "not compressed"))
                    wav.writeframes(pcm)
                tmp.close()
                Path(tmp.name).replace(self._path(text))
        except (OSError, wave.Error) as error:
            logger.warning("Не удалось записать WAV в кеш TTS: {}", error)
