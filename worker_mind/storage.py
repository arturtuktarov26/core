import sqlite3
from contextlib import closing
from pathlib import Path

from shared.schemas import EdsDialogueFinished


class DialogueStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS dialogues (
                    event_id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    sent INTEGER NOT NULL DEFAULT 0
                )
            """)

    def save(self, event: EdsDialogueFinished) -> None:
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute(
                "INSERT INTO dialogues (event_id, payload) VALUES (?, ?) "
                "ON CONFLICT (event_id) DO NOTHING",
                (event.event_id, event.model_dump_json()),
            )

    def pending(self) -> list[tuple[str, str]]:
        with closing(sqlite3.connect(self.path)) as connection:
            return connection.execute(
                "SELECT event_id, payload FROM dialogues WHERE sent = 0 ORDER BY rowid LIMIT 100"
            ).fetchall()

    def mark_sent(self, event_id: str) -> None:
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("UPDATE dialogues SET sent = 1 WHERE event_id = ?", (event_id,))
