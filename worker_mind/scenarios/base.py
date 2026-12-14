from pydantic import BaseModel

from shared.schemas import DialogueOutcome


class DialogResult(BaseModel):
    reply_text: str | None = None
    outcome: DialogueOutcome | None = None
    announces_status: bool = False
