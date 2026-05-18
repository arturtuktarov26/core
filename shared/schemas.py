import time
from enum import Enum
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field


class BaseMessage(BaseModel):
    call_id: str
    timestamp: float = Field(default_factory=time.time)


class ControlAction(str, Enum):
    START_CALL = "start_call"
    STOP_CALL = "stop_call"
    TRANSFER_TO_OPERATOR = "transfer_to_operator"
    DISCONNECT = "disconnect"
    PLAY_TTS = "play_tts"
    MUTE_VAD = "mute_vad"
    UNMUTE_VAD = "unmute_vad"
    USER_SPEECH_START = "user_speech_start"


class DialogStep(str, Enum):
    GREETING = "GREETING"
    WHAT_HAPPENED = "WHAT_HAPPENED"
    ADDRESS = "ADDRESS"
    CONFIRM_ADDRESS = "CONFIRM_ADDRESS"
    NAME = "NAME"
    ADD_INFO = "ADD_INFO"
    FINISHED = "FINISHED"


class ControlMessage(BaseMessage):
    action: ControlAction
    extra: Dict[str, Any] = {}


class AudioMetadata(BaseMessage):
    received_at: Optional[float] = None
    vad_detected_at: Optional[float] = None
    vad_reason: Optional[str] = None
    synthesized_at: Optional[float] = None
    extra: Dict[str, Any] = {}


class STTResult(BaseMessage):
    text: str
    completed_at: float
    received_at: Optional[float] = None
    extra: Dict[str, Any] = {}


class TTSRequest(BaseMessage):
    text: str
    action: ControlAction = ControlAction.PLAY_TTS


class IncidentAnalysisRequest(BaseMessage):
    completed_dialogue: str
