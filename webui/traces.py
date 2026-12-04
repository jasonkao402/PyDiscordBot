"""Turn traces: the finished chat turns kept since boot (helper_func/turn_trace.py). New ones are also pushed on /ws."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, status

from webui.deps import RuntimeDep

router = APIRouter(prefix="/api/traces")


# The recorder exists before the chat state, so these work (empty) while the bot is still starting.
@router.get("")
async def list_traces(runtime: RuntimeDep) -> dict:
    """Headers of the finished turns, newest first, plus the turns still running."""
    return {"traces": runtime.traces.headers(), "inflight": runtime.traces.in_flight(), "limit": runtime.traces.limit}


@router.get("/{trace_id}")
async def trace_detail(trace_id: str, runtime: RuntimeDep) -> dict:
    detail = runtime.traces.get_detail(trace_id)
    if detail is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            detail=f"no trace {trace_id}: only the last {runtime.traces.limit} turns since boot are kept")
    return detail
