# helper_func/llm_agent_API.py
from __future__ import annotations

import json
from collections import defaultdict, deque
from time import perf_counter, time_ns
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import openai
from openai import AsyncOpenAI

from config_loader import cfg, config_toml
from helper_func import moderation
from helper_func.moderation import ActionState, PendingMessage, TrimedResponse
from helper_func.utilFunc import PlaceholderReplacer, UserDict, wcformat
from persona_db.DatabaseModels import ORIGIN_PROACTIVE, ChatInteraction
from persona_db.helper_func import iso_timestamp

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from helper_func.turn_trace import TurnTrace
    from persona_db.PersonaDatabase import Persona

    ToolExecutor = Callable[[str, dict], Awaitable[str]]
    UsageHook = Callable[[str, str, dict[str, float], bool], None]

provider_llm = config_toml["llm_model"].get("provider_llm", "NOT_FOUND")
round_robin_quota = config_toml["llm_model"].get("round_robin_quota", 50)


SKIP_REPLY = "SKIP"  # a proactive turn's "I'd rather not say anything now"


def is_skip(content: str, token: str = SKIP_REPLY) -> bool:
    """The reply is the skip token (possibly decorated: `SKIP`, **SKIP**, SKIP。, "SKIP（理由）")."""
    return content.strip().lstrip("`*_ ").upper().startswith(token.upper())


def session_window() -> tuple[int, int]:
    """(keep, chunk): session memory grows to keep+chunk turns, then drops back to `keep` in one go.

    Trimming in chunks instead of sliding one turn at a time keeps the history prefix identical for `chunk`
    turns, so provider prefix caches (DeepSeek, OpenAI-compatible) keep hitting. chunk = 0 -> classic sliding.
    """
    return int(cfg("llm_model", "detail_memory_range", 14)), max(0, int(cfg("memory", "window_chunk", 7)))


def provider_model(name: str) -> str:
    """[api_token.<name>] model. Providers name the same model differently, so the id lives with the provider."""
    return str(config_toml.get("api_token", {}).get(name, {}).get("model") or "")


BILLING_MODES = ("token", "request")


def provider_billing(name: str) -> str:
    """[api_token.<name>] billing: "token" (paid per token, cost matters) or "request" (a quota of requests, the
    count matters); "unknown" when missing or misspelled."""
    value = str(config_toml.get("api_token", {}).get(name, {}).get("billing") or "").strip().lower()
    return value if value in BILLING_MODES else "unknown"


def provider_parallel_tools(name: str) -> bool:
    """[api_token.<name>] parallel_tool_calls: let the model return several tool calls in one response.
    Off unless set: some providers reject the field (scripts/provider_probe.py reports which models support it)."""
    return bool(config_toml.get("api_token", {}).get(name, {}).get("parallel_tool_calls", False))


def model_billing() -> dict[str, str]:
    """Billing mode per model id. Usage rows are keyed by model but billing is set per provider, so a model id that
    providers with different billing serve is "mixed" rather than guessed."""
    result: dict[str, str] = {}
    for name, section in config_toml.get("api_token", {}).items():
        if not isinstance(section, dict) or not section.get("model"):
            continue
        model, billing = str(section["model"]), provider_billing(name)
        result[model] = billing if result.get(model, billing) == billing else "mixed"
    return result


class _ProviderPool:
    """Clients for one [api_token.<name>] provider, with round-robin key rotation."""

    def __init__(self, name: str):
        token = config_toml.get("api_token", {}).get(name)
        if not token:
            msg = f"Unknown LLM provider: [api_token.{name}] is missing"
            raise RuntimeError(msg)
        keys = token.get("keys", [])
        if not keys:
            msg = f"No API keys configured under [api_token.{name}]"
            raise RuntimeError(msg)
        self.name = name
        self.url = token.get("url", "")
        if not self.url:  # an empty base_url makes the OpenAI SDK silently call api.openai.com with this key
            msg = f"[api_token.{name}] has no url"
            raise RuntimeError(msg)
        self.clients = [AsyncOpenAI(api_key=key, base_url=self.url) for key in keys]
        self.index = 0
        self.usage = 0

    @property
    def client(self) -> AsyncOpenAI:
        return self.clients[self.index % len(self.clients)]

    def rotate(self, quota: int) -> None:
        self.usage += 1
        if self.usage >= quota and len(self.clients) > 1:
            print(f"[{self.name}] switching API key {self.index} -> {(self.index + 1) % len(self.clients)}")
            self.index = (self.index + 1) % len(self.clients)
            self.usage = 0


def image_part(encoded_image: str, mime: str = "image/jpeg") -> dict:
    """OpenAI-style image content part."""
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded_image}", "detail": "low"}}


def _attach_image(messages: list[dict], image: dict | None) -> list[dict]:
    """Return a copy of `messages` whose last message also carries `image`.

    Never mutates the input: the last message dict is shared with session-memory bookkeeping,
    so mutating it used to leak base64 images into memory (and into every later request).
    """
    result = list(messages)
    if not image or not result:
        return result
    last = dict(result[-1])
    text = last.get("content", "")
    if isinstance(text, str):
        last["content"] = [image, {"type": "text", "text": text}]
        result[-1] = last
    return result


def usage_numbers(usage: Any) -> dict[str, float]:
    """Normalize one response's usage. `cached_tokens` = prompt tokens served from the provider's prefix cache
    (DeepSeek: prompt_cache_hit_tokens; OpenAI-compatible: prompt_tokens_details.cached_tokens)."""
    if not usage:
        return {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "cost": 0.0}
    details = getattr(usage, "prompt_tokens_details", None)
    cached = getattr(usage, "prompt_cache_hit_tokens", None) or (getattr(details, "cached_tokens", None) if details else 0)
    return {
        "prompt_tokens": getattr(usage, "prompt_tokens", 0) or 0,
        "completion_tokens": getattr(usage, "completion_tokens", 0) or 0,
        "cached_tokens": cached or 0,
        "cost": float(getattr(usage, "cost", 0) or 0),
    }


def _accumulate_usage(total: dict[str, float], usage: Any) -> None:
    if not usage:
        return
    total["prompt_tokens"] += getattr(usage, "prompt_tokens", 0) or 0
    total["completion_tokens"] += getattr(usage, "completion_tokens", 0) or 0
    total["total_tokens"] += getattr(usage, "total_tokens", 0) or 0
    total["cost"] += getattr(usage, "cost", 0) or 0  # some providers (OpenRouter) report cost


class LLMAPI:
    def __init__(self, _debug_mode: bool = False) -> None:
        main = _ProviderPool(provider_llm)  # first, so a missing section / keys / url is what gets reported
        self.main_model: str = provider_model(provider_llm)  # /selectmodel changes it until the next restart
        if not self.main_model:
            msg = (f"[api_token.{provider_llm}] has no model "
                   f"(put it above any [api_token.{provider_llm}.extra_body] header)")
            raise RuntimeError(msg)
        self.available_models: list[str] = []  # Cache for available models
        self.max_tokens = config_toml["llm_model"].get("max_tokens", 5120)
        self.round_robin_quota = round_robin_quota

        self.debug_mode = _debug_mode
        # called once per completion request: (model, kind, usage_numbers, error). Set by ChatContextManager.
        self.usage_hook: UsageHook | None = None
        self.main_provider = provider_llm
        self._pools: dict[str, _ProviderPool] = {provider_llm: main}
        # no maxlen: trimmed in chunks by _append_session (see session_window)
        self.persona_session_memory: defaultdict[int, deque[ChatInteraction]] = defaultdict(deque)
        print(f"Loaded LLM API with model = {self.main_model}, created {len(main.clients)} clients @ {main.url}.")

    def pool(self, provider: str | None = None) -> _ProviderPool:
        """Client pool for a provider (created on first use); None = the main chat provider."""
        name = provider or self.main_provider
        if name not in self._pools:
            self._pools[name] = _ProviderPool(name)
        return self._pools[name]

    @property
    def llm_apis(self) -> list[AsyncOpenAI]:
        return self.pool().clients

    @llm_apis.setter
    def llm_apis(self, clients: list) -> None:  # used by tests to inject fake clients
        self.pool().clients = clients

    def extra_body_for(self, provider: str | None = None) -> dict:
        """Extra request fields: [api_token.<provider>.extra_body]."""
        name = provider or self.main_provider
        return dict(config_toml.get("api_token", {}).get(name, {}).get("extra_body") or {})

    def model_for(self, provider: str | None = None) -> str:
        """Default model of a request: the chat model on the chat provider, else that provider's own `model`."""
        if not provider or provider == self.main_provider:
            return self.main_model
        return provider_model(provider)

    def routing_status(self) -> str:
        """The chat model in use, plus what config.toml says if that differs.
        Posted to Discord, so provider and model names only: never anything else from [api_token]."""
        status = f"chat: `{self.main_model}` @ `{self.main_provider}`"
        file_provider = str(cfg("llm_model", "provider_llm", ""))
        file_model = provider_model(file_provider)
        if (file_provider, file_model) != (self.main_provider, self.main_model):
            status += (f"\n⚠️ config.toml has `{file_model or '(no model)'}` @ `{file_provider}`, "
                       "which applies after a restart")
        return status

    @property
    def extra_body(self) -> dict:
        return self.extra_body_for(None)

    @property
    def max_tool_rounds(self) -> int:
        return int(cfg("memory", "max_tool_rounds", 2))

    async def cleanup(self):
        total = 0
        for pool in self._pools.values():
            for client in pool.clients:
                await client.close()
                total += 1
        print(f"Closed {total} LLM API clients.")

    def update_main_model(self, new_model: str):
        """Update the main model used for LLM interactions."""
        self.main_model = new_model
        print(f"Main model updated to: {self.main_model}")

    # ------------------------------------------------------------------ session memory

    def inspect_memory(self, persona_id: int) -> list[ChatInteraction]:
        return list(self.persona_session_memory.get(persona_id, ()))

    def reset_memory(self, persona_id: int):
        self.persona_session_memory.pop(persona_id, None)

    def hydrate(self, persona_id: int, interactions: Iterable[ChatInteraction]) -> int:
        """Load persisted turns into an empty session (after a restart). Never clobbers a live session."""
        mem = self.persona_session_memory[persona_id]
        if mem:
            return 0
        mem.extend(interactions)
        return len(mem)

    def session_msg_uids(self, persona_id: int) -> set[int]:
        return {ci.msg_uid for ci in self.persona_session_memory.get(persona_id, ())}

    def mark_memorized(self, persona_id: int, msg_uids: Iterable[int]) -> None:
        uids = set(msg_uids)
        for ci in self.persona_session_memory.get(persona_id, ()):
            if ci.msg_uid in uids:
                ci.is_memorized = True

    def revert_last_interaction(self, persona_id: int) -> ChatInteraction | None:
        """Remove and return the last interaction for a given persona."""
        chat_mem = self.persona_session_memory[persona_id]
        if chat_mem:
            removed_interaction = chat_mem.pop()
            print(f"Reverted last interaction for persona {persona_id}: {removed_interaction.msg_uid}")
            return removed_interaction
        print(f"No interactions to revert for persona {persona_id}.")
        return None

    def commit_interaction(self, persona_id: int, interaction: ChatInteraction) -> None:
        """Publish a generated turn to the same session window used by immediate callers."""
        self._append_session(persona_id, interaction)

    def _append_session(self, persona_id: int, interaction: ChatInteraction) -> None:
        mem = self.persona_session_memory[persona_id]
        mem.append(interaction)
        keep, chunk = session_window()
        if len(mem) > keep + chunk:
            while len(mem) > keep:
                mem.popleft()

    @staticmethod
    def expand_chat_interaction_to_messages(
        chat_interactions: Iterable[ChatInteraction], skip_memorized: bool = False
    ) -> list[dict]:
        messages = []
        for interaction in chat_interactions:
            # skip messages that are already marked as memorized if skip_memorized is True
            if skip_memorized and interaction.is_memorized:
                continue

            if interaction.user_prompt and interaction.main_content:
                _user_role_name = interaction.user_internal_name or f"User{interaction.user_uid % 10000}"
                _content = (
                    f"{interaction.user_display_name} said {interaction.user_prompt}"
                    if interaction.user_display_name and not interaction.raw_prompt
                    else interaction.user_prompt
                )
                messages.extend(({"role": "user", "content": _content, "name": _user_role_name},
                                 {"role": "assistant", "content": interaction.main_content}))

        return messages

    def _debug_response(self, timestamp: int, message: str = "") -> TrimedResponse:
        return TrimedResponse(
            response_text=f"[Debug] {iso_timestamp()} {message}",
            timestamp=timestamp,
            _code=-1,
        )

    def _debug_system_instruction(self, _persona: Persona, _user_dict: UserDict) -> str:
        _pr = PlaceholderReplacer(_user_dict)
        return _pr.replace_placeholders(_persona.content)

    # ------------------------------------------------------------------ core request

    async def llm_api_v6(
        self,
        messages: list[dict],
        system: str,
        user_dict: UserDict,
        image: dict | None = None,
        *,
        tools: list[dict] | None = None,
        tool_executor: ToolExecutor | None = None,
        model: str | None = None,
        moderate: bool = True,
        timestamp: int | None = None,
        max_tokens: int | None = None,
        kind: str = "chat",
        provider: str | None = None,
        moderation_input: str | None = None,
        trace: TurnTrace | None = None,
        inline_tools: frozenset[str] = frozenset(),
        skip_token: str | None = None,
    ) -> TrimedResponse:
        """
        messages: chat messages (user / assistant)
        system: system instruction string
        user_dict: the user this reply is for (shown in the moderation UI)
        image: optional image part attached to the last user message
        tools / tool_executor: optional OpenAI function tools; calls are executed and fed back,
            at most `max_tool_rounds` times, then the model is forced to answer (tool_choice="none").
        moderate: route the final reply through the moderation queue (False for internal calls).
        kind: usage-counter label of the first request ("chat", "dream"); tool follow-up rounds count as "tool".
        provider: [api_token.<name>] to use; None = main chat provider.
        moderation_input: what the moderation UI shows as the user's message (default: last message content).
        trace: the dashboard's record of this chat turn (requests, tool calls, phase); None for internal calls.
        inline_tools: tools whose result the model never needs (e.g. "remember"). When a response already has
            reply text and only calls these, they run and that text is the answer: no request to read "已記下".
        skip_token: a reply starting with it means "say nothing" (a proactive turn): returned as `skipped`,
            never moderated.
        """
        _timestamp = timestamp or time_ns()
        if self.debug_mode:
            return self._debug_response(_timestamp, "Debug response.")

        message_list: list[dict] = [{"role": "system", "content": system}, *_attach_image(messages, image)]
        use_tools = bool(tools and tool_executor)
        thinking_parts: list[str] = []
        tool_log: list[tuple[str, dict, str]] = []
        usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost": 0.0}
        rounds = 0

        while True:
            kwargs: dict[str, Any] = {
                "model": model or self.model_for(provider),
                "messages": message_list,
                "max_tokens": max_tokens or self.max_tokens,
                "extra_body": self.extra_body_for(provider),
            }
            if use_tools:
                kwargs["tools"] = tools
                if provider_parallel_tools(provider or self.main_provider):
                    kwargs["parallel_tool_calls"] = True  # only next to `tools`: APIs reject it on its own
                if rounds >= self.max_tool_rounds:
                    kwargs["tool_choice"] = "none"
            request_kind = kind if rounds == 0 else "tool"
            pool = self.pool(provider)
            if trace:
                trace.set_phase(f"LLM request {len(trace.requests) + 1}")
            started = perf_counter()
            try:
                response = await pool.client.chat.completions.create(**kwargs)
            except openai.APIError as e:
                self._report_usage(kwargs["model"], request_kind, None, error=True)
                if trace:
                    trace.add_request(request_kind, pool.name, kwargs["model"], None, perf_counter() - started,
                                      error=f"{type(e).__name__}: {e}")
                    trace.fail("api_error")
                print(f"API Error: {e!r}\n---")
                return self._debug_response(_timestamp, f"API Error: {e}")
            latency = perf_counter() - started
            pool.rotate(self.round_robin_quota)
            self._report_usage(kwargs["model"], request_kind, getattr(response, "usage", None), error=False)
            if trace:
                trace.add_request(request_kind, pool.name, kwargs["model"],
                                  usage_numbers(getattr(response, "usage", None)), latency)

            if not getattr(response, "choices", None):
                print(f"API response has no choices: {response}")
                if trace:
                    trace.fail("api_error")
                return self._debug_response(_timestamp, f"API response has no choices: {response}")

            message = response.choices[0].message
            thinking = getattr(message, "reasoning", None) or getattr(message, "reasoning_content", None)
            if thinking:
                thinking_parts.append(str(thinking))
            _accumulate_usage(usage, response.usage)

            tool_calls = getattr(message, "tool_calls", None) or []
            if not (use_tools and tool_calls and rounds < self.max_tool_rounds):
                content = message.content or ""
                break
            # The answer is already written and the calls only record something: run them, then stop.
            answered_inline = bool((message.content or "").strip()) and all(
                tc.function.name in inline_tools for tc in tool_calls)

            assert tool_executor is not None
            rounds += 1
            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "content": message.content or "",
                "tool_calls": [
                    {"id": tc.id, "type": "function",
                     "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                    for tc in tool_calls
                ],
            }
            # DeepSeek thinking mode expects its reasoning echoed back within the same turn
            if getattr(message, "reasoning_content", None):
                assistant_msg["reasoning_content"] = message.reasoning_content
            message_list.append(assistant_msg)
            tool_failed = False
            for tc in tool_calls:
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                if not isinstance(args, dict):
                    args = {}
                if trace:
                    trace.set_phase(f"tool {tc.function.name}")
                try:
                    result = await tool_executor(tc.function.name, args)
                except Exception as e:
                    tool_failed = True
                    result = f"工具執行失敗：{e}"
                if trace:
                    trace.add_tool_call(tc.function.name, args, result)  # in full; tool_log is the Discord preview
                tool_log.append((tc.function.name, args, result[:300]))
                message_list.append({"role": "tool", "tool_call_id": tc.id, "content": result})
            consume_followup = getattr(tool_executor, "consume_followup", None)
            needs_followup = bool(consume_followup()) if callable(consume_followup) else False
            if tool_failed or needs_followup:
                answered_inline = False
            if answered_inline:
                content = message.content or ""
                break

        thinking_content = "\n\n".join(thinking_parts)
        if not content.strip():
            if trace:
                trace.fail("empty")
            return TrimedResponse(
                response_text="[Empty response from model]",
                thinking_content=thinking_content,
                timestamp=_timestamp,
                token_usage=usage,
                tool_log=tool_log,
                _code=-1,
            )

        if skip_token and is_skip(content, skip_token):
            return TrimedResponse(
                response_text=skip_token,
                thinking_content=thinking_content,
                timestamp=_timestamp,
                token_usage=usage,
                tool_log=tool_log,
                _code=-1,
                skipped=True,
            )

        if moderate:
            if trace:
                trace.set_phase("moderation")
            last_content = moderation_input if moderation_input is not None else (
                messages[-1].get("content", "") if messages else "")
            final_msg = await moderation.get_pending_manager().moderate(
                PendingMessage(
                    uid=str(uuid4()),
                    user_id=user_dict.uid,
                    user_display_name=user_dict.effective_name,
                    input_msg=last_content if isinstance(last_content, str) else "",
                    content=content,
                )
            )
            if final_msg._action_state == ActionState.REJECTED:
                return TrimedResponse(
                    response_text="[REJECTED]",
                    thinking_content=thinking_content,
                    timestamp=_timestamp,
                    token_usage=usage,
                    tool_log=tool_log,
                    _code=-1,
                    rejected=True,
                )
            content = final_msg.content

        return TrimedResponse(
            response_text=content,
            thinking_content=thinking_content,
            timestamp=_timestamp,
            token_usage=usage,
            tool_log=tool_log,
            _code=200,
        )

    def _report_usage(self, model: str, kind: str, usage: Any, *, error: bool) -> None:
        if self.usage_hook is None:
            return
        try:
            self.usage_hook(model, kind, usage_numbers(usage), error)
        except Exception as e:  # noqa: BLE001 - accounting must never break a chat
            print(f"usage hook failed: {e!r}")

    async def complete(
        self,
        system: str,
        user_content: str,
        *,
        model: str | None = None,
        max_tokens: int | None = None,
        provider: str | None = None,
        kind: str = "dream",
    ) -> TrimedResponse:
        """Single internal completion (no persona, no tools, no moderation). Used by dreaming / backfill."""
        return await self.llm_api_v6(
            [{"role": "user", "content": user_content}],
            system,
            user_dict=UserDict(uid=0, name="System"),
            model=model,
            moderate=False,
            max_tokens=max_tokens,
            kind=kind,
            provider=provider,
        )

    async def persona_chat_oneshot(
        self,
        prompt_str: str,
        _persona: Persona,
        _user_dict: UserDict,
        encoded_image: str | None = None,
        image_mime: str = "image/jpeg",
        *,
        memory_context: str = "",
        system_prompt: str | None = None,
        depth0: str = "",
        tools: list[dict] | None = None,
        tool_executor: ToolExecutor | None = None,
        stored_prompt: str | None = None,
        msg_uid: int | None = None,
        trace: TurnTrace | None = None,
        inline_tools: frozenset[str] = frozenset(),
        participant_uids: list[int] | None = None,
        proactive: bool = False,
        commit_session: bool = True,
    ) -> TrimedResponse:
        """Get a response from the LLM for a given persona and user prompt (and message context from recent memory).

        On success return `response.interaction` and append it to session memory unless the caller
        defers that step with `commit_session=False` until delivery.
        `stored_prompt` overrides what is remembered as the user's prompt (e.g. "[畫面截圖] ...").
        `proactive`: the persona starts the conversation. `prompt_str` is an instruction, sent as is (not
        "<name> said …"); the model may answer SKIP (returned as `skipped`, nothing stored); the turn is
        stored with `stored_prompt` and origin=proactive.
        `system_prompt` (stable, cache-friendly prefix) and `depth0` (volatile block placed right before the
        user's words in the latest message, never stored in history) come from helper_func.prompt_preset;
        without them the persona card + `memory_context` is used as the system prompt (legacy layout).
        """
        persona_name = _persona.persona_name or "UnknownPersona"

        if system_prompt is None:
            system_instruction = PlaceholderReplacer(_user_dict, persona_name).replace_placeholders(_persona.content)
            if memory_context:
                system_instruction = f"{system_instruction}\n\n{memory_context}"
        else:
            system_instruction = system_prompt

        _debug_user_persona_pair = f"{wcformat(_user_dict.name)}@{persona_name}"
        print(f"{_debug_user_persona_pair}: {prompt_str}\n")

        # a mailbox batch with several speakers already reads "A said …\nB said …"
        raw = proactive or bool(participant_uids and len(participant_uids) > 1)
        said = prompt_str if raw else f"{_user_dict.effective_name} said {prompt_str}"
        latest_prompt = {
            "role": "user",
            "content": f"{depth0}\n\n{said}" if depth0 else said,
            "name": _user_dict.role_name,
        }

        chat_mem = self.persona_session_memory.get(_persona.uid, ())
        _timestamp = msg_uid or time_ns()
        try:
            response = await self.llm_api_v6(
                [*self.expand_chat_interaction_to_messages(chat_mem), latest_prompt],
                system_instruction,
                user_dict=_user_dict,
                image=image_part(encoded_image, image_mime) if encoded_image else None,
                tools=tools,
                tool_executor=tool_executor,
                timestamp=_timestamp,
                moderation_input=stored_prompt if proactive and stored_prompt else prompt_str,
                trace=trace,
                inline_tools=inline_tools,
                skip_token=SKIP_REPLY if proactive else None,
            )
        except TimeoutError as e:
            print(f"{_debug_user_persona_pair} API request timed out. Error: {e}")
            if trace:
                trace.fail("timeout")
            return self._debug_response(
                _timestamp,
                f"{_debug_user_persona_pair} API request timed out. Please try again later.\n{e}"
            )
        except Exception as e:
            print(f"{_debug_user_persona_pair} Reply error:\n{e!r}")
            if trace:
                trace.fail("error")
            return self._debug_response(
                _timestamp,
                f"{_debug_user_persona_pair} Caught an exception:\n{e}"
            )

        if response._code != 200:
            # debug / error / rejected replies must never become part of the conversation
            return response

        interaction = ChatInteraction(
            msg_uid=_timestamp,
            user_uid=_user_dict.uid,
            persona_uid=_persona.uid,
            main_content=response.response_text,
            user_prompt=stored_prompt if stored_prompt is not None else prompt_str,
            user_internal_name=_user_dict.role_name,
            user_display_name=_user_dict.effective_name,
            participant_uids=list(participant_uids or []),
            origin=ORIGIN_PROACTIVE if proactive else None,
        )
        response.interaction = interaction
        if commit_session:
            self.commit_interaction(_persona.uid, interaction)
        if self.debug_mode:
            print(f"Current session memory for persona {persona_name}:")
            for idx, mem in enumerate(self.inspect_memory(_persona.uid)):
                print(f"{idx + 1:2d}. {mem.user_prompt} | {mem.main_content} | Memorized: {mem.is_memorized}")
        return response

    async def get_available_models(self, force_refresh: bool = False) -> list[str]:
        """Return a list of available models from the current LLM API."""
        if self.available_models and not force_refresh:
            return self.available_models  # Return cached models if available

        self.available_models = []  # Clear the cache
        _list = self.pool().clients[0].models.list()
        result = [model.id async for model in _list]
        self.available_models = result
        return result
