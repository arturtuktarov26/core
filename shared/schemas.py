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
    PLAYBACK_STARTED = "playback_started"
    PLAYBACK_FINISHED = "playback_finished"
    PLAYBACK_FAILED = "playback_failed"
    STOP_PLAYBACK = "stop_playback"


class DialogStep(str, Enum):
    WHAT_HAPPENED = "WHAT_HAPPENED"
    ADDRESS = "ADDRESS"
    CONFIRM_ADDRESS = "CONFIRM_ADDRESS"
    NAME = "NAME"
    FINISHED = "FINISHED"


class ControlMessage(BaseMessage):
    action: ControlAction
    extra: Dict[str, Any] = {}
    playback_id: Optional[str] = None


class CallAudioOptions(BaseModel):
    playback_events: bool = False
    barge_in: bool = False


class SpeechSegment(BaseMessage):
    utterance_id: Optional[str] = None
    segment_index: int = Field(default=0, ge=0)
    is_final: bool = True


class AudioMetadata(SpeechSegment):
    received_at: Optional[float] = None
    vad_detected_at: Optional[float] = None
    vad_reason: Optional[str] = None
    synthesized_at: Optional[float] = None
    extra: Dict[str, Any] = {}
    playback_id: Optional[str] = None


class STTResult(SpeechSegment):
    text: str
    completed_at: float
    received_at: Optional[float] = None
    extra: Dict[str, Any] = {}


class TTSRequest(BaseMessage):
    text: str
    action: ControlAction = ControlAction.PLAY_TTS
    playback_id: Optional[str] = None


class DialogueOutcome(str, Enum):
    COMPLETED = "completed"
    TRANSFERRED = "transferred"
    CALLER_HANGUP = "caller_hangup"
    TIMEOUT = "timeout"
    INTERRUPTED = "interrupted"


class DialogueMessage(BaseModel):
    role: str
    text: str


class EdsDialogueFinished(BaseMessage):
    schema_version: int = 1
    event_id: str
    started_at: float
    ended_at: float = Field(default_factory=time.time)
    outcome: DialogueOutcome
    description: Optional[str] = None
    address_raw: Optional[str] = None
    address_confirmed: bool = False
    caller_name: Optional[str] = None
    messages: list[DialogueMessage] = Field(default_factory=list)


class IncidentAnalysisRequest(BaseModel):
    call_id: str
    completed_dialogue: str
