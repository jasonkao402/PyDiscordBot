from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from persona_db.helper_func import iso_timestamp


class PersonaVisibility(Enum):
    PRIVATE = 0
    PUBLIC = 1

    def __str__(self):
        return self.name

@dataclass
class Persona:
    uid: int
    persona_name: str
    content: str
    owner_uid: int
    # visibility: PersonaVisibility
    is_public: bool
    allowed_role_ids: set[int]
    created_at: str = field(default_factory=iso_timestamp)
    updated_at: str = field(default_factory=iso_timestamp)
    last_interaction_recv_at: str | None = None
    interaction_count: int = 0  # unused for now

    def check_perm_full(self, user_id: int, user_role_ids: set[int] | None = None) -> bool:
        if user_role_ids is None:
            user_role_ids = set()
        if self.owner_uid == user_id:
            return True
        return any(role_id in self.allowed_role_ids for role_id in user_role_ids)

    def check_perm_basic(self, user_id: int, user_role_ids: set[int] | None = None) -> bool:
        if user_role_ids is None:
            user_role_ids = set()
        if self.is_public:
            return True
        return self.check_perm_full(user_id, user_role_ids)

    def __str__(self):
        return f"Persona(uid={self.uid:3d}, persona={self.persona_name}, owner_uid={self.owner_uid}, is_public={self.is_public})"

@dataclass
class PersonaPartial:
    uid: int
    persona_name: str
    owner_uid: int
    is_public: bool

    def __str__(self):
        return f"PersonaPartial(uid={self.uid:3d}, persona={self.persona_name}, owner_uid={self.owner_uid}, is_public={self.is_public})"

@dataclass
class DiscordUser:
    user_uid: int
    selected_persona_uid: int
    last_interaction_send_at: str | None = None
    interaction_count: int = 0  # unused for now
    last_payout_at: str | None = None
    balance: int = 0
    preferred_name: str | None = None
    descr: str | None = None

    def __str__(self):
        return f"DiscordUser(user_uid={self.user_uid}, selected_persona_uid={self.selected_persona_uid}, balance={self.balance})"

    def set_balance(self, amount: int):
        self.balance = amount

    def adjust_balance(self, delta: int):
        if self.balance + delta < 0:
            msg = "Insufficient balance"
            raise ValueError(msg)
        self.balance += delta


ORIGIN_PROACTIVE = "proactive"


@dataclass
class ChatInteraction:
    """One user turn + persona reply. This is the "transcript" layer of the memory hierarchy."""

    msg_uid: int  # PK
    user_uid: int  # FK
    persona_uid: int  # FK
    created_at: str = field(default_factory=iso_timestamp)
    is_memorized: bool = False  # True once a dreaming pass has consolidated this turn
    main_content: str = ""
    summary: str = ""
    user_prompt: str = ""  # raw prompt, without the "<name> said" prefix
    user_internal_name: str | None = None  # OpenAI `name` field (^[a-zA-Z0-9_-]{1,64}$)
    user_display_name: str | None = None  # name the persona calls the user
    jev_intent: str | None = None
    jev_topic: str | None = None
    jev_memorable: float | None = None
    jev_impact: float | None = None
    # mailbox batch with several speakers: every sender in order (user_uid is the first). [] = one speaker, and
    # then user_prompt is that speaker's words; with several, user_prompt is already "A said …\nB said …".
    participant_uids: list[int] = field(default_factory=list)
    # None = the user spoke; ORIGIN_PROACTIVE = the persona started the conversation and user_prompt is a
    # synthetic 「（persona 主動找 name 聊：理由）」 line, not words of the user
    origin: str | None = None

    @property
    def multi_speaker(self) -> bool:
        return len(self.participant_uids) > 1

    @property
    def raw_prompt(self) -> bool:
        """user_prompt is shown as is, never as "<name> said …" (a batch names everyone; a proactive turn
        has no words of the user)."""
        return self.multi_speaker or self.origin == ORIGIN_PROACTIVE

    @property
    def speaker_uids(self) -> list[int]:
        return self.participant_uids if self.multi_speaker else [self.user_uid]

    @property
    def chat_text(self):
        return f"User Prompt: {self.user_prompt}\nMain Content: {self.main_content}"

@dataclass
class PersonaMemories:
    """Legacy /memo summaries. Migrated into MemoryNote on first start, kept for reference."""

    memory_uid: int  # PK
    memory_content: str
    persona_uid: int  # FK
    source_msg_uids: list[int]
    created_at: str = field(default_factory=iso_timestamp)
    updated_at: str = field(default_factory=iso_timestamp)


SHARED_SUBJECT = "shared"
# Events capped off the shared page (helper_func.memory_page_format.cap_shared_events): searchable, never in the
# index, never shown to dreaming.
SHARED_ARCHIVE_SUBJECT = "shared:archive"


def user_subject(user_uid: int) -> str:
    return f"user:{user_uid}"


@dataclass
class MemoryPage:
    """A wiki-style page the persona keeps about one subject (a user, or the shared channel page)."""

    page_uid: int
    persona_uid: int
    subject_key: str  # SHARED_SUBJECT, SHARED_ARCHIVE_SUBJECT or user_subject(uid)
    content: str
    version: int = 1
    source_msg_uids: list[int] = field(default_factory=list)
    created_at: str = field(default_factory=iso_timestamp)
    updated_at: str = field(default_factory=iso_timestamp)

    @property
    def user_uid(self) -> int | None:
        if self.subject_key.startswith("user:"):
            return int(self.subject_key.removeprefix("user:"))
        return None


NOTE_PENDING = "pending"
NOTE_INTEGRATED = "integrated"
NOTE_REJECTED = "rejected"


@dataclass
class MemoryNote:
    """A salient observation written in the moment (by the persona's `remember` tool, or migrated legacy memo)."""

    note_uid: int
    persona_uid: int
    user_uid: int | None
    content: str
    source_msg_uid: int | None = None
    status: str = NOTE_PENDING
    verdict_reason: str | None = None
    created_at: str = field(default_factory=iso_timestamp)
