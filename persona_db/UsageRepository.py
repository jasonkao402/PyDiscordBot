from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from persona_db.helper_func import SQLiteRepository

if TYPE_CHECKING:
    from sqlite3 import Connection


@dataclass
class UsageRow:
    day: str
    model: str
    kind: str  # "chat" | "tool" | "dream" | "jev"
    requests: int
    errors: int
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    cost: float


class UsageRepository(SQLiteRepository):
    """Daily request / token counters per (day, model, kind). Survives restarts."""

    def create_tables(self, conn: Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS llm_usage (
                day TEXT NOT NULL,
                model TEXT NOT NULL,
                kind TEXT NOT NULL,
                requests INTEGER NOT NULL DEFAULT 0,
                errors INTEGER NOT NULL DEFAULT 0,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                cached_tokens INTEGER NOT NULL DEFAULT 0,
                cost REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (day, model, kind)
            )
            """
        )

    def record(
        self,
        day: str,
        model: str,
        kind: str,
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cached_tokens: int = 0,
        cost: float = 0.0,
        error: bool = False,
    ) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO llm_usage (day, model, kind, requests, errors, prompt_tokens, completion_tokens, cached_tokens, cost)
                VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?)
                ON CONFLICT(day, model, kind) DO UPDATE SET
                    requests = requests + 1,
                    errors = errors + excluded.errors,
                    prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                    completion_tokens = completion_tokens + excluded.completion_tokens,
                    cached_tokens = cached_tokens + excluded.cached_tokens,
                    cost = cost + excluded.cost
                """,
                (day, model, kind, int(error), prompt_tokens, completion_tokens, cached_tokens, cost),
            )

    def list_day(self, day: str) -> list[UsageRow]:
        with self.connection() as conn:
            cursor = conn.execute(
                """
                SELECT day, model, kind, requests, errors, prompt_tokens, completion_tokens, cached_tokens, cost
                FROM llm_usage WHERE day = ? ORDER BY model, kind
                """,
                (day,),
            )
            return [UsageRow(*row) for row in cursor.fetchall()]

    def requests_for(self, day: str, model: str) -> int:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(requests), 0) FROM llm_usage WHERE day = ? AND model = ?", (day, model)
            ).fetchone()
            return int(row[0])
