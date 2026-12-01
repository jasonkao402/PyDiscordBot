"""The health strip: today's requests per model vs [usage.daily_limits], billing-aware cost, recent cache hit rate."""
from __future__ import annotations

import time

from fastapi import APIRouter

from config_loader import cfg
from helper_func.llm_agent_API import model_billing, provider_billing
from webui.deps import RuntimeDep, StateDep

router = APIRouter(prefix="/api")


@router.get("/health")
async def health(state: StateDep, runtime: RuntimeDep) -> dict:
    """Same sources as /usage (ChatContextManager.usage_report): the llm_usage rows of today's quota day.

    `cost` is null for request-billed models (a quota of requests: the count is what matters). "mixed" (providers
    with different billing serve the model id) and "unknown" (no `billing` in config) keep both numbers.
    """
    day = state.usage_day()
    limits: dict = cfg("usage", "daily_limits", {}) or {}
    billing = model_billing()
    # /selectmodel can switch the chat model to an id config.toml doesn't name: it bills like its provider
    billing.setdefault(state.llm_api.main_model, provider_billing(state.llm_api.main_provider))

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
