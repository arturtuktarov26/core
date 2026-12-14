from dataclasses import dataclass, field

from shared.schemas import STTResult


@dataclass
class Utterance:
    parts: dict[int, str] = field(default_factory=dict)
    last_index: int | None = None

    @property
    def complete(self) -> bool:
        return self.last_index is not None and len(self.parts) == self.last_index + 1


class UtteranceBuffer:
    """One call. VAD start events define the order of consecutive utterances."""

    def __init__(self):
        self.pending: dict[str, Utterance] = {}
        self.closed: set[str] = set()

    def start(self, utterance_id: str) -> bool:
        if utterance_id in self.closed or utterance_id in self.pending:
            return False
        self.pending[utterance_id] = Utterance()
        return True

    def add(self, result: STTResult) -> bool:
        key = result.utterance_id
        if not key or key in self.closed:
            return False
        utterance = self.pending.setdefault(key, Utterance())
        index = result.segment_index
        if index in utterance.parts:
            return False
        if utterance.last_index is not None and (result.is_final or index > utterance.last_index):
            return False
        if result.is_final:
            if any(previous > index for previous in utterance.parts):
                return False
            utterance.last_index = index
        utterance.parts[index] = result.text.strip()
        return True

    def consume(self) -> str:
        parts = []
        for utterance in self.pending.values():
            parts.extend(utterance.parts[i] for i in sorted(utterance.parts))
        self.closed.update(self.pending)
        self.pending.clear()
        return " ".join(filter(None, parts))

    @property
    def complete(self) -> bool:
        return all(item.complete for item in self.pending.values())
