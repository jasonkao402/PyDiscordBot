"""The model behind the persona: a scripted fake, or Claude Haiku through the `claude` CLI.

Both stand in for the OpenAI client: the bot only calls `client.chat.completions.create(**kwargs)`. `claude` runs
without any tool, setting, MCP server or project file, in an empty folder; it can only answer with JSON that names a
reply or a memory tool, and the bot's own code runs that tool. It uses the owner's Claude subscription, so it has to be
confirmed in the page and stops after `limit` calls. API keys are removed from its environment: no paid API.

Dreaming (`dream` / `backfill`) always routes to `FakeModel`, even when chat mode is switched to `claude`, so
fast-forwarding never spends Claude quota.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import os
import re
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import openai

from tests.fake_llm import resp, tool_call

if TYPE_CHECKING:
    from collections.abc import Callable

FAKE, CLAUDE = "fake", "claude"
CLAUDE_MODEL = "haiku"
CLAUDE_TIMEOUT_S = 90
CLAUDE_CALLS = 40
PAID_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
ANSWER_TOOL = "StructuredOutput"  # how the CLI returns --json-schema output; the only tool it may have
DREAM_KINDS = frozenset({"dream", "backfill"})

# Set around `llm_api.complete()` so ModelSwitch knows whether a call is dreaming vs chat.
REQUEST_KIND: contextvars.ContextVar[str] = contextvars.ContextVar("qa_request_kind", default="chat")

QUESTION = re.compile(r"[?？]|什麼|誰|哪|幾|嗎|記得|最近|怎麼")
PROACTIVE_MARK = "（系統提示，不是"

_PAGE_HEAD_RE = re.compile(r"^###\s+(shared|user:P\d+)（([^）]+)）\s*$")
_NOTE_HEAD_RE = re.compile(r"^- note_id=(\d+)（([^，]+)，關於：([^，]+)，來源：([^）]+)）\s*$")
_ALIAS_IN_WHO_RE = re.compile(r"（(P\d+)）")
_LEGEND_RE = re.compile(r"^- (P\d+)：(.+)$")
_TOP_SECTIONS = (
    "## 人物代號",
    "## 現有記憶頁",
    "## 待整理的筆記",
    "## 新的對話紀錄",
    "## 輸出格式",
)

PROTOCOL = """

---
（以下是輸出格式，不是角色設定）
你只能輸出一個 JSON，不能執行任何指令，也沒有檔案或網路。action 的意思：
- reply：直接回答，把角色說的話放在 text。
{tools}
需要的資料不在對話裡就先呼叫工具；已經有工具結果時就用它回答。text 只放角色說的話。"""


def api_error(message: str) -> openai.APIError:
    """LLMAPI turns this into a failed turn with the message shown; anything else would be a crash."""
    return openai.APIError(message, httpx.Request("POST", "http://qa.invalid/"), body=None)


def text_of(content: Any) -> str:
    if isinstance(content, list):  # text + image parts
        return "\n".join(part.get("text", "（圖片）") for part in content)
    return str(content or "")


def _parse_note_entry(lines: list[str], start: int) -> tuple[dict[str, Any], int]:
    stripped = lines[start].strip()
    m = _NOTE_HEAD_RE.match(stripped)
    if m is None:
        msg = f"假做夢無法解析筆記列：{stripped[:120]}"
        raise api_error(msg)
    note_id, date_str, who = int(m.group(1)), m.group(2).strip(), m.group(3).strip()
    content_lines: list[str] = []
    idx = start + 1
    while idx < len(lines) and not lines[idx].startswith(("- note_id=", "## ")):
        if lines[idx].strip():
            content_lines.append(lines[idx].strip())
        idx += 1
    body = " ".join(content_lines).strip()
    if not body:
        msg = f"假做夢無法解析筆記 note_id={note_id} 的內容。"
        raise api_error(msg)
    return {"note_id": note_id, "date": date_str, "who": who, "body": body}, idx


def _parse_dream_prompt(prompt: str) -> tuple[str, dict[str, tuple[str, str]], list[str], list[dict[str, Any]]]:
    """Extract (mode, pages, aliases, notes) from a dream prompt; raises api_error if unparseable."""
    if '"ops": [' in prompt:
        mode = "ops"
    elif '"pages": [' in prompt:
        mode = "rewrite"
    else:
        msg = "假做夢無法辨識輸出格式（既非 ops 也非 rewrite）。"
        raise api_error(msg)

    if "## 待整理的筆記" not in prompt:
        msg = "假做夢找不到「## 待整理的筆記」區段。"
        raise api_error(msg)

    lines = prompt.splitlines()
    aliases: list[str] = []
    pages: dict[str, tuple[str, str]] = {}
    notes: list[dict[str, Any]] = []

    section = ""
    current_page: str | None = None
    page_buf: list[str] = []

    def _flush_page() -> None:
        nonlocal current_page
        if current_page is not None:
            label, _ = pages[current_page]
            pages[current_page] = (label, "\n".join(page_buf).strip())
            current_page = None
            page_buf.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        if any(line.startswith(prefix) for prefix in _TOP_SECTIONS):
            _flush_page()
            section = line[3:].strip()
            i += 1
            continue

        if section.startswith("人物代號"):
            if m := _LEGEND_RE.match(line.strip()):
                aliases.append(m.group(1))
        elif section.startswith("現有記憶頁"):
            if m := _PAGE_HEAD_RE.match(line.strip()):
                _flush_page()
                current_page = m.group(1)
                pages[current_page] = (m.group(2).split("，", 1)[0].strip(), "")
            elif current_page is not None:
                page_buf.append(line)
        elif section.startswith("待整理的筆記"):
            stripped = line.strip()
            if stripped and stripped != "（無）" and stripped.startswith("-"):
                note, i = _parse_note_entry(lines, i)
                notes.append(note)
                continue
        i += 1

    _flush_page()
    if not pages:
        msg = "假做夢找不到任何可寫入的記憶頁。"
        raise api_error(msg)

    return mode, pages, aliases, notes


def _append_bullet_to_page(existing: str, label: str, section_name: str, bullet: str) -> str:
    """Append a bullet under `## <section_name>` in a markdown page (rewrite mode)."""
    if not existing or existing == "（尚未建立）":
        return f"# {label}：近況\n\n## {section_name}\n- {bullet}"
    lines = existing.splitlines()
    header = f"## {section_name}"
    for idx, line in enumerate(lines):
        if line.strip() == header:
            insert_at = idx + 1
            while insert_at < len(lines) and not lines[insert_at].startswith("## "):
                insert_at += 1
            lines.insert(insert_at, f"- {bullet}")
            return "\n".join(lines)
    return f"{existing.rstrip()}\n\n{header}\n- {bullet}"


class FakeModel:
    """Searches when it is asked something, takes a note on「記住」, quotes the first hit, and dreams in ops/rewrite."""

    def __init__(self) -> None:
        self.heard = ""  # what the speakers of this turn said, without the prompt around it

    async def create(self, **kwargs: Any) -> Any:
        messages = kwargs["messages"]
        last = messages[-1]
        size = sum(len(text_of(m.get("content"))) for m in messages) // 2
        if REQUEST_KIND.get() in DREAM_KINDS:
            return self._dream(text_of(last.get("content")), size)
        if last["role"] == "tool":
            return resp(content=self._quote(text_of(last["content"])), prompt_tokens=size)
        if PROACTIVE_MARK in text_of(last.get("content")):
            return resp(content="（假模型）想到一件事，來找你聊聊喵！", prompt_tokens=size)
        if kwargs.get("tools") and kwargs.get("tool_choice") != "none":
            if "記住" in self.heard:
                return resp(content="（假模型）記下來了喵！", prompt_tokens=size,
                            tool_calls=[tool_call("fake", "remember", {"content": self.heard[:200]})])
            if QUESTION.search(self.heard):
                return resp(prompt_tokens=size, tool_calls=[tool_call("fake", "search_memory", {"query": self.heard[:200]})])
        return resp(content="（假模型）收到喵！", prompt_tokens=size)

    @staticmethod
    def _dream(prompt: str, size: int) -> Any:
        mode, pages, aliases, notes = _parse_dream_prompt(prompt)
        verdicts: list[dict[str, Any]] = []

        if mode == "ops":
            ops: list[dict[str, Any]] = []
            titled: set[str] = set()
            for note in notes:
                subject, alias = FakeModel._target_subject(note["who"], pages)
                label, existing = pages[subject]
                date_str = note["date"] or "近期"
                if subject == "shared":
                    who = [alias] if alias else (aliases[:1] or [])
                    op: dict[str, Any] = {
                        "subject": "shared", "op": "add", "section": "近期事件",
                        "text": f"{note['body']}（{date_str}，對話，已確認）",
                    }
                    if who:
                        op["who"] = who
                    ops.append(op)
                else:
                    if (not existing or existing == "（尚未建立）") and subject not in titled:
                        ops.append({"subject": subject, "op": "set_title", "text": f"# {label}：近況"})
                        titled.add(subject)
                    ops.append({
                        "subject": subject, "op": "add", "section": "基本與近況",
                        "text": f"{note['body']}（{date_str}，對話，已確認）",
                    })
                verdicts.append({"note_id": note["note_id"], "verdict": "integrated", "reason": "假模型已寫入記憶頁"})
            payload = {"ops": ops, "notes": verdicts}
        else:
            updated: dict[str, str] = {}
            for note in notes:
                subject, alias = FakeModel._target_subject(note["who"], pages)
                label, existing = pages[subject]
                current = updated.get(subject, existing)
                date_str = note["date"] or "近期"
                if subject == "shared":
                    marker = f"〔{alias}〕" if alias else (f"〔{aliases[0]}〕" if aliases else "")
                    bullet = f"{note['body']}（{date_str}，對話，已確認）{marker}"
                    updated[subject] = _append_bullet_to_page(current, label, "近期事件", bullet)
                else:
                    bullet = f"{note['body']}（{date_str}，對話，已確認）"
                    updated[subject] = _append_bullet_to_page(current, label, "基本與近況", bullet)
                verdicts.append({"note_id": note["note_id"], "verdict": "integrated", "reason": "假模型已寫入記憶頁"})
            payload = {
                "pages": [{"subject": subj, "content": content} for subj, content in updated.items()],
                "notes": verdicts,
            }

        return resp(content=json.dumps(payload, ensure_ascii=False), prompt_tokens=size)

    @staticmethod
    def _target_subject(who: str, pages: dict[str, tuple[str, str]]) -> tuple[str, str | None]:
        if m := _ALIAS_IN_WHO_RE.search(who):
            alias = m.group(1)
            subject = f"user:{alias}"
            if subject not in pages:
                msg = f"假做夢找不到目標記憶頁：{subject}"
                raise api_error(msg)
            return subject, alias
        if who == "未指定" and "shared" in pages:
            return "shared", None
        msg = f"假做夢無法判定筆記目標頁面（關於：{who}）。"
        raise api_error(msg)

    @staticmethod
    def _quote(result: str) -> str:
        first = next((line.strip() for line in result.splitlines() if line.strip()), "（空的結果）")
        return f"（假模型）搜尋結果的第一行：{first[:200]}"


def render_chat(messages: list[dict]) -> str:
    """The conversation as one text prompt for `claude -p`."""
    lines = []
    for m in messages:
        content = text_of(m.get("content"))
        if m["role"] == "tool":
            lines.append(f"[工具結果]\n{content}")
            continue
        if content:
            lines.append(f"{'[你]' if m['role'] == 'assistant' else '[對方]'}\n{content}")
        lines += [f"[你呼叫了 {call['function']['name']}]\n{call['function']['arguments']}"
                  for call in m.get("tool_calls") or ()]
    return "\n\n".join([*lines, "[輪到你]"])


def answer_schema(tools: list[dict]) -> dict:
    properties: dict[str, Any] = {
        "action": {"type": "string", "enum": ["reply", *(t["function"]["name"] for t in tools)]},
        "text": {"type": "string"},
    }
    for tool in tools:
        properties |= tool["function"]["parameters"]["properties"]
    return {"type": "object", "properties": properties, "required": ["action"]}


def describe_tools(tools: list[dict]) -> str:
    return "\n".join(f"- {f['name']}：{f['description']} 要填的欄位：{'、'.join(f['parameters']['properties'])}。"
                     for f in (t["function"] for t in tools))


class ClaudeModel:
    def __init__(self, limit: int = CLAUDE_CALLS, command: str = "claude", max_wait: float = CLAUDE_TIMEOUT_S) -> None:
        self.limit, self.command, self.max_wait = limit, command, max_wait
        self.calls = 0

    async def create(self, **kwargs: Any) -> Any:
        if self.calls >= self.limit:
            msg = f"子代理已經用了 {self.calls} 次，到達這次開啟的上限。請切回假模型，或重新開啟測試台。"
            raise api_error(msg)
        self.calls += 1
        system, *chat = kwargs["messages"]
        tools = (kwargs.get("tools") or []) if kwargs.get("tool_choice") != "none" else []
        events = await self._run(text_of(system["content"]) + PROTOCOL.format(tools=describe_tools(tools)),
                                 render_chat(chat), answer_schema(tools))
        return self._answer(events, tools)

    def arguments(self, system_file: Path, schema: dict) -> list[str]:
        return [self.command, "-p", "--model", CLAUDE_MODEL, "--system-prompt-file", str(system_file),
                "--tools", "", "--strict-mcp-config", "--setting-sources", "", "--safe-mode", "--disable-slash-commands",
                "--no-session-persistence", "--output-format", "stream-json", "--verbose",
                "--json-schema", json.dumps(schema, ensure_ascii=False)]

    async def _run(self, system: str, prompt: str, schema: dict) -> list[dict]:
        env = {k: v for k, v in os.environ.items() if k not in PAID_KEYS}
        with tempfile.TemporaryDirectory(prefix="qa_claude_") as folder, tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", prefix="qa_system_", suffix=".txt") as system_file:
            system_file.write(system)
            system_file.flush()
            try:
                process = await asyncio.create_subprocess_exec(
                    *self.arguments(Path(system_file.name), schema), cwd=folder, env=env, stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            except OSError as e:
                msg = f"叫不動 claude 指令：{e}"
                raise api_error(msg) from e
            try:
                out, err = await asyncio.wait_for(process.communicate(prompt.encode()), self.max_wait)
            except TimeoutError:
                msg = f"子代理超過 {self.max_wait:g} 秒沒有回答。"
                raise api_error(msg) from None
            finally:  # also when the scenario is reset meanwhile
                if process.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
        events = []
        for line in out.decode(errors="replace").splitlines():
            with contextlib.suppress(json.JSONDecodeError):
                if isinstance(event := json.loads(line), dict):
                    events.append(event)
        if not events:
            msg = f"子代理沒有回答（結束碼 {process.returncode}）：{err.decode(errors='replace').strip()[:300]}"
            raise api_error(msg)
        return events

    @staticmethod
    def _answer(events: list[dict], tools: list[dict]) -> Any:
        start = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), None)
        if start is None:
            msg = "子代理沒有回報它有哪些工具，這次的回答不採用。"
            raise api_error(msg)
        extra = [t for t in start.get("tools", []) if t != ANSWER_TOOL] + [str(s) for s in start.get("mcp_servers", [])]
        if extra:
            msg = f"子代理帶了不該有的工具（{'、'.join(extra)[:200]}），這次的回答不採用。"
            raise api_error(msg)
        result = next((e for e in reversed(events) if e.get("type") == "result"), {})
        answer = result.get("structured_output")
        if result.get("is_error") or not isinstance(answer, dict):
            msg = f"子代理沒有給出可用的回答：{str(result.get('result') or result.get('subtype') or '沒有結果')[:300]}"
            raise api_error(msg)
        usage = result.get("usage") or {}
        cached = int(usage.get("cache_read_input_tokens") or 0)
        numbers = {"prompt_tokens": cached + int(usage.get("input_tokens") or 0)
                   + int(usage.get("cache_creation_input_tokens") or 0),
                   "cached_tokens": cached, "completion_tokens": int(usage.get("output_tokens") or 0)}
        action = answer.get("action")
        text = str(answer.get("text") or "")
        if action == "reply":
            return resp(content=text, **numbers)
        for tool in (t["function"] for t in tools):
            if tool["name"] == action:
                params = tool.get("parameters") or {}
                required = params.get("required") or []
                missing = [
                    k for k in required
                    if k not in answer or answer[k] is None or (isinstance(answer[k], str) and not answer[k].strip())
                ]
                if missing:
                    msg = f"子代理呼叫工具 {action} 時缺少必填參數：{'、'.join(missing)}"
                    raise api_error(msg)
                args = {k: answer[k] for k in params.get("properties", {}) if k in answer}
                return resp(content=text or None, tool_calls=[tool_call("claude", tool["name"], args)], **numbers)
        msg = f"子代理回傳了無效的 action：{action!r}"
        raise api_error(msg)


class ModelSwitch:
    """The client the bot gets. Switching applies from the next request on.

    Dreaming requests (`REQUEST_KIND in DREAM_KINDS`) always use `fake` so fast-forwarding never spends Claude quota.
    """

    def __init__(self, claude: ClaudeModel | None = None) -> None:
        self.fake, self.claude = FakeModel(), claude or ClaudeModel()
        self.mode = FAKE
        self.chat = SimpleNamespace(completions=self)
        self.on_request: Callable[[str], None] | None = None

    async def create(self, **kwargs: Any) -> Any:
        kind = REQUEST_KIND.get()
        if kind == "chat" and kwargs.get("messages") and kwargs["messages"][-1].get("role") == "tool":
            reported_kind = "tool"
        else:
            reported_kind = kind
        if self.on_request is not None:
            self.on_request(reported_kind)
        use_fake = self.mode != CLAUDE or kind in DREAM_KINDS
        return await (self.fake if use_fake else self.claude).create(**kwargs)

    async def close(self) -> None:
        pass

    def status(self) -> dict:
        return {"mode": self.mode, "calls": self.claude.calls, "limit": self.claude.limit}
