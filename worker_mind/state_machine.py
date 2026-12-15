import re
import time
from typing import Optional

from pydantic import BaseModel, Field

from shared.schemas import DialogStep, DialogueMessage, DialogueOutcome, EdsDialogueFinished, TicketCard
from worker_mind.scenarios.base import DialogResult
from worker_mind.scenarios.ticket_status import TicketStatus
from shared.settings import settings
from worker_mind.address_parser import confirms_address, correct_address
from shared.phrases import (
    ADDRESS_CONFIRM_PHRASE,
    ADDRESS_LANDMARK_PHRASE,
    ADDRESS_PHRASE,
    CORRECT_ADDRESS,
    FINISHED_PHRASE,
    FULL_ADDRESS,
    GREETING_PHRASE,
    NAME_PROMPT_PHRASE,
    SILENCE_REPLY_MAP,
    TRANSFER_TO_OPERATOR_PHRASE,
)
from worker_mind.consts import (
    CRITICAL_WORDS,
    IS_CONFIRMATION_WORDS,
    NEGATIVE_WORDS,
    OPERATOR_ONLY_REQUESTS,
    OPERATOR_WORDS,
    UNKNOWN_ADDRESS_PHRASES,
)


class CallState(BaseModel):
    call_id: str
    notification: TicketStatus | None = None
    step: DialogStep = DialogStep.WHAT_HAPPENED
    started_at: float = Field(default_factory=time.time)
    last_active: float = Field(default_factory=time.time)
    current_answer: list[str] = Field(default_factory=list)
    messages: list[DialogueMessage] = Field(default_factory=list)
    description: Optional[str] = None
    address_raw: Optional[str] = None
    address_confirmed: bool = False
    address_rejected: bool = False
    caller_name: Optional[str] = None
    address_landmark_requested: bool = False
    retries: int = 0

    def consume_answer(self) -> str:
        answer = " ".join(self.current_answer).strip()
        self.current_answer.clear()
        if answer:
            self.messages.append(DialogueMessage(role="caller", text=answer))
        return answer

    def finish(self, outcome: DialogueOutcome) -> EdsDialogueFinished:
        self.consume_answer()
        return EdsDialogueFinished(
            call_id=self.call_id,
            event_id=f"eds:{self.call_id}:finished",
            started_at=self.started_at,
            outcome=outcome,
            description=self.description,
            address_raw=self.address_raw,
            address_confirmed=self.address_confirmed,
            caller_name=self.caller_name,
            messages=self.messages,
        )


class DialogManager:
    def __init__(self):
        self.states: dict[str, CallState] = {}
        self.handlers = {
            DialogStep.WHAT_HAPPENED: self._handle_description,
            DialogStep.ADDRESS: self._handle_address,
            DialogStep.CONFIRM_ADDRESS: self._handle_confirm_address,
            DialogStep.NAME: self._handle_name,
        }

    def _reply(self, state, text, next_step=None, outcome=None) -> DialogResult:
        if next_step is not None:
            state.step = next_step
            state.retries = 0
        state.messages.append(DialogueMessage(role="assistant", text=text))
        return DialogResult(reply_text=text, outcome=outcome)

    def _retry(self, state, text, outcome=DialogueOutcome.TRANSFERRED) -> DialogResult:
        state.retries += 1
        if state.retries >= 3:
            return self._reply(state, TRANSFER_TO_OPERATOR_PHRASE, outcome=outcome)
        return self._reply(state, text)

    def process_start(self, call_id: str, card: TicketCard | None = None) -> DialogResult:
        state = CallState(call_id=call_id)
        self.states[call_id] = state
        if card is not None:
            state.step = DialogStep.REPEAT_STATUS
            state.notification = TicketStatus(card=card)
            return state.notification.announce()
        return self._reply(state, GREETING_PHRASE)

    def process_silence(self, call_id: str) -> DialogResult:
        state = self.states[call_id]
        if state.notification:
            return state.notification.respond("")
        prompt = SILENCE_REPLY_MAP[state.step]
        if state.step == DialogStep.ADDRESS and state.address_landmark_requested:
            prompt = ADDRESS_LANDMARK_PHRASE
        return self._retry(state, prompt, outcome=DialogueOutcome.TIMEOUT)

    def process_complete_answer(self, call_id: str) -> DialogResult:
        state = self.states[call_id]
        answer = state.consume_answer()
        if not answer:
            return DialogResult()

        words = set(re.findall(r"[а-яё]+", answer.lower()))
        if words & (OPERATOR_WORDS | CRITICAL_WORDS):
            return self._reply(state, TRANSFER_TO_OPERATOR_PHRASE, outcome=DialogueOutcome.TRANSFERRED)

        if state.notification:
            return state.notification.respond(answer)
        return self.handlers[state.step](state, answer, words)

    def _confirmed(self, words) -> bool:
        return len(words) <= 4 and bool(words & IS_CONFIRMATION_WORDS) and not words & NEGATIVE_WORDS

    def _handle_description(self, state, answer, words):
        state.description = answer
        if any(phrase in answer.lower() for phrase in OPERATOR_ONLY_REQUESTS):
            return self._reply(state, TRANSFER_TO_OPERATOR_PHRASE, outcome=DialogueOutcome.TRANSFERRED)
        return self._reply(state, ADDRESS_PHRASE, DialogStep.ADDRESS)

    def _handle_address(self, state, answer, words):
        if any(phrase in answer.lower() for phrase in UNKNOWN_ADDRESS_PHRASES):
            state.address_landmark_requested = True
            return self._retry(state, ADDRESS_LANDMARK_PHRASE)
        state.address_raw = answer
        state.address_rejected = False
        return self._reply(state, ADDRESS_CONFIRM_PHRASE.format(addr=answer), DialogStep.CONFIRM_ADDRESS)

    def _handle_confirm_address(self, state, answer, words):
        if settings.enable_address_correction:
            if any(phrase in answer.lower() for phrase in UNKNOWN_ADDRESS_PHRASES):
                state.step = DialogStep.ADDRESS
                state.address_landmark_requested = True
                return self._retry(state, ADDRESS_LANDMARK_PHRASE)
            if confirms_address(answer) and not state.address_rejected:
                state.address_confirmed = True
                return self._reply(state, NAME_PROMPT_PHRASE, DialogStep.NAME)
            corrected = correct_address(state.address_raw or "", answer)
            if not corrected:
                state.address_rejected = True
                return self._retry(state, FULL_ADDRESS)
            if corrected == state.address_raw and not state.address_rejected:
                return self._retry(state, ADDRESS_CONFIRM_PHRASE.format(addr=corrected))
            state.address_raw = corrected
            state.address_rejected = False
            state.address_confirmed = False
            state.retries = 0
            return self._reply(state, ADDRESS_CONFIRM_PHRASE.format(addr=corrected))
        if self._confirmed(words):
            state.address_confirmed = True
            return self._reply(state, NAME_PROMPT_PHRASE, DialogStep.NAME)
        correction = re.sub(
            r"^(?:(?:нет|неверно|неправильно|не правильно)(?=[\s,.!?]|$)[\s,.!?]*)+",
            "",
            answer,
            flags=re.IGNORECASE,
        ).strip()
        if not correction or correction.lower() == "не так":
            return self._retry(state, CORRECT_ADDRESS)
        state.address_raw = correction
        return self._retry(state, ADDRESS_CONFIRM_PHRASE.format(addr=correction))

    def _handle_name(self, state, answer, words):
        if answer.lower().strip(" .,!") not in {"нет", "пропустить", "не хочу", "не скажу"}:
            state.caller_name = answer
        return self._reply(state, FINISHED_PHRASE, outcome=DialogueOutcome.COMPLETED)
