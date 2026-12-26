"""Single persistent dashboard subprocess controlled over stdin/stdout JSON lines.

Listens directly on `127.0.0.1:<port>` (no reverse proxy, no restart on scenario switch).
Stdout is reserved exclusively for JSON-line protocol replies; all normal prints are redirected to stderr.
Exits automatically when stdin reaches EOF (even if the parent process is killed).
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import signal
import socket
import sys
import threading
from pathlib import Path
from typing import Any, TextIO


def _emit(out: TextIO, payload: dict[str, Any]) -> None:
    out.write(json.dumps(payload, ensure_ascii=False) + "\n")
    out.flush()


def _bind_socket(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("127.0.0.1", port))
        sock.listen(128)
        sock.setblocking(False)
    except OSError:
        sock.close()
        raise
    return sock


def _start_stdin_reader(loop: asyncio.AbstractEventLoop, queue: asyncio.Queue[str | None]) -> None:
    def _read() -> None:
        try:
            for line in sys.stdin:
                loop.call_soon_threadsafe(queue.put_nowait, line)
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    threading.Thread(target=_read, name="qa-dashboard-stdin", daemon=True).start()


async def _serve(args: argparse.Namespace, proto_out: TextIO) -> int:
    import uvicorn  # ruff: ignore[import-outside-top-level]

    import config_loader  # ruff: ignore[import-outside-top-level]
    from helper_func.moderation import PendingMessageManager  # ruff: ignore[import-outside-top-level]
    from helper_func.turn_trace import TraceRecorder  # ruff: ignore[import-outside-top-level]
    from scripts.qa.clock import Clock  # ruff: ignore[import-outside-top-level]
    from webui.app import create_app  # ruff: ignore[import-outside-top-level]
    from webui.runtime import LOCAL_HOSTS, WebRuntime  # ruff: ignore[import-outside-top-level]
    from webui.store import MemoryStore  # ruff: ignore[import-outside-top-level]

    config_loader.TOML_PATH = Path(args.config)
    config_loader.load_toml()

    clock = Clock()
    clock.set_epoch(args.sim_time)

    try:
        sock = _bind_socket(args.port)
    except OSError as e:
        _emit(proto_out, {"event": "error", "error": f"儀表板連接埠 {args.port} 無法啟用：{e}"})
        return 1

    actual_port = int(sock.getsockname()[1])
    with clock.installed():
        runtime_holder: dict[str, WebRuntime] = {}
        state_holder: dict[str, MemoryStore] = {}

        def _open_store(db_path: str) -> MemoryStore:
            return MemoryStore(
                db_path=db_path,
                bot_status_getter=lambda: runtime_holder["rt"].bot_status if "rt" in runtime_holder else {},
            )

        try:
            state_holder["store"] = _open_store(args.db)
        except Exception as e:
            sock.close()
            _emit(proto_out, {"event": "error", "error": f"儀表板開啟資料庫失敗：{e}"})
            return 1

        pending = PendingMessageManager()
        pending.window = 0
        trace_limit = int(config_loader.cfg("webui", "trace_limit", 200))
        runtime = WebRuntime(
            pending=pending,
            get_state=lambda: state_holder.get("store"),
            allowed_hosts=LOCAL_HOSTS,
            traces=TraceRecorder(limit=trace_limit),
            milestones_db="",
        )
        runtime_holder["rt"] = runtime

        app = create_app(runtime)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=actual_port, log_level="warning"))
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        server_task = asyncio.create_task(server.serve(sockets=[sock]))

        while not server.started:
            if server_task.done():
                exc = server_task.exception() if not server_task.cancelled() else None
                state_holder["store"].close()
                sock.close()
                _emit(proto_out, {"event": "error", "error": f"儀表板伺服器啟動失敗：{exc or '已中止'}"})
                return 1
            await asyncio.sleep(0.02)

        _emit(proto_out, {
            "event": "ready",
            "pid": os.getpid(),
            "port": actual_port,
            "now": clock.now().isoformat(timespec="seconds"),
        })

        def _handle_command(msg: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
            cmd = msg.get("cmd")
            if cmd == "shutdown":
                return True, {"ok": True}
            if cmd == "switch":
                old_store = state_holder.get("store")
                config_loader.TOML_PATH = Path(msg["config"])
                config_loader.load_toml()
                new_store = _open_store(msg["db"])
                state_holder["store"] = new_store
                if old_store is not None:
                    old_store.close()
                fresh_traces = TraceRecorder(limit=int(config_loader.cfg("webui", "trace_limit", 200)))
                fresh_traces.on_change = runtime.hub.on_trace_change
                runtime.traces = fresh_traces
                runtime.hub.traces = fresh_traces
                runtime.bot_status = {}
                runtime.bot_last_seen = None
                clock.set_epoch(float(msg["sim_time"]))
                return False, {
                    "ok": True,
                    "pid": os.getpid(),
                    "now": clock.now().isoformat(timespec="seconds"),
                }
            if cmd == "clock":
                clock.set_epoch(float(msg["sim_time"]))
                return False, {
                    "ok": True,
                    "now": clock.now().isoformat(timespec="seconds"),
                }
            return False, {"ok": False, "error": f"未知的控制指令：{cmd!r}"}

        queue: asyncio.Queue[str | None] = asyncio.Queue()
        _start_stdin_reader(asyncio.get_running_loop(), queue)

        try:
            while True:
                raw = await queue.get()
                if raw is None:
                    break
                line = raw.strip()
                if not line:
                    continue
                try:
                    should_stop, reply = _handle_command(json.loads(line))
                except Exception as e:
                    _emit(proto_out, {"ok": False, "error": f"{type(e).__name__}: {e}"})
                    continue
                _emit(proto_out, reply)
                if should_stop:
                    break
        finally:
            server.should_exit = True
            with contextlib.suppress(Exception):
                await asyncio.wait_for(server_task, timeout=5.0)
            if not server_task.done():
                server_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await server_task
            if "store" in state_holder:
                with contextlib.suppress(Exception):
                    state_holder["store"].close()
            with contextlib.suppress(OSError):
                sock.close()
    return 0


def main() -> None:
    proto_out = sys.stdout
    sys.stdout = sys.stderr

    parser = argparse.ArgumentParser(description="QA persistent dashboard subprocess")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--sim-time", type=float, required=True)
    args = parser.parse_args()

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    code = 0
    with contextlib.suppress(KeyboardInterrupt):
        code = asyncio.run(_serve(args, proto_out))
    raise SystemExit(code)


if __name__ == "__main__":
    main()
