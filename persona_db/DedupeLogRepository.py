from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from persona_db.helper_func import SQLiteRepository, iso_timestamp

if TYPE_CHECKING:
    from sqlite3 import Connection

# How one (existing memory, candidate note) comparison in ChatContextManager.already_known was decided.
STAGE_EXACT = "exact"  # identical after normalization: blocked without asking Jev
STAGE_JEV = "jev"  # lexical overlap >= threshold, then Jev scored the pair
STAGE_JEV_ERROR = "jev_error"  # Jev failed or timed out: kept (fail open)
STAGE_LEXICAL = "lexical"  # Jev off: word coverage + CHANGE_MARKERS decided alone
STAGE_BELOW = "below"  # best candidate under the overlap threshold: never reached Jev (kept)
STAGES = (STAGE_EXACT, STAGE_JEV, STAGE_JEV_ERROR, STAGE_LEXICAL, STAGE_BELOW)

# What the pair really is. Only a duplicate should be blocked; blocking anything else loses a fact.
LABEL_DUPLICATE = "duplicate"
LABEL_NEW_INFO = "new_info"  # adds a detail or a new fact
LABEL_UPDATE = "update"  # negation, plan -> done, a changed value
LABELS = (LABEL_DUPLICATE, LABEL_NEW_INFO, LABEL_UPDATE)

_COLUMNS = (
    "log_uid, persona_uid, user_uid, subject, note, source_label, source_text, stage, coverage, has_new_info, "
    "status_change, blocked, coverage_threshold, max_new, max_change, label, labeled_by, created_at"
)


@dataclass
class DedupeLogRow:
    log_uid: int
    persona_uid: int
    user_uid: int | None
    subject: str  # the speaker's name, as Jev saw it ("關於{subject}：…")
    note: str
    source_label: str
    source_text: str
    stage: str
    coverage: float | None
    has_new_info: float | None
    status_change: float | None
    blocked: bool
    coverage_threshold: float | None
    max_new: float | None
    max_change: float | None
    label: str | None
    labeled_by: str | None
    created_at: str


def _row(row: tuple) -> DedupeLogRow:
    values = list(row)
    values[11] = bool(values[11])
    return DedupeLogRow(*values)


class DedupeLogRepository(SQLiteRepository):
    """Every pair `remember` dedupe compared, with its scores and decision, so thresholds can be evaluated later.

    Blocked notes are never stored anywhere else, so this is the only place a wrongly blocked update shows up.
    """

    def create_tables(self, conn: Connection) -> None:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS dedupe_log (
                log_uid INTEGER PRIMARY KEY AUTOINCREMENT,
                persona_uid INTEGER NOT NULL,
                user_uid INTEGER DEFAULT NULL,
                subject TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL,
                source_label TEXT NOT NULL,
                source_text TEXT NOT NULL,
                stage TEXT NOT NULL CHECK(stage IN {STAGES!r}),
                coverage REAL DEFAULT NULL,
                has_new_info REAL DEFAULT NULL,
                status_change REAL DEFAULT NULL,
                blocked INTEGER NOT NULL,
                coverage_threshold REAL DEFAULT NULL,
                max_new REAL DEFAULT NULL,
                max_change REAL DEFAULT NULL,
                label TEXT DEFAULT NULL CHECK(label IS NULL OR label IN {LABELS!r}),
                labeled_by TEXT DEFAULT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dedupe_log_persona ON dedupe_log (persona_uid, log_uid)")

    def record(
        self,
        persona_uid: int,
        user_uid: int | None,
        subject: str,
        note: str,
        source_label: str,
        source_text: str,
        stage: str,
        *,
        blocked: bool,
        coverage: float | None = None,
        has_new_info: float | None = None,
        status_change: float | None = None,
        coverage_threshold: float | None = None,
        max_new: float | None = None,
        max_change: float | None = None,
    ) -> int:
        with self.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO dedupe_log (persona_uid, user_uid, subject, note, source_label, source_text, stage, coverage,
                    has_new_info, status_change, blocked, coverage_threshold, max_new, max_change, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (persona_uid, user_uid, subject, note, source_label, source_text, stage, coverage, has_new_info, status_change,
                 int(blocked), coverage_threshold, max_new, max_change, iso_timestamp()),
            )
            return int(cursor.lastrowid or 0)

    def list(
        self, persona_uid: int | None = None, *, labeled: bool | None = None, limit: int | None = None
    ) -> list[DedupeLogRow]:
        """Oldest first. `labeled` True/False keeps only rows with/without a label."""
        where, params = [], []
        if persona_uid is not None:
            where.append("persona_uid = ?")
            params.append(persona_uid)
        if labeled is not None:
            where.append("label IS NOT NULL" if labeled else "label IS NULL")
        sql = f"SELECT {_COLUMNS} FROM dedupe_log"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY log_uid"
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        with self.connection() as conn:
            return [_row(r) for r in conn.execute(sql, params).fetchall()]

    def set_label(self, log_uid: int, label: str | None, labeled_by: str | None) -> bool:
        if label is not None and label not in LABELS:
            msg = f"unknown dedupe label {label!r} (expected one of {LABELS})"
            raise ValueError(msg)
        with self.connection() as conn:
            cursor = conn.execute(
                "UPDATE dedupe_log SET label = ?, labeled_by = ? WHERE log_uid = ?",
                (label, labeled_by if label is not None else None, log_uid),
            )
            return cursor.rowcount > 0
