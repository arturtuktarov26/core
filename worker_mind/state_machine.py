import time
import re
from typing import Optional, List, Dict, Any
from loguru import logger
from pydantic import BaseModel, Field

from shared.schemas import DialogStep
from worker_mind.consts import (
    GREETING_PHRASE,
    WHAT_HAPPENED_PHRASE,
    ADDRESS_PHRASE,
    ADDRESS_FALLBACK_PHRASE,
    ADDRESS_CONFIRM_PHRASE,
    NAME_PROMPT_PHRASE,
    NAME_ADDRESS_CONFIRMED_PHRASE,
    ADD_INFO_PHRASE,
    FINISHED_PHRASE,
    SILENCE_REPLY_MAP,
    ADDR_MARKERS,
    NAME_NOISE,
    OPERATOR_WORDS,
    CRITICAL_WORDS,
    IS_CONFIRMATION_WORDS,
    GREETING_THREAT_WORDS,
    IS_REJECTION_WORDS,
)


class DialogResult(BaseModel):
    full_answer: str
    reply_text: Optional[str] = None
    transfer_to_operator: bool = False
    completed_data: Optional[Dict[str, Any]] = None


class CallState(BaseModel):
    call_id: str
    step: DialogStep = DialogStep.GREETING

    incident_desc: Optional[str] = None
    address: Optional[str] = None
    caller_name: Optional[str] = None
    additional_info: Optional[str] = None

    current_answer: List[str] = Field(default_factory=list)
    last_active: float = Field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "incident_desc": self.incident_desc,
            "address": self.address,
            "caller_name": self.caller_name,
            "additional_info": self.additional_info,
        }


class NLPProcessor:
    def __init__(self):
        self.available = False
        try:
            from natasha import MorphVocab, NamesExtractor, AddrExtractor

            vocab = MorphVocab()
            self.names_extractor = NamesExtractor(vocab)
            self.addr_extractor = AddrExtractor(vocab)
            self.available = True
            logger.success("Natasha NLP (Simplified) загружена успешно.")
        except ImportError as e:
            logger.warning(f"Natasha недоступна ({e}). Fall-back режим активен.")

    def extract_address(self, text: str) -> str | None:
        if not self.available:
            return text

        matches = list(self.addr_extractor(text.title()))
        if matches:
            return " ".join(text[m.start : m.stop] for m in matches)

        words = set(text.lower().split())
        if words & ADDR_MARKERS or len(words) <= 4:
            return text

        return None

    def extract_name(self, text: str) -> str | None:
        if not self.available:
            return text

        matches = list(self.names_extractor(text.title()))
        if matches:
            f = matches[0].fact
            return " ".join(p.title() for p in [f.last, f.first, f.middle] if p)

        words = set(text.lower().split())
        if len(words) <= 3 and not (words & NAME_NOISE):
            return text.title()

        return None


class DialogManager:
    def __init__(self):
        self.states: Dict[str, CallState] = {}
        self.nlp = NLPProcessor()
        self.handlers = {
            DialogStep.GREETING: self._handle_greeting,
            DialogStep.WHAT_HAPPENED: self._handle_what_happened,
            DialogStep.ADDRESS: self._handle_address,
            DialogStep.CONFIRM_ADDRESS: self._handle_confirm_address,
            DialogStep.NAME: self._handle_name,
            DialogStep.ADD_INFO: self._handle_add_info,
        }

    def get_state(self, call_id: str) -> CallState:
        if call_id not in self.states:
            self.states[call_id] = CallState(call_id=call_id)
        return self.states[call_id]

    def remove_state(self, call_id: str):
        self.states.pop(call_id, None)

    def append_text(self, call_id: str, text: str):
        state = self.get_state(call_id)
        state.last_active = time.time()
        state.current_answer.append(text)

    def process_start(self, call_id: str) -> dict:
        state = self.get_state(call_id)
        state.step = DialogStep.GREETING
        return DialogResult(
            full_answer="",
            reply_text=GREETING_PHRASE,
        ).model_dump()

    def process_silence(self, call_id: str) -> dict:
        state = self.states.get(call_id)
        if not state:
            return DialogResult(full_answer="").model_dump()

        state.last_active = time.time()
        return DialogResult(
            full_answer="",
            reply_text=SILENCE_REPLY_MAP.get(state.step, "Повторите, пожалуйста."),
        ).model_dump()

    def process_complete_answer(self, call_id: str) -> dict:
        state = self.states.get(call_id)
        if not state or not state.current_answer:
            return DialogResult(full_answer="").model_dump()

        full_text = " ".join(state.current_answer)
        state.current_answer.clear()
        state.last_active = time.time()

        text_lower = full_text.lower()
        words = set(re.findall(r"[а-яё]+", text_lower))

        if (words & OPERATOR_WORDS) or (words & CRITICAL_WORDS):
            return DialogResult(
                full_answer=full_text, transfer_to_operator=True
            ).model_dump()

        handler = self.handlers.get(state.step)
        if handler:
            return handler(state, full_text, text_lower).model_dump()

        return DialogResult(full_answer=full_text).model_dump()

    def _is_confirmation(self, text_lower: str) -> bool:
        words = set(re.findall(r"[а-яё]+", text_lower))
        return len(words) <= 4 and bool(words & IS_CONFIRMATION_WORDS)

    def _handle_greeting(
        self, state: CallState, text: str, text_lower: str
    ) -> DialogResult:
        words = set(re.findall(r"[а-яё]+", text_lower))
        if words & GREETING_THREAT_WORDS:
            return DialogResult(full_answer=text, transfer_to_operator=True)

        state.step = DialogStep.WHAT_HAPPENED
        return DialogResult(full_answer=text, reply_text=WHAT_HAPPENED_PHRASE)

    def _handle_what_happened(
        self, state: CallState, text: str, text_lower: str
    ) -> DialogResult:
        state.incident_desc = text
        state.step = DialogStep.ADDRESS
        return DialogResult(
            full_answer=text,
            reply_text=ADDRESS_PHRASE,
        )

    def _handle_address(
        self, state: CallState, text: str, text_lower: str
    ) -> DialogResult:
        addr = self.nlp.extract_address(text)
        if not addr:
            return DialogResult(
                full_answer=text,
                reply_text=ADDRESS_FALLBACK_PHRASE,
            )

        state.address = addr
        state.step = DialogStep.CONFIRM_ADDRESS
        return DialogResult(
            full_answer=text, reply_text=ADDRESS_CONFIRM_PHRASE.format(addr=addr)
        )

    def _handle_confirm_address(
        self, state: CallState, text: str, text_lower: str
    ) -> DialogResult:
        if self._is_confirmation(text_lower):
            state.step = DialogStep.NAME
            return DialogResult(full_answer=text, reply_text=NAME_PROMPT_PHRASE)

        # Accept new address or fallback
        addr = self.nlp.extract_address(text)
        state.address = (
            addr if addr else text.replace("нет", "").strip() or "не распознано"
        )

        state.step = DialogStep.NAME
        return DialogResult(
            full_answer=text,
            reply_text=NAME_ADDRESS_CONFIRMED_PHRASE.format(address=state.address),
        )

    def _handle_name(
        self, state: CallState, text: str, text_lower: str
    ) -> DialogResult:
        name = self.nlp.extract_name(text)
        state.caller_name = name if name else text
        state.step = DialogStep.ADD_INFO
        return DialogResult(
            full_answer=text,
            reply_text=ADD_INFO_PHRASE,
        )

    def _handle_add_info(
        self, state: CallState, text: str, text_lower: str
    ) -> DialogResult:
        words = set(re.findall(r"[а-яё]+", text_lower))
        if len(words) <= 3 and (words & IS_REJECTION_WORDS):
            state.additional_info = "Нет"
        else:
            state.additional_info = text

        state.step = DialogStep.FINISHED
        return DialogResult(
            full_answer=text,
            reply_text=FINISHED_PHRASE,
            completed_data=state.to_dict(),
        )
