import re
import time
from typing import Dict, List, Optional

from pydantic import BaseModel, Field

from shared.schemas import DialogStep
from worker_mind.consts import (
    ADD_INFO_PHRASE,
    ADDRESS_CONFIRM_PHRASE,
    ADDRESS_LANDMARK_PHRASE,
    ADDRESS_PHRASE,
    CRITICAL_WORDS,
    FINISHED_PHRASE,
    GREETING_PHRASE,
    GREETING_THREAT_WORDS,
    IS_CONFIRMATION_WORDS,
    NAME_ADDRESS_CONFIRMED_PHRASE,
    NAME_PROMPT_PHRASE,
    OPERATOR_WORDS,
    SILENCE_REPLY_MAP,
    TRANSFER_TO_OPERATOR_PHRASE,
    UNKNOWN_ADDRESS_PHRASES,
    WHAT_HAPPENED_PHRASE,
)


class DialogResult(BaseModel):
    full_answer: str
    reply_text: Optional[str] = None
    transfer_to_operator: bool = False
    completed_dialogue: Optional[str] = None


def clean_corrected_address(text: str) -> str:
    cleaned = re.sub(
        r"\b(?:не\s+правильно|нет|неверно|не|другой)\b[\s,.:;!?-]*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,.:;!?-")
    return cleaned or "не распознано"


class CallState(BaseModel):
    call_id: str
    step: DialogStep = DialogStep.GREETING
    address_landmark_requested: bool = False
    current_answer: List[str] = Field(default_factory=list)
    dialog_history: List[Dict[str, str]] = Field(default_factory=list)
    last_active: float = Field(default_factory=time.time)

    def add_dialog_message(self, role: str, text: str) -> None:
        text = text.strip()
        if text:
            self.dialog_history.append({"role": role, "text": text})

    def render_dialogue(self) -> str:
        return "\n".join(
            f"{message['role']}: {message['text']}"
            for message in self.dialog_history
        )


class DialogManager:
    def __init__(self):
        self.states: Dict[str, CallState] = {}
        self.handlers = {
            DialogStep.GREETING: self._handle_greeting,
            DialogStep.WHAT_HAPPENED: self._handle_what_happened,
            DialogStep.ADDRESS: self._handle_address,
            DialogStep.CONFIRM_ADDRESS: self._handle_confirm_address,
            DialogStep.NAME: self._handle_name,
            DialogStep.ADD_INFO: self._handle_add_info,
        }

    def _result(
        self,
        state: Optional[CallState],
        full_answer: str,
        reply_text: Optional[str] = None,
        transfer_to_operator: bool = False,
        completed_dialogue: Optional[str] = None,
    ) -> DialogResult:
        if transfer_to_operator and reply_text is None:
            reply_text = TRANSFER_TO_OPERATOR_PHRASE

        if state and reply_text:
            state.add_dialog_message("Оператор 112", reply_text)

        return DialogResult(
            full_answer=full_answer,
            reply_text=reply_text,
            transfer_to_operator=transfer_to_operator,
            completed_dialogue=completed_dialogue,
        )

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
        return self._result(
            state,
            full_answer="",
            reply_text=GREETING_PHRASE,
        ).model_dump()

    def process_silence(self, call_id: str) -> dict:
        state = self.states.get(call_id)
        if not state:
            return DialogResult(full_answer="").model_dump()

        state.last_active = time.time()
        reply_text = SILENCE_REPLY_MAP.get(state.step, "Повторите, пожалуйста.")
        if state.step == DialogStep.ADDRESS and state.address_landmark_requested:
            reply_text = ADDRESS_LANDMARK_PHRASE

        return self._result(
            state,
            full_answer="",
            reply_text=reply_text,
        ).model_dump()

    def process_complete_answer(self, call_id: str) -> dict:
        state = self.states.get(call_id)
        if not state or not state.current_answer:
            return DialogResult(full_answer="").model_dump()

        full_text = " ".join(state.current_answer)
        state.current_answer.clear()
        state.last_active = time.time()
        state.add_dialog_message("Абонент", full_text)

        text_lower = full_text.lower()
        words = set(re.findall(r"[а-яё]+", text_lower))

        if (words & OPERATOR_WORDS) or (words & CRITICAL_WORDS):
            return self._result(
                state,
                full_answer=full_text,
                transfer_to_operator=True,
            ).model_dump()

        handler = self.handlers.get(state.step)
        if handler:
            return handler(state, full_text, text_lower).model_dump()

        return self._result(state, full_answer=full_text).model_dump()

    def _is_confirmation(self, text_lower: str) -> bool:
        words = set(re.findall(r"[а-яё]+", text_lower))
        return len(words) <= 4 and bool(words & IS_CONFIRMATION_WORDS)

    def _is_unknown_address(self, text_lower: str) -> bool:
        return any(phrase in text_lower for phrase in UNKNOWN_ADDRESS_PHRASES)

    def _handle_greeting(
        self, state: CallState, text: str, text_lower: str
    ) -> DialogResult:
        words = set(re.findall(r"[а-яё]+", text_lower))
        if words & GREETING_THREAT_WORDS:
            return self._result(state, full_answer=text, transfer_to_operator=True)

        state.step = DialogStep.WHAT_HAPPENED
        return self._result(state, full_answer=text, reply_text=WHAT_HAPPENED_PHRASE)

    def _handle_what_happened(
        self, state: CallState, text: str, text_lower: str
    ) -> DialogResult:
        state.step = DialogStep.ADDRESS
        state.address_landmark_requested = False
        return self._result(
            state,
            full_answer=text,
            reply_text=ADDRESS_PHRASE,
        )

    def _handle_address(
        self, state: CallState, text: str, text_lower: str
    ) -> DialogResult:
        if self._is_unknown_address(text_lower) and not state.address_landmark_requested:
            state.address_landmark_requested = True
            return self._result(
                state,
                full_answer=text,
                reply_text=ADDRESS_LANDMARK_PHRASE,
            )

        state.step = DialogStep.CONFIRM_ADDRESS
        state.address_landmark_requested = False
        return self._result(
            state,
            full_answer=text,
            reply_text=ADDRESS_CONFIRM_PHRASE.format(addr=text),
        )

    def _handle_confirm_address(
        self, state: CallState, text: str, text_lower: str
    ) -> DialogResult:
        if self._is_confirmation(text_lower):
            state.step = DialogStep.NAME
            return self._result(state, full_answer=text, reply_text=NAME_PROMPT_PHRASE)

        corrected_address = clean_corrected_address(text)
        state.step = DialogStep.NAME
        return self._result(
            state,
            full_answer=text,
            reply_text=NAME_ADDRESS_CONFIRMED_PHRASE.format(address=corrected_address),
        )

    def _handle_name(
        self, state: CallState, text: str, text_lower: str
    ) -> DialogResult:
        state.step = DialogStep.ADD_INFO
        return self._result(
            state,
            full_answer=text,
            reply_text=ADD_INFO_PHRASE,
        )

    def _handle_add_info(
        self, state: CallState, text: str, text_lower: str
    ) -> DialogResult:
        state.step = DialogStep.FINISHED
        reply_text = FINISHED_PHRASE
        state.add_dialog_message("Оператор 112", reply_text)
        return DialogResult(
            full_answer=text,
            reply_text=reply_text,
            completed_dialogue=state.render_dialogue(),
        )
