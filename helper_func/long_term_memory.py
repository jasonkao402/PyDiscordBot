"""Long-term memory search: BM25 + grep hybrid retrieval fused with Reciprocal Rank Fusion.

Dreaming (offline consolidation prompts and parsers) lives in helper_func/dreaming.py.

Corpus = the lower layers of the memory hierarchy for one persona:
  * wiki pages, split into entries (one bullet / paragraph each)
  * memory notes that dreaming has not consolidated yet (pending)
  * transcripts (chat turns) outside the current session window
  * news items of the RSS feeds the persona may see (external data, labelled 新聞; helper_func/rss_feed.py)

Everything here is pure / DB-read-only so it can be unit tested without Discord or an LLM.
"""
from __future__ import annotations

import itertools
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

from helper_func.memory_page_format import page_label, strip_markers
from persona_db.DatabaseModels import NOTE_PENDING

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from persona_db.DatabaseModels import ChatInteraction, MemoryNote, MemoryPage
    from persona_db.FeedRepository import FeedItem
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
BULLET_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")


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
        if BULLET_RE.match(line):
            flush()
            current.append(BULLET_RE.sub("", line))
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
        for n, (heading, body) in enumerate(page_entries(strip_markers(page.content)))
    ]


def docs_from_note(note: MemoryNote, label: str) -> MemoryDoc:
    return MemoryDoc(f"note:{note.note_uid}", "note", note.content, _date_of(note.created_at), label)


def docs_from_feed_item(item: FeedItem) -> MemoryDoc:
    """A news item from a configured RSS feed: external data, labelled so it is never taken for a memory."""
    body = f"{item.title} — {item.summary}" if item.summary else item.title
    text = f"{body} ({item.link})" if item.link else body
    return MemoryDoc(f"news:{item.item_uid}", "news", text, item.date, f"新聞：{item.feed_name}", body=body)


def docs_from_transcript(ci: ChatInteraction, persona_name: str) -> MemoryDoc:
    who = ci.user_display_name or ci.user_internal_name or f"User{ci.user_uid % 10000}"
    said = ci.user_prompt or "" if ci.multi_speaker else f"{who}：{ci.user_prompt or ''}"  # a batch names everyone
    text = f"{said}\n{persona_name}：{ci.main_content or ''}"
    return MemoryDoc(f"msg:{ci.msg_uid}", "transcript", text, _date_of(ci.created_at), "對話紀錄", ci.jev_topic, who)


@dataclass
class SearchHit:
    doc: MemoryDoc
    score: float


class MemoryRetriever:
    """Builds the per-persona corpus from the DB and runs the hybrid search."""

    def __init__(self, db: PersonaDatabase, rrf_k: int = 60, transcript_limit: int = 400, news_limit: int = 500):
        self.db = db
        self.rrf_k = rrf_k
        self.transcript_limit = transcript_limit
        self.news_limit = news_limit

    def corpus(
        self,
        persona_uid: int,
        persona_name: str,
        exclude_msg_uids: Iterable[int] = (),
        user_names: dict[int, str] | None = None,
        news_feeds: Iterable[str] | None = None,
    ) -> list[MemoryDoc]:
        """Pages (incl. the shared archive), pending notes, transcripts outside the session window and, when
        `news_feeds` is given, the items of those RSS feeds (None = RSS off: no news at all)."""

        user_names = user_names or {}
        docs: list[MemoryDoc] = []
        for page in self.db.list_memory_pages(persona_uid):
            uid = page.user_uid
            owner = None if uid is None else user_names.get(uid, f"User{uid % 10000}")
            docs.extend(docs_from_page(page, page_label(page.subject_key, owner), who=owner))
        # only pending notes: integrated ones now live (curated, possibly updated) in the pages,
        # rejected ones contradicted the transcripts
        docs.extend(docs_from_note(note, "筆記（未整理）") for note in self.db.list_memory_notes(persona_uid, status=NOTE_PENDING))
        excluded = set(exclude_msg_uids)
        docs.extend(
            docs_from_transcript(ci, persona_name)
            for ci in self.db.list_chat_interactions_for_persona(persona_uid, limit=self.transcript_limit)
            if ci.msg_uid not in excluded
        )
        if news_feeds is not None:
            docs.extend(docs_from_feed_item(item) for item in self.db.list_feed_items(news_feeds, limit=self.news_limit))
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
- 問到最近發生的事或新聞，先用 search_memory 查；標著「新聞」的結果是外部資料，不是你的記憶，不要記成筆記。
記憶中標註「未確認」的內容，提起時用不確定的語氣。
</記憶使用規則>"""


def format_hits(hits: Sequence[SearchHit]) -> str:
    if not hits:
        return "（沒有找到相關記憶。可以換同義詞或更具體的名稱再查一次）"
    return "\n".join(f"- [{h.doc.date or '日期不明'} · {h.doc.label}] {h.doc.text}" for h in hits)
