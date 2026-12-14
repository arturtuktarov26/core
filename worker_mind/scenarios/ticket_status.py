import re

from pydantic import BaseModel

from shared.schemas import DialogueOutcome, TicketCard
from worker_mind.scenarios.base import DialogResult


DIGITS = "ноль один два три четыре пять шесть семь восемь девять".split()
SEPARATORS = {"-": "дефис", "/": "дробь"}
REPEAT_QUESTION = "Хотите, чтобы я повторила информацию?"
GOODBYE = "Спасибо. До свидания!"


def spoken_number(number: str) -> str:
    groups = []
    for part in re.findall(r"[0-9]{1,3}|[-/]", number):
        if part in SEPARATORS:
            groups.append(SEPARATORS[part])
        else:
            groups.append(" ".join(DIGITS[int(digit)] for digit in part))
    return ", ".join(groups)


class TicketStatus(BaseModel):
    card: TicketCard
    repeats: int = 0
    clarifications: int = 0
    playback_completed: bool = False

    def announce(self) -> DialogResult:
        intro = "Здравствуйте! Единая диспетчерская служба Липецкой области. " if not self.repeats else ""
        status = self.card.status.rstrip(".!?")
        text = f"{intro}Заявка номер {spoken_number(self.card.ticket_number)}. Статус — {status}."
        if self.repeats >= 2:
            return DialogResult(
                reply_text=f"{text} {GOODBYE}", outcome=DialogueOutcome.COMPLETED, announces_status=True
            )
        return DialogResult(reply_text=f"{text} {REPEAT_QUESTION}", announces_status=True)

    def respond(self, answer: str) -> DialogResult:
        words = set(re.findall(r"[а-яё]+", answer.lower()))
        missed = "не" in words and bool(words & {"расслышал", "расслышала", "услышал", "услышала"})
        if not missed and words & {"нет", "не", "хватит", "достаточно"}:
            return DialogResult(reply_text=GOODBYE, outcome=DialogueOutcome.COMPLETED)
        if missed or words & {"да", "ага", "угу", "хочу", "повтори", "повторите", "повторить", "ещё", "еще"}:
            self.repeats += 1
            self.clarifications = 0
            return self.announce()
        if words & {"понятно", "спасибо"}:
            return DialogResult(reply_text=GOODBYE, outcome=DialogueOutcome.COMPLETED)
        self.clarifications += 1
        if self.clarifications >= 2:
            return DialogResult(reply_text=GOODBYE, outcome=DialogueOutcome.COMPLETED)
        return DialogResult(reply_text="Повторить номер и статус заявки? Скажите да или нет.")
