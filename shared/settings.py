from pathlib import Path
from typing import ClassVar, Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    BASE_DIR: ClassVar[Path] = Path(__file__).resolve().parent.parent
    logging_level: str = "INFO"
    nats_url: str = "nats://localhost:4222"

    # STT
    stt_model_dir: Path = (
        BASE_DIR
        / "data/models/stt/sherpa-onnx-nemo-transducer-punct-giga-am-v3-russian-2025-12-16"
    )
    stt_model_url: str = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-nemo-transducer-punct-giga-am-v3-russian-2025-12-16.tar.bz2"
    stt_rate: int = 16000
    stt_chunk: int = 512
    stt_num_threads: int = 4
    stt_device: str = "cpu"
    stt_feature_dim: int = 64

    stt_nats_listen: str = "stt.audio"
    stt_nats_publish: str = "stt.results"
    stt_nats_queue: str = "stt.workers"

    # TTS
    tts_cache_enabled: bool = True
    tts_cache_dir: Path = BASE_DIR / "data/cache/tts"
    tts_cache_preload: bool = True
    tts_mode: Literal["both", "http", "nats"] = "both"
    tts_http_host: str = "127.0.0.1"
    tts_http_port: int = Field(default=8080, ge=1, le=65535)
    tts_http_timeout: float = Field(default=60, gt=0)
    tts_http_max_requests: int = Field(default=8, ge=1)
    tts_nats_listen: str = "tts.text"
    tts_nats_publish: str = "audio.out"
    tts_nats_queue: str = "tts.workers"
    tts_model_dir: Path = BASE_DIR / "data/models/tts"
    tts_model_url: str = "https://models.silero.ai/models/tts/ru/v5_cis_base.pt"
    tts_model_filename: str = "v5_cis_base.pt"
    tts_speaker: str = "ru_ekaterina"
    tts_sample_rate: int = 24000
    tts_device: str = "cpu"
    tts_num_threads: int = 2

    # Accentuation
    accent_model_size: str = "tiny2.1"
    accent_model_dir: Path = BASE_DIR / "data/models/tts/accents"

    # VAD
    vad_threshold: float = 0.6
    vad_model_dir: Path = BASE_DIR / "data/models/vad"
    vad_repo: str = "snakers4/silero-vad"
    vad_model_name: str = "silero_vad"

    # Calls / Mind
    calls_nats_control: str = "calls.control"
    mind_silence_timeout: float = 10.0
    enable_address_correction: bool = True
    enable_utterance_buffer: bool = True
    mind_playback_start_timeout: float = Field(default=20.0, gt=0)
    mind_playback_finish_timeout: float = Field(default=30.0, gt=0)
    eds_dialogue_db: Path = BASE_DIR / "data/dialogues/eds.sqlite3"
    eds_dialogue_subject: str = "dialogue.new"
    notification_result_subject: str = "notification.result"
    eds_dialogue_stream: str = "EDS_DIALOGUES"
    vad_nats_publish: str = "stt.audio"
    vad_nats_queue: str = "vad.workers"

    @property
    def vad_min_silence_chunks(self) -> int:
        return int(0.8 * self.stt_rate / self.stt_chunk)

    @property
    def vad_micro_pause_chunks(self) -> int:
        return int(0.2 * self.stt_rate / self.stt_chunk)

    @property
    def vad_pre_speech_chunks(self) -> int:
        return int(0.3 * self.stt_rate / self.stt_chunk)

    @property
    def vad_soft_limit_chunks(self) -> int:
        return int(4 * self.stt_rate / self.stt_chunk)

    @property
    def vad_hard_limit_chunks(self) -> int:
        return int(6 * self.stt_rate / self.stt_chunk)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
    )


settings = Settings()
