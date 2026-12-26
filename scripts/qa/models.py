"""The model behind the persona: a scripted fake, or Claude Haiku through the `claude` CLI.

Both stand in for the OpenAI client: the bot only calls `client.chat.completions.create(**kwargs)`. `claude` runs
without any tool, setting, MCP server or project file, in an empty folder; it can only answer with JSON that names a
reply or a memory tool, and the bot's own code runs that tool. It uses the owner's Claude subscription, so it has to be
confirmed in the page and stops after `limit` calls. API keys are removed from its environment: no paid API.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import openai

from tests.fake_llm import resp, tool_call

FAKE, CLAUDE = "fake", "claude"
CLAUDE_MODEL = "haiku"
CLAUDE_TIMEOUT_S = 90
CLAUDE_CALLS = 40
PAID_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
ANSWER_TOOL = "StructuredOutput"  # how the CLI returns --json-schema output; the only tool it may have

QUESTION = re.compile(r"[?？]|什麼|誰|哪|幾|嗎|記得|最近|怎麼")
PROACTIVE_MARK = "（系統提示，不是"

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


class FakeModel:
    """Searches when it is asked something, takes a note on「記住」, and quotes the first hit. No network."""

    def __init__(self) -> None:
        self.heard = ""  # what the speakers of this turn said, without the prompt around it

    async def create(self, **kwargs: Any) -> Any:
        messages = kwargs["messages"]
        last = messages[-1]
        size = sum(len(text_of(m.get("content"))) for m in messages) // 2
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
        text = str(answer.get("text") or "")
        for tool in (t["function"] for t in tools):
            if tool["name"] == answer.get("action"):
                args = {k: answer[k] for k in tool["parameters"]["properties"] if k in answer}
                return resp(content=text or None, tool_calls=[tool_call("claude", tool["name"], args)], **numbers)
        return resp(content=text, **numbers)


class ModelSwitch:
    """The client the bot gets. Switching applies from the next request on."""

    def __init__(self, claude: ClaudeModel | None = None) -> None:
        self.fake, self.claude = FakeModel(), claude or ClaudeModel()
        self.mode = FAKE
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **kwargs: Any) -> Any:
        return await (self.claude if self.mode == CLAUDE else self.fake).create(**kwargs)

    async def close(self) -> None:
        pass

    def status(self) -> dict:
        return {"mode": self.mode, "calls": self.claude.calls, "limit": self.claude.limit}
