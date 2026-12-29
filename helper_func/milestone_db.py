from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import starmap
from pathlib import Path
from typing import TYPE_CHECKING

from persona_db.helper_func import TWTZ

if TYPE_CHECKING:
    from helper_func.milestone import Milestone, SnapshotProject

MILESTONE_DB_PATH = "config/milestones.db"

# announce_state
SILENT = "silent"  # announce was false
PENDING = "pending"  # still to be announced
DONE = "done"  # announced, or too old to announce


def sent_at(message_id: int) -> datetime:
    """When Discord received a message: its id holds the milliseconds since 2015."""
    return datetime.fromtimestamp(((message_id >> 22) + 1420070400000) / 1000, tz=UTC)


@dataclass(frozen=True)
class BoardRow:
    project: str
    summary: str
    message_id: int

    @property
    def date(self) -> str:
        return sent_at(self.message_id).astimezone(TWTZ).date().isoformat()


@dataclass(frozen=True)
class PendingAnnouncement:
    event_id: str
    project: str
    summary: str
    message_id: int


@dataclass(frozen=True)
class SnapshotCandidate:
    event_id: str
    message_id: int
    state: str


class MilestoneDatabase:
    """Received milestones, in their own file: nothing here belongs to a persona or a chat. No discord import, so
    that the WebUI can read it later.

    `message_id` (a Discord snowflake) is the only clock: it orders milestones and holds the time they were sent.
    """

    def __init__(self, db_path: str = MILESTONE_DB_PATH):
        self.path = Path(db_path).resolve() if db_path != ":memory:" else None
        self._conn = sqlite3.connect(db_path, isolation_level=None)
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS milestones (
                event_id TEXT PRIMARY KEY,
                message_id INTEGER NOT NULL,
                project TEXT NOT NULL,
                summary TEXT NOT NULL,
                machine TEXT NOT NULL,
                created_at TEXT NOT NULL,
                announce_state TEXT NOT NULL
            )
            """
        )
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(milestones)")}
            for name, definition in (("schema", "TEXT NOT NULL DEFAULT 'milestone.v1'"),
                                     ("project_id", "TEXT"), ("public_state", "TEXT")):
                if name not in columns:
                    self._conn.execute(f"ALTER TABLE milestones ADD COLUMN {name} {definition}")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS snapshot_revisions (
                    project_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, fingerprint TEXT NOT NULL
                )
            """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS snapshot_grants (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1), generation INTEGER NOT NULL, signature TEXT NOT NULL
                )
            """)
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_milestones_project ON milestones (project, message_id)")
        # backfill:<channel id> = last message read by the backfill, board:<channel id> = the board message
        self._conn.execute("CREATE TABLE IF NOT EXISTS milestone_state (key TEXT PRIMARY KEY, value INTEGER NOT NULL)")

    def close(self) -> None:
        self._conn.close()

    def record(self, milestone: Milestone, message_id: int, machine: str) -> bool:
        """Store a milestone once per event_id. True when something changed.

        When the same event was sent twice, the earlier message counts, whichever arrives here first: a live
        message can overtake the backfill, and the result must not depend on that. An announcement that was
        already made stays made."""
        cursor = self._conn.execute(
            """
            INSERT INTO milestones (event_id, message_id, project, summary, machine, created_at, announce_state,
                                    schema, project_id, public_state)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(event_id) DO UPDATE SET
                message_id = excluded.message_id,
                project = excluded.project,
                summary = excluded.summary,
                machine = excluded.machine,
                created_at = excluded.created_at,
                schema = excluded.schema,
                project_id = excluded.project_id,
                public_state = excluded.public_state,
                announce_state = CASE announce_state WHEN 'done' THEN 'done' ELSE excluded.announce_state END
            WHERE excluded.message_id < milestones.message_id
            """,
            (milestone.event_id, message_id, milestone.project, milestone.summary, machine, milestone.created_at,
             PENDING if milestone.announce else SILENT, milestone.schema, milestone.project_id, milestone.state),
        )
        return cursor.rowcount > 0

    def latest_public(self, entry: SnapshotProject) -> SnapshotCandidate | None:
        row = self._conn.execute("""
            SELECT event_id, message_id, public_state FROM milestones
            WHERE schema = 'milestone.v2' AND project = ? AND project_id = ? AND public_state IS NOT NULL
            ORDER BY message_id DESC, event_id DESC LIMIT 1
        """, (entry.source_project, entry.project_id)).fetchone()
        return SnapshotCandidate(*row) if row else None

    def next_revision(self, project_id: str, fingerprint: str) -> int:
        row = self._conn.execute(
            "SELECT revision, fingerprint FROM snapshot_revisions WHERE project_id = ?", (project_id,)
        ).fetchone()
        return row[0] + int(row[1] != fingerprint) if row else 1

    def next_grant(self, projects: tuple[SnapshotProject, ...]) -> tuple[int, str]:
        grants = {p.project_id: [p.source_project, p.display_name] for p in projects}
        row = self._conn.execute("SELECT generation, signature FROM snapshot_grants").fetchone()
        generation = 1
        if row:
            generation, previous = row
            if any(key not in grants or grants[key][0] != source
                   for key, (source, _) in json.loads(previous).items()):
                generation += 1
        return generation, json.dumps(grants, sort_keys=True)

    def commit_publication(self, grant: tuple[int, str], revisions: list[tuple[str, int, str]],
                           temporary: Path, target: Path) -> None:
        """Single publisher. Commit versions first so a failed SQLite commit cannot expose an unrecorded version.
        On replacement failure restore only publication metadata, never the concurrently ingested milestones.
        """
        previous = self._conn.execute("SELECT generation, signature FROM snapshot_grants").fetchone()
        prior = {row[0]: row for row in self._conn.execute(
            "SELECT project_id, revision, fingerprint FROM snapshot_revisions"
        )}
        changed = [row for row in revisions if prior.get(row[0]) != row]
        if previous == grant and not changed:
            temporary.replace(target)
            return

        self._save_versions(grant, changed)
        try:
            temporary.replace(target)  # os.replace on the same filesystem
        except OSError:
            restore = [prior[key] for key, _, _ in changed if key in prior]
            created = [(key,) for key, _, _ in changed if key not in prior]
            self._save_versions(previous, restore, created)
            raise

    def _save_versions(self, grant: tuple[int, str] | None, revisions: list[tuple[str, int, str]],
                       undo_new: list[tuple[str]] | None = None) -> None:
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            if grant is None:
                self._conn.execute("DELETE FROM snapshot_grants")
            else:
                self._conn.execute("INSERT OR REPLACE INTO snapshot_grants VALUES (1, ?, ?)", grant)
            if undo_new:  # Only undo failed first publications. Revocation always retains the revision.
                self._conn.executemany("DELETE FROM snapshot_revisions WHERE project_id = ?", undo_new)
            self._conn.executemany("INSERT OR REPLACE INTO snapshot_revisions VALUES (?, ?, ?)", revisions)

    def latest_per_project(self) -> list[BoardRow]:
        """The newest milestone of every project, most recently updated project first."""
        rows = self._conn.execute(
            # SQLite takes the other columns from the row that holds the MAX
            "SELECT project, summary, MAX(message_id) AS newest FROM milestones GROUP BY project ORDER BY newest DESC"
        )
        return list(starmap(BoardRow, rows))

    def pending_announcements(self) -> list[PendingAnnouncement]:
        rows = self._conn.execute(
            "SELECT event_id, project, summary, message_id FROM milestones WHERE announce_state = ? ORDER BY message_id",
            (PENDING,),
        )
        return list(starmap(PendingAnnouncement, rows))

    def set_announce_state(self, event_id: str, state: str) -> None:
        self._conn.execute("UPDATE milestones SET announce_state = ? WHERE event_id = ?", (state, event_id))

    def _get(self, key: str) -> int | None:
        row = self._conn.execute("SELECT value FROM milestone_state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def _set(self, key: str, value: int) -> None:
        self._conn.execute("INSERT OR REPLACE INTO milestone_state (key, value) VALUES (?, ?)", (key, value))

    def backfill_position(self, channel_id: int) -> int:
        return self._get(f"backfill:{channel_id}") or 0

    def set_backfill_position(self, channel_id: int, message_id: int) -> None:
        self._set(f"backfill:{channel_id}", message_id)

    def board_message(self, channel_id: int) -> int | None:
        return self._get(f"board:{channel_id}")

    def set_board_message(self, channel_id: int, message_id: int) -> None:
        self._set(f"board:{channel_id}", message_id)


# ---------------------------------------------------------------------- reading from outside the cog

@dataclass(frozen=True)
class StoredMilestone:
    project: str
    summary: str
    machine: str
    message_id: int


@dataclass(frozen=True)
class ProjectSummary:
    project: str
    count: int
    message_id: int  # of the newest milestone


@dataclass(frozen=True)
class MilestoneOverview:
    projects: list[ProjectSummary]  # every project, most recently updated first
    items: list[StoredMilestone]  # newest first


def read_milestones(db_path: str = MILESTONE_DB_PATH, *, project: str | None = None,
                    limit: int = 200) -> MilestoneOverview | None:
    """What is stored right now (`limit` -1 = every item); None when there is no database. Opened read-only for this one call, so it never
    creates the file (MilestoneDatabase does) and never gets in the bot's way. May raise sqlite3.Error."""
    path = Path(db_path).resolve()
    if not path.is_file():
        return None
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5, isolation_level=None)) as conn:
        conn.execute("BEGIN")  # one snapshot for both queries, so the totals match the list; closing ends it
        projects = conn.execute(
            "SELECT project, COUNT(*), MAX(message_id) AS newest FROM milestones GROUP BY project ORDER BY newest DESC"
        ).fetchall()
        items = conn.execute(
            "SELECT project, summary, machine, message_id FROM milestones WHERE ? IS NULL OR project = ? "
            "ORDER BY message_id DESC LIMIT ?", (project, project, limit)
        ).fetchall()
    return MilestoneOverview(list(starmap(ProjectSummary, projects)), list(starmap(StoredMilestone, items)))
