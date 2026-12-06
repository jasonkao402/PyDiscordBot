"""Long-term memory search: BM25 + grep hybrid retrieval fused with Reciprocal Rank Fusion.

Corpus = the lower layers of the memory hierarchy for one persona:
  * wiki pages, split into entries (one bullet / paragraph each)
  * memory notes that dreaming has not consolidated yet (pending)
  * transcripts (chat turns) outside the current session window

Everything here is pure / DB-read-only so it can be unit tested without Discord or an LLM.
"""
from __future__ import annotations

import itertools
import json
import logging
import math
import re
import unicodedata
import warnings
from collections import Counter
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import TYPE_CHECKING

# jieba 0.42.1 uses non-raw regex strings (e.g. "\.") that emit compile-time SyntaxWarning on Python 3.12+.
# Scoped to importing jieba (and its lazy finalseg submodule) so warnings in our own code stay enabled.
with warnings.catch_warnings():
    warnings.filterwarnings("ignore", category=SyntaxWarning, message=r"invalid escape sequence")
    import jieba
    import jieba.finalseg  # ruff: ignore[unused-import]

from persona_db.DatabaseModels import NOTE_PENDING

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from persona_db.DatabaseModels import ChatInteraction, MemoryNote, MemoryPage
    from persona_db.PersonaDatabase import PersonaDatabase

logger = logging.getLogger(__name__)

STOPWORDS = frozenset(
    # zh (simplified, because tokens are normalized with OpenCC t2s)
    "的 了 是 我 你 他 她 它 们 在 和 与 及 也 都 就 又 还 很"  # ruff: ignore[split-static-string]
    "吗 呢 啊 吧 喔 哦 呀 啦 嘛 么 这 那 个 有 没 不 要 会 说 着 过 "
    "一 上 下 吗 被 把 让 给 对 从 到 而 但 或 如果 因为 所以 什么 怎么 这个 那个 我们 你们 他们 自己 一下 一个 "
    # en
    "a an the and or but if of to in on at for with is are was were be been it this that i you he she we they "
    "me my your his her our their do does did not no yes so as by from".split()
)

_PUNCT_RE = re.compile(r"^[\W_]+$", re.UNICODE)
_BULLET_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")


@lru_cache(maxsize=1)
def _opencc():  # -> opencc.OpenCC | None  # ruff: ignore[missing-return-type-private-function]
    try:
        import opencc  # ruff: ignore[import-outside-top-level]

        return opencc.OpenCC("t2s")
    except Exception as e:
        logger.warning("OpenCC unavailable (%s); tokenizing without t2s normalization", e)
        return None


def normalize(text: str) -> str:
    """Lowercase + NFKC + Traditional->Simplified (only for matching; stored text is unchanged)."""
    text = unicodedata.normalize("NFKC", text).lower()
    converter = _opencc()
    return converter.convert(text) if converter else text


@lru_cache(maxsize=4096)
def _tokenize_normalized(normalized: str) -> tuple[str, ...]:
    tokens = []
    for raw in jieba.lcut_for_search(normalized):
        tok = raw.strip()
        if not tok or tok in STOPWORDS or _PUNCT_RE.match(tok):
            continue
        if len(tok) == 1 and tok.isascii():
            continue
        tokens.append(tok)
    return tuple(tokens)


def tokenize(text: str) -> list[str]:
    return list(_tokenize_normalized(normalize(text)))


# Minimal offline fallback when local Jev is unavailable (simplified: matched after normalize()). 不 and 没 are
# stopwords, so without this "不喜歡漢堡了" would look identical to "喜歡吃漢堡". Do not keep growing this list:
# live semantic duplicate-vs-update checks are handled by JevAPI.check_note_duplicate().
CHANGE_MARKERS = ("不", "没", "别", "无", "未", "非", "再", "已经", "改", "换", "戒", "停")


def note_coverage(note: str, reference: str, names: Iterable[str] = (), *, check_change_markers: bool = True) -> float:
    """How much of a new note `reference` already says: the share of the note's content words found in it (0–1).

    Names don't count as content ("石蓮喜歡漢堡" vs "喜歡吃漢堡" is 1.0). When `check_change_markers` is True
    (offline fallback without Jev), a change/negation word the reference lacks makes it 0.
    """
    note_n, ref_n = normalize(note), normalize(reference)
    if check_change_markers:
        for marker in CHANGE_MARKERS:
            start = 0
            while (i := note_n.find(marker, start)) != -1:
                if note_n[i : i + len(marker) + 1] not in ref_n:
                    return 0.0
                start = i + 1
    name_set = {normalize(n).strip() for n in names if n} - {""}
    words = {t for t in _tokenize_normalized(note_n) if not any(t in n or n in t for n in name_set)}
    if not words:
        return 0.0
    return len(words & set(_tokenize_normalized(ref_n))) / len(words)


def jev_says_duplicate(scores: Mapping[str, float] | None, max_new: float, max_change: float) -> bool:
    """Jev's verdict on one high-overlap pair: a duplicate only if it adds nothing AND changes no status.

    None (Jev failed or timed out) is never a duplicate, so dedupe fails open. Shared by live dedupe
    (ChatContextManager.already_known) and the threshold evaluation (scripts/eval_dedupe.py).
    """
    return scores is not None and scores["has_new_info"] < max_new and scores["status_change"] < max_change


@dataclass(frozen=True)
class MemoryDoc:
    doc_id: str  # "page:<page_uid>:<n>" | "note:<note_uid>" | "msg:<msg_uid>"
    kind: str  # "page" | "note" | "transcript"
    text: str
    date: str  # YYYY-MM-DD
    label: str  # human readable source, e.g. "石蓮的記憶頁"
    topic: str | None = None
    who: str | None = None  # person the doc is about/by (page owner, transcript speaker); a name, not content
    # the doc's own content when `text` also carries context (a page entry's heading); None = same as text
    body: str | None = None


class BM25Index:
    """Plain Okapi BM25 over pre-tokenized documents."""

    def __init__(self, docs_tokens: Sequence[Sequence[str]], k1: float = 1.2, b: float = 0.75):
        self.k1, self.b = k1, b
        self.tfs = [Counter(tokens) for tokens in docs_tokens]
        self.lengths = [len(tokens) for tokens in docs_tokens]
        self.avgdl = (sum(self.lengths) / len(self.lengths)) if self.lengths else 0.0
        df: Counter[str] = Counter()
        for tf in self.tfs:
            df.update(tf.keys())
        n = len(self.tfs)
        self.idf = {term: math.log(1 + (n - freq + 0.5) / (freq + 0.5)) for term, freq in df.items()}

    def scores(self, query_tokens: Iterable[str]) -> list[float]:
        terms = [t for t in set(query_tokens) if t in self.idf]
        result = []
        for tf, length in zip(self.tfs, self.lengths, strict=True):
            score = 0.0
            norm = self.k1 * (1 - self.b + self.b * length / self.avgdl) if self.avgdl else self.k1
            for term in terms:
                freq = tf.get(term, 0)
                if freq:
                    score += self.idf[term] * freq * (self.k1 + 1) / (freq + norm)
            result.append(score)
        return result


def bm25_rank(docs: Sequence[MemoryDoc], query: str) -> list[str]:
    """doc_ids with a positive BM25 score, best first."""
    if not docs:
        return []
    index = BM25Index([tokenize(d.text) for d in docs])
    scored = [(s, i) for i, s in enumerate(index.scores(tokenize(query))) if s > 0]
    scored.sort(key=lambda x: (-x[0], -date_key(docs[x[1]])))
    return [docs[i].doc_id for _, i in scored]


def date_key(doc: MemoryDoc) -> int:
    """Sortable integer for a YYYY-MM-DD date (0 when unknown)."""
    digits = doc.date.replace("-", "")
    return int(digits) if digits.isdigit() else 0


def _is_cjk(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf"


def grep_keywords(query: str, extra: Iterable[str] = ()) -> list[str]:
    """Literal keywords for grep: query tokens of length >= 2 or single CJK characters (e.g. 狗 matches 狗狗),
    plus extra terms (e.g. the speaker's name)."""
    words = [t for t in tokenize(query) if len(t) >= 2 or _is_cjk(t)]
    words.extend(normalize(e).strip() for e in extra if e and e.strip())
    return list(dict.fromkeys(words))


def grep_rank(docs: Sequence[MemoryDoc], keywords: Sequence[str]) -> list[str]:
    """Rank by number of distinct keywords appearing as substrings; ties broken by recency.

    Catches names, English words and numbers that jieba tends to split (e.g. "Pokémon" -> "Pok","é","mon").
    """
    if not keywords:
        return []
    scored = []
    for doc in docs:
        haystack = normalize(doc.text)
        hits = sum(1 for kw in keywords if kw and kw in haystack)
        if hits:
            scored.append((hits, date_key(doc), doc.doc_id))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    return [doc_id for _, _, doc_id in scored]


def topic_rank(docs: Sequence[MemoryDoc], topic: str | None) -> list[str]:
    """Experimental: documents tagged with the same Jev topic, newest first."""
    if not topic:
        return []
    same = [d for d in docs if d.topic == topic]
    same.sort(key=date_key, reverse=True)
    return [d.doc_id for d in same]


def rrf_fuse(rankings: Sequence[Sequence[str]], k: int = 60) -> list[tuple[str, float]]:
    """Reciprocal Rank Fusion: score(d) = sum over rankings of 1 / (k + rank), rank starting at 1.

    Empty rankings contribute nothing; if every ranking is empty the result is empty.
    """
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, doc_id in enumerate(ranking, start=1):
            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda kv: -kv[1])


# ---------------------------------------------------------------------- corpus building

def page_entries(content: str) -> list[tuple[str, str]]:
    """Split a markdown page into (nearest heading, entry) pairs.

    Each bullet (with its continuation lines) is one entry; plain paragraphs are entries too.
    """
    entries: list[tuple[str, str]] = []
    heading = ""
    current: list[str] = []

    def flush() -> None:
        if current:
            body = " ".join(line.strip() for line in current).strip()
            if body:
                entries.append((heading, body))
            current.clear()

    for line in content.splitlines():
        stripped = line.strip()
        if not stripped:
            flush()
            continue
        if stripped.startswith("#"):
            flush()
            heading = stripped.lstrip("#").strip()
            continue
        if _BULLET_RE.match(line):
            flush()
            current.append(_BULLET_RE.sub("", line))
        else:
            current.append(stripped)
    flush()
    return entries


def _with_heading(heading: str, body: str) -> str:
    return f"{heading} / {body}" if heading else body


def split_page_entries(content: str) -> list[str]:
    """Searchable entries of a page, each prefixed with its nearest heading so it keeps its context
    ("## 喜好 / 喜歡拉麵")."""
    return list(itertools.starmap(_with_heading, page_entries(content)))


def _date_of(iso: str | None) -> str:
    return (iso or "")[:10]


def docs_from_page(page: MemoryPage, label: str, who: str | None = None) -> list[MemoryDoc]:
    return [
        MemoryDoc(f"page:{page.page_uid}:{n}", "page", _with_heading(heading, body), _date_of(page.updated_at), label,
                  who=who, body=body)
        for n, (heading, body) in enumerate(page_entries(page.content))
    ]


def docs_from_note(note: MemoryNote, label: str) -> MemoryDoc:
    return MemoryDoc(f"note:{note.note_uid}", "note", note.content, _date_of(note.created_at), label)


def docs_from_transcript(ci: ChatInteraction, persona_name: str) -> MemoryDoc:
    who = ci.user_display_name or ci.user_internal_name or f"User{ci.user_uid % 10000}"
    text = f"{who}：{ci.user_prompt or ''}\n{persona_name}：{ci.main_content or ''}"
    return MemoryDoc(f"msg:{ci.msg_uid}", "transcript", text, _date_of(ci.created_at), "對話紀錄", ci.jev_topic, who)


@dataclass
class SearchHit:
    doc: MemoryDoc
    score: float


class MemoryRetriever:
    """Builds the per-persona corpus from the DB and runs the hybrid search."""

    def __init__(self, db: PersonaDatabase, rrf_k: int = 60, transcript_limit: int = 400):
        self.db = db
        self.rrf_k = rrf_k
        self.transcript_limit = transcript_limit

    def corpus(
        self,
        persona_uid: int,
        persona_name: str,
        exclude_msg_uids: Iterable[int] = (),
        user_names: dict[int, str] | None = None,
    ) -> list[MemoryDoc]:

        user_names = user_names or {}
        docs: list[MemoryDoc] = []
        for page in self.db.list_memory_pages(persona_uid):
            uid = page.user_uid
            owner = None if uid is None else user_names.get(uid, f"User{uid % 10000}")
            label = "共用記憶頁" if owner is None else f"{owner}的記憶頁"
            docs.extend(docs_from_page(page, label, who=owner))
        # only pending notes: integrated ones now live (curated, possibly updated) in the pages,
        # rejected ones contradicted the transcripts
        docs.extend(docs_from_note(note, "筆記（未整理）") for note in self.db.list_memory_notes(persona_uid, status=NOTE_PENDING))
        excluded = set(exclude_msg_uids)
        docs.extend(
            docs_from_transcript(ci, persona_name)
            for ci in self.db.list_chat_interactions_for_persona(persona_uid, limit=self.transcript_limit)
            if ci.msg_uid not in excluded
        )
        return docs

    def search(
        self,
        docs: Sequence[MemoryDoc],
        query: str,
        speaker_name: str | None = None,
        topic: str | None = None,
        top_k: int = 3,
        extra_names: Iterable[str] = (),
    ) -> list[SearchHit]:
        """Hybrid search. Names (people, the persona) only *boost* ranking: a document must also match a
        content word, otherwise every turn a person ever said would match their name and drown real hits."""
        by_id = {d.doc_id: d for d in docs}
        rankings = [
            bm25_rank(docs, query),
            grep_rank(docs, grep_keywords(query, [speaker_name] if speaker_name else [])),
            # Content-only ranking: a page's heading is prefixed to every entry, so a query word in the heading
            # ("石蓮：連接 Discord 的作者") matches all of them equally. Entries whose own text matches rank higher;
            # heading-only matches still qualify ("## 飲食禁忌" keeps working), just below.
            bm25_rank([replace(d, text=d.body) if d.body is not None else d for d in docs], query),
        ]
        if topic:
            rankings.append(topic_rank(docs, topic))

        names = {normalize(n).strip() for n in (*(d.who for d in docs), speaker_name, *extra_names) if n}
        names.discard("")
        content_query = " ".join(t for t in tokenize(query) if not any(t in n or n in t for n in names))
        qualifying_query = content_query or query  # a query made only of names may match by name
        qualifying = set(bm25_rank(docs, qualifying_query)) | set(grep_rank(docs, grep_keywords(qualifying_query)))
        fused = [(doc_id, s) for doc_id, s in rrf_fuse(rankings, k=self.rrf_k) if doc_id in qualifying]
        return [SearchHit(by_id[doc_id], score) for doc_id, score in fused[:top_k]]


# "Search before saying you don't remember" matters most with reasoning disabled: in an A/B run on
# deepseek-v4.1-flash (reasoning off) the softer wording skipped search_memory and missed 1 of 4 memory questions.
DEFAULT_MEMORY_RULES = """<記憶使用規則>
你有長期記憶工具：
- search_memory：問題涉及過去的事、別人的事，或你在上面的記憶裡找不到答案時，一定要先呼叫 search_memory 再回答；查不到就換同義詞或具體名稱再查一次。
- 說「不記得」之前，一定要先查過。
- remember：使用者要你記住某件事，或某件事明顯值得記住時，寫一則筆記。
- 需要用到多個工具時（例如查記憶，同時又要記筆記），在同一次回覆裡一起呼叫，不要分成好幾次。
- remember 不需要等結果：如果這次只是記筆記、不用查記憶，就在同一則回覆裡直接把話說完。
- <當下> 裡的時間、說話的人和自我介紹每輪都會附上，不要記成筆記；已經在記憶裡、也沒有變化的事，不用再記。
- 記憶頁與較早的對話紀錄衝突時，以較新日期和記憶頁為準。
記憶中標註「未確認」的內容，提起時用不確定的語氣。
</記憶使用規則>"""


def format_hits(hits: Sequence[SearchHit]) -> str:
    if not hits:
        return "（沒有找到相關記憶。可以換同義詞或更具體的名稱再查一次）"
    return "\n".join(f"- [{h.doc.date or '日期不明'} · {h.doc.label}] {h.doc.text}" for h in hits)


# ---------------------------------------------------------------------- dreaming (offline consolidation)

# Fixed coarse sections aligned with Jev's topic taxonomy (prevents section proliferation in incremental ops mode).
# Ordered by injection priority: if a page temporarily exceeds `inject_user_chars` before compaction, bio/status
# and agreements/rules stay at the top instead of getting truncated out of depth 0.
FIXED_DREAM_SECTIONS: tuple[str, ...] = (
    "基本與近況",  # life_routine + bio
    "互動與約定",  # intimacy + agreements / rules / memes (high priority: never truncated)
    "工作與技術",  # tech_work
    "興趣與娛樂",  # entertainment
    "情緒與關懷",  # venting_care
)

DEFAULT_DREAM_SYSTEM = """你是「{persona}」的記憶整理者。
目的：讓 {persona} 下次和每個人聊天時，記得對他們重要、而且對話當下看不到的事——近況、計畫、喜好、你們之間的約定與梗、被糾正過的事。
你會拿到現有的記憶頁、待整理的筆記、以及新的對話紀錄，請改寫需要更新的記憶頁。

原則：
- 以對話紀錄為準。筆記和對話紀錄矛盾，判定 rejected 並說明原因。
- 來源在本批對話中的筆記，若本批紀錄找不到根據也判定 rejected；來源是較早對話或舊版摘要的筆記，原始對話不在本批，只要不矛盾就納入（標為「舊摘要，未確認」）。
- 關於使用者的事實，只採信使用者親口說過或明確肯定的內容；{persona} 為了接話、玩笑或角色扮演而猜測、附和、腦補的內容，不可當成使用者的事實記下來。
- 保留原詞：專有名詞、作品名、技術術語、人名、地名與特定梗必須原字保留，不要泛化成籠統詞彙；未變動的舊條目盡量原字保留。
- 抽象整理，不要逐句抄寫；合併重複，刪掉過時或已不重要的內容。
- 居住地、工作、計畫進度等會隨時間改變的狀態，當較新的對話明確取代舊狀態時，直接以最新現況覆寫，不要讓新舊狀態並存造成矛盾；若前史有脈絡價值，簡短附註即可（例如「現居美國（2026-07 已定居，原住台灣）」）。
- 每條事實後面標註（日期，來源，已確認/未確認）：使用者親口說的是「已確認」，推測的是「未確認」。
- 有時效的事（考試、約會、出差……）要寫出日期；已經過去的改成過去式或刪除。今天是 {today}。
- 使用者頁的第一行寫「# 名字：一句話摘要」。每頁不超過 {page_chars} 字。
- shared 頁記錄群組共同的事件和梗，以及 {persona} 被要求遵守的規則。
- 只輸出 JSON，不要任何其他文字。"""

DREAM_OUTPUT_SPEC = """## 輸出格式（只輸出這個 JSON）
{"pages": [{"subject": "shared 或 user:<id>", "content": "整頁新的 markdown"}],
 "notes": [{"note_id": 12, "verdict": "integrated 或 rejected", "reason": "簡短原因"}]}
- pages 只列出有變動的頁；content 給空字串代表刪除該頁。
- 每一條待整理筆記都要給出 verdict。"""

DEFAULT_DREAM_OPS_SYSTEM = """你是「{persona}」的記憶整理者。
目的：讓 {persona} 下次和每個人聊天時，記得對他們重要、而且對話當下看不到的事。
你會拿到「已編號的現有記憶頁」、待整理的筆記、以及新的對話紀錄。請只輸出需要「新增、修改或刪除」的增量操作，不要重寫未變動的條目。

原則：
- 以對話紀錄為準。筆記和對話紀錄矛盾，或本批對話找不到根據，判定 rejected 並說明原因；來源是較早對話或舊版摘要的筆記，只要不矛盾就納入（標為「舊摘要，未確認」）。若該輪對話裡有新的正確事實，記得用 add/replace 補進記憶頁。
- 關於使用者的事實，只採信使用者親口說過或明確肯定的內容；{persona} 為了接話、玩笑或角色扮演而猜測、附和、腦補的內容，不可當成使用者的事實記下來。
- 保留原詞：專有名詞、作品名、航班代號、飯店名、技術術語、人名、地名與特定梗必須原字保留，不要泛化成籠統詞彙。
- 持續狀態（居住地、行程、日期、飯店、同行者、預算、喜好反轉等）被較新對話取代時，用 replace 覆寫舊條目（不要留著衝突的舊條目）；已經結束或過時的短期計畫用 delete 刪除或改為簡短過去式。
- 每條事實後面標註（日期，來源，已確認/未確認）；今天是 {today}。
- 新增條目（add）的 section 必須從以下固定分類擇一：{sections}。
- 使用者頁第一行標題格式為「# 名字：一句話摘要」；只有標題過時或新建頁面時才用 set_title。
- shared 頁記錄群組共同的事件、梗，以及 {persona} 被要求遵守的規則。
- 只輸出 JSON，不要任何其他文字。"""

DREAM_OPS_OUTPUT_SPEC = """## 輸出格式（只輸出這個 JSON）
{"ops": [
  {"subject": "user:1001", "op": "set_title", "text": "# 名字：一句話摘要"},
  {"subject": "user:1001", "op": "replace", "id": 1, "text": "更新後的單條內容（不加前綴 -）"},
  {"subject": "user:1001", "op": "delete", "id": 3},
  {"subject": "user:1001", "op": "add", "section": "興趣與娛樂", "text": "新增的單條內容（不加前綴 -）"}
],
 "notes": [{"note_id": 12, "verdict": "integrated 或 rejected", "reason": "簡短原因"}]}
- 沒變動的條目完全不要列在 ops 裡（系統會原字保留）。
- 每一條待整理筆記都要給出 verdict。"""


def render_template(template: str, **values: object) -> str:
    """`{name}` substitution that leaves other braces (e.g. JSON examples) alone."""
    for key, value in values.items():
        template = template.replace("{" + key + "}", str(value))
    return template


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def build_dream_prompt(
    *,
    persona_name: str,
    pages: dict[str, tuple[str, str | None]],
    notes: Sequence[MemoryNote],
    turns: Sequence[ChatInteraction],
    user_names: dict[int, str],
    jev_hint_memorable: float | None = 0.55,
    jev_hint_impact: float | None = 1.70,
    turn_chars: int = 600,
) -> str:
    """User message for one dreaming pass.

    pages: subject_key -> (label, current content or None when the page does not exist yet).
    Jev scores are passed as *hints* only; the model decides what is worth keeping.
    """
    out = ["## 現有記憶頁（可以改寫的頁面）"]
    for subject, (label, content) in pages.items():
        out.append(f"### {subject}（{label}）\n{content.strip() if content else '（尚未建立）'}")

    out.append("\n## 待整理的筆記")
    batch_uids = {ci.msg_uid for ci in turns}
    if notes:
        for note in notes:
            who = user_names.get(note.user_uid, "未指定") if note.user_uid is not None else "未指定"
            if note.source_msg_uid is None:
                source = "舊版摘要，原始對話不在本批"
            elif note.source_msg_uid in batch_uids:
                source = "本批對話"
            else:
                source = "較早的對話，不在本批"
            out.append(f"- note_id={note.note_uid}（{(note.created_at or '')[:10]}，關於：{who}，來源：{source}）\n"
                       f"  {_clip(note.content, 1500)}")
    else:
        out.append("（無）")

    out.append("\n## 新的對話紀錄（尚未整理，依時間排序）")
    if turns:
        for ci in turns:
            who = ci.user_display_name or user_names.get(ci.user_uid) or f"User{ci.user_uid % 10000}"
            line = (
                f"[{(ci.created_at or '')[:16].replace('T', ' ')}] {who}（user:{ci.user_uid}）：{_clip(ci.user_prompt, turn_chars)}\n"
                f"  {persona_name}：{_clip(ci.main_content, turn_chars)}"
            )
            hints = []
            if jev_hint_memorable is not None and (ci.jev_memorable or 0) >= jev_hint_memorable:
                hints.append("可能值得記住")
            if jev_hint_impact is not None and (ci.jev_impact or 0) >= jev_hint_impact:
                hints.append("缺了這件事可能會答錯")
            if ci.jev_intent == "directive":
                hints.append("使用者在糾正或定規則")
            if hints:
                line += f"\n  （Jev 提示，僅供參考：{'、'.join(hints)}）"
            out.append(line)
    else:
        out.append("（無）")

    out.append("\n" + DREAM_OUTPUT_SPEC)
    return "\n".join(out)


@dataclass
class DreamPlan:
    pages: list[tuple[str, str]]  # (subject_key, new content); "" deletes the page
    verdicts: list[tuple[int, bool, str]]  # (note_uid, integrated?, reason)


def _extract_json_object(text: str) -> dict | None:
    text = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _clip_lines(text: str, limit: int) -> str:
    """Cap markdown at `limit` chars without chopping a bullet mid-line (unless a single line exceeds `limit`)."""
    if len(text) <= limit:
        return text
    cut = text.rfind("\n", 0, limit)
    if cut > 0:
        return text[:cut].rstrip()
    return text[:limit]


def _parse_note_verdicts(raw_notes: list, note_uids: set[int]) -> list[tuple[int, bool, str]]:
    verdicts: dict[int, tuple[bool, str]] = {}
    for item in raw_notes:
        if not isinstance(item, dict):
            continue
        try:
            note_uid = int(item.get("note_id"))  # pyright: ignore[reportArgumentType]
        except (TypeError, ValueError):
            continue
        verdict = str(item.get("verdict", "")).strip().lower()
        if note_uid in note_uids and verdict in {"integrated", "rejected"}:
            verdicts[note_uid] = (verdict == "integrated", str(item.get("reason", ""))[:300])
    for note_uid in note_uids - verdicts.keys():
        verdicts[note_uid] = (True, "（模型未回報，視為已讀）")
    return [(uid, integrated, reason) for uid, (integrated, reason) in sorted(verdicts.items())]


def parse_dream_output(
    text: str,
    allowed_subjects: set[str],
    note_uids: set[int],
    max_page_chars: int = 3000,
) -> DreamPlan | None:
    """Validate the dreaming model's JSON. Returns None (write nothing) when it is not usable.

    - pages for subjects that were not shown to the model are dropped (it never saw their content);
    - notes the model did not rule on are treated as integrated, so they cannot starve the queue.
    """
    data = _extract_json_object(text)
    if data is None:
        return None
    raw_pages = data.get("pages", [])
    raw_notes = data.get("notes", [])
    if not isinstance(raw_pages, list) or not isinstance(raw_notes, list):
        return None

    pages: dict[str, str] = {}
    for item in raw_pages:
        if not isinstance(item, dict):
            continue
        subject, content = item.get("subject"), item.get("content")
        if isinstance(subject, str) and subject in allowed_subjects and isinstance(content, str):
            pages[subject] = _clip_lines(content, max_page_chars) if content.strip() else ""

    return DreamPlan(pages=list(pages.items()), verdicts=_parse_note_verdicts(raw_notes, note_uids))


# ---------------------------------------------------------------------- incremental ops dreaming

@dataclass(frozen=True)
class NumberedEntry:
    entry_id: int
    section: str
    start_line: int
    end_line: int
    text: str


def parse_numbered_page(content: str | None) -> tuple[list[str], int | None, list[NumberedEntry]]:
    """Parse a markdown page into (raw lines, title line index, numbered bullet entries with exact line spans)."""
    if not content or not content.strip():
        return [], None, []
    lines = content.splitlines()
    title_idx: int | None = None
    section = ""
    entries: list[NumberedEntry] = []
    eid = 0
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("# ") and title_idx is None:
            title_idx = idx
            continue
        if stripped.startswith("## "):
            section = stripped[3:].strip()
            continue
        if _BULLET_RE.match(line):
            eid += 1
            entries.append(NumberedEntry(eid, section, idx, idx, _BULLET_RE.sub("", line).strip()))
    return lines, title_idx, entries


def render_numbered_page(content: str | None) -> str:
    """Render a memory page with [title] and [1]..[N] entry IDs for incremental ops dreaming."""
    if not content or not content.strip():
        return "（尚未建立）"
    lines, title_idx, entries = parse_numbered_page(content)
    by_line = {e.start_line: e for e in entries}
    out = []
    for idx, line in enumerate(lines):
        if idx == title_idx:
            out.append(f"[title] {line}")
        elif idx in by_line:
            entry = by_line[idx]
            out.append(f"[{entry.entry_id}] {entry.text}")
        else:
            out.append(line)
    return "\n".join(out)


def build_dream_ops_prompt(
    *,
    persona_name: str,
    pages: dict[str, tuple[str, str | None]],
    notes: Sequence[MemoryNote],
    turns: Sequence[ChatInteraction],
    user_names: dict[int, str],
    jev_hint_memorable: float | None = 0.55,
    jev_hint_impact: float | None = 1.70,
    turn_chars: int = 600,
) -> str:
    """User message for incremental ops dreaming: existing pages are shown with [1]..[N] IDs."""
    out = ["## 現有記憶頁（已編號，未變動條目不需重寫）"]
    for subject, (label, content) in pages.items():
        out.append(f"### {subject}（{label}）\n{render_numbered_page(content)}")

    out.append("\n## 待整理的筆記")
    batch_uids = {ci.msg_uid for ci in turns}
    if notes:
        for note in notes:
            who = user_names.get(note.user_uid, "未指定") if note.user_uid is not None else "未指定"
            if note.source_msg_uid is None:
                source = "舊版摘要，原始對話不在本批"
            elif note.source_msg_uid in batch_uids:
                source = "本批對話"
            else:
                source = "較早的對話，不在本批"
            out.append(f"- note_id={note.note_uid}（{(note.created_at or '')[:10]}，關於：{who}，來源：{source}）\n"
                       f"  {_clip(note.content, 1500)}")
    else:
        out.append("（無）")

    out.append("\n## 新的對話紀錄（尚未整理，依時間排序）")
    if turns:
        for ci in turns:
            who = ci.user_display_name or user_names.get(ci.user_uid) or f"User{ci.user_uid % 10000}"
            line = (
                f"[{(ci.created_at or '')[:16].replace('T', ' ')}] {who}（user:{ci.user_uid}）：{_clip(ci.user_prompt, turn_chars)}\n"
                f"  {persona_name}：{_clip(ci.main_content, turn_chars)}"
            )
            hints = []
            if jev_hint_memorable is not None and (ci.jev_memorable or 0) >= jev_hint_memorable:
                hints.append("可能值得記住")
            if jev_hint_impact is not None and (ci.jev_impact or 0) >= jev_hint_impact:
                hints.append("缺了這件事可能會答錯")
            if ci.jev_intent == "directive":
                hints.append("使用者在糾正或定規則")
            if hints:
                line += f"\n  （Jev 提示，僅供參考：{'、'.join(hints)}）"
            out.append(line)
    else:
        out.append("（無）")

    out.append("\n" + DREAM_OPS_OUTPUT_SPEC)
    return "\n".join(out)


def parse_dream_ops_output(
    text: str,
    *,
    pages: dict[str, str | None],
    allowed_subjects: set[str],
    note_uids: set[int],
) -> DreamPlan | None:
    """Validate and apply incremental ops using line-span patching.

    Fail-closed: if the JSON is unusable or ANY op references an unknown/duplicate ID or invalid op kind,
    returns None so nothing is written (prevents partial merges from dropping facts).
    Untouched lines are preserved byte-for-byte.
    """
    data = _extract_json_object(text)
    if data is None:
        return None
    raw_ops = data.get("ops", [])
    raw_notes = data.get("notes", [])
    if not isinstance(raw_ops, list) or not isinstance(raw_notes, list):
        return None

    by_subject: dict[str, list[dict]] = {}
    for op in raw_ops:
        if not isinstance(op, dict):
            return None
        subject = op.get("subject")
        if not isinstance(subject, str) or subject not in allowed_subjects:
            continue  # unseen subject dropped, matching parse_dream_output
        by_subject.setdefault(subject, []).append(op)

    updated_pages: list[tuple[str, str]] = []
    for subject, subj_ops in by_subject.items():
        lines, title_idx, entries = parse_numbered_page(pages.get(subject))
        entry_by_id = {e.entry_id: e for e in entries}
        line_map: dict[int, str | None] = dict(enumerate(lines))
        new_title: str | None = None
        additions: dict[str, list[str]] = {}
        seen_ids: set[int] = set()

        for op in subj_ops:
            kind = str(op.get("op", "")).strip().lower()
            if kind == "set_title":
                title = str(op.get("text", "")).strip()
                if not title:
                    return None
                if not title.startswith("# "):
                    title = f"# {title.lstrip('#').strip()}"
                new_title = title
            elif kind in {"replace", "delete"}:
                try:
                    eid = int(op.get("id"))  # pyright: ignore[reportArgumentType]
                except (TypeError, ValueError):
                    return None
                if eid not in entry_by_id or eid in seen_ids:
                    return None
                seen_ids.add(eid)
                entry = entry_by_id[eid]
                if kind == "delete":
                    line_map[entry.start_line] = None
                else:
                    body = str(op.get("text", "")).strip().lstrip("-*•").strip()
                    if not body:
                        return None
                    line_map[entry.start_line] = f"- {body}"
            elif kind == "add":
                section = str(op.get("section", "")).strip() or FIXED_DREAM_SECTIONS[0]
                body = str(op.get("text", "")).strip().lstrip("-*•").strip()
                if not body:
                    return None
                additions.setdefault(section, []).append(f"- {body}")
            else:
                return None

        if new_title is not None:
            if title_idx is not None:
                line_map[title_idx] = new_title
            else:
                line_map[-1] = new_title

        out_lines = [line for _, line in sorted(line_map.items()) if line is not None]
        for section, bullets in additions.items():
            header = f"## {section}"
            if header in out_lines:
                pos = out_lines.index(header) + 1
                while pos < len(out_lines) and not out_lines[pos].startswith("## "):
                    pos += 1
                if pos > 0 and not out_lines[pos - 1].strip():
                    pos -= 1
                out_lines[pos:pos] = bullets
            else:
                if out_lines and out_lines[-1].strip():
                    out_lines.append("")
                out_lines.extend([header, *bullets])
        updated_pages.append((subject, "\n".join(out_lines).strip()))

    return DreamPlan(pages=updated_pages, verdicts=_parse_note_verdicts(raw_notes, note_uids))
