"""A scripted stand-in for the OpenAI client, shared by the tests and the dashboard dev server.

    state.llm_api.llm_apis = [FakeClient([resp(tool_calls=[tool_call("c1", "search_memory", {"query": "x"})]),
                                          resp(content="好")])]

Each `create()` pops the next script step: a response object, or a callable(kwargs) that returns one (or raises).
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any


def resp(content: str | None = None, tool_calls: list | None = None, reasoning: str | None = None, *,
         prompt_tokens: int = 10, completion_tokens: int = 5, cached_tokens: int = 0, cost: float = 0.0) -> Any:
    msg = SimpleNamespace(content=content, tool_calls=tool_calls, reasoning_content=reasoning, reasoning=None)
    usage = SimpleNamespace(
        prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
        prompt_tokens_details=SimpleNamespace(cached_tokens=cached_tokens), cost=cost,
    )
    return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")], usage=usage)


def tool_call(call_id: str, name: str, args: dict) -> Any:
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=json.dumps(args, ensure_ascii=False)))


class FakeCompletions:
    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.calls: list[dict] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        step = self.script.pop(0)
        return step(kwargs) if callable(step) else step


class FakeClient:
    def __init__(self, script: list) -> None:
        self.completions = FakeCompletions(script)
        self.chat = SimpleNamespace(completions=self.completions)

    async def close(self) -> None:
        pass
