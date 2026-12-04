"""The health strip: today's requests per model vs [usage.daily_limits], billing-aware cost, recent cache hit rate."""
from __future__ import annotations

import time

from fastapi import APIRouter

from config_loader import cfg
from webui.deps import RuntimeDep, StateDep
from webui.store import billing_by_model, billing_for_provider

router = APIRouter(prefix="/api")


def _active_route(state: object, runtime: object) -> tuple[str, str]:
    bot_status = getattr(runtime, "bot_status", None) or {}
    if bot_status.get("main_model"):
        return str(bot_status.get("main_provider") or ""), str(bot_status["main_model"])
    llm_api = getattr(state, "llm_api", None)
    if llm_api is not None:
        return str(llm_api.main_provider), str(llm_api.main_model)
    route_fn = getattr(state, "active_model_route", None)
    return route_fn() if callable(route_fn) else ("", "")


@router.get("/health")
async def health(state: StateDep, runtime: RuntimeDep) -> dict:
    """Same sources as /usage (ChatContextManager.usage_report): the llm_usage rows of today's quota day.

    `cost` is null for request-billed models (a quota of requests: the count is what matters). "mixed" (providers
    with different billing serve the model id) and "unknown" (no `billing` in config) keep both numbers.
    """
    day = state.usage_day()
    limits: dict = cfg("usage", "daily_limits", {}) or {}
    billing = billing_by_model()
    # /selectmodel can switch the chat model to an id config.toml doesn't name: it bills like its provider
    main_provider, main_model = _active_route(state, runtime)
    if main_model:
        billing.setdefault(main_model, billing_for_provider(main_provider))

    totals: dict[str, dict] = {}
    for row in state.db.list_llm_usage(day):
        t = totals.setdefault(row.model, {"requests": 0, "errors": 0, "cost": 0.0, "prompt": 0, "cached": 0})
        t["requests"] += row.requests
        t["errors"] += row.errors
        t["cost"] += row.cost
        t["prompt"] += row.prompt_tokens
        t["cached"] += row.cached_tokens
    for model in limits:  # a quota with no request yet today is still worth seeing
        totals.setdefault(model, {"requests": 0, "errors": 0, "cost": 0.0, "prompt": 0, "cached": 0})

    models = []
    for model, t in sorted(totals.items(), key=lambda item: -item[1]["requests"]):
        mode = billing.get(model, "unknown")
        models.append({
            "model": model,
            "billing": mode,
            "requests": t["requests"],
            "errors": t["errors"],
            "limit": limits.get(model),
            "cost": None if mode == "request" else round(t["cost"], 6),
            "cache_hit": t["cached"] / t["prompt"] if t["prompt"] else None,
        })
    return {
        "ready": True,
        "uptime_s": time.time() - runtime.started_at,
        "day": day,
        "tz_offset_hours": float(cfg("usage", "tz_offset_hours", 8)),
        "chat_cache_hit_1h": runtime.traces.chat_cache_hit(3600),
        "models": models,
    }
