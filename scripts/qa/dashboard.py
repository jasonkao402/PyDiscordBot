"""Parent-side controller for the single persistent QA dashboard subprocess.

Spawns `scripts.qa.dashboard_proc` once in an empty temp working directory, listens directly on `dashboard_port`,
and synchronizes scenario switches (`switch`) and simulated time (`clock`) over stdin/stdout JSON lines.
Never swallows control errors and guarantees clean shutdown with no orphan processes or temp folders.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
import tempfile
import threading
from collections import deque
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTROL_TIMEOUT_S = 15.0


class DashboardError(RuntimeError):
    """Raised when the dashboard subprocess fails to start, switch, or sync clock."""


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    msg = f"不支援的 TOML 值型別：{type(value).__name__}"
    raise TypeError(msg)


def _toml_key(key: str) -> str:
    if key and all(c.isalnum() or c in "-_" for c in key):
        return key
    return json.dumps(key, ensure_ascii=False)


def dump_toml(data: dict[str, Any]) -> str:
    """Serialize a nested config dict (including `[[section.list]]` tables) into valid TOML."""
    lines: list[str] = []

    def emit_table(prefix: list[str], table: dict[str, Any]) -> None:
        scalars: list[tuple[str, Any]] = []
        subtables: list[tuple[str, dict[str, Any]]] = []
        array_tables: list[tuple[str, list[dict[str, Any]]]] = []
        for k, v in table.items():
            if isinstance(v, dict):
                subtables.append((k, v))
            elif isinstance(v, list) and v and all(isinstance(i, dict) for i in v):
                array_tables.append((k, v))
            else:
                scalars.append((k, v))
        if prefix and (scalars or not (subtables or array_tables)):
            lines.append(f"[{'.'.join(_toml_key(p) for p in prefix)}]")
        for k, v in scalars:
            lines.append(f"{_toml_key(k)} = {_toml_value(v)}")
        if scalars:
            lines.append("")
        for k, sub in subtables:
            emit_table([*prefix, k], sub)
        for k, items in array_tables:
            header = ".".join(_toml_key(p) for p in (*prefix, k))
            for item in items:
                lines.append(f"[[{header}]]")
                for ik, iv in item.items():
                    if not isinstance(iv, dict):
                        lines.append(f"{_toml_key(ik)} = {_toml_value(iv)}")
                lines.append("")

    emit_table([], data)
    return "\n".join(lines).rstrip() + "\n"


def _readline_with_timeout(stream: Any, timeout: float) -> str:
    result: list[str] = []
    error: list[BaseException] = []

    def _read() -> None:
        try:
            result.append(stream.readline())
        except BaseException as e:
            error.append(e)

    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    reader.join(timeout)
    if reader.is_alive():
        msg = f"儀表板子程序超過 {timeout:g} 秒沒有回應"
        raise DashboardError(msg)
    if error:
        msg = f"讀取儀表板子程序回應失敗：{error[0]}"
        raise DashboardError(msg) from error[0]
    return result[0] if result else ""


class DashboardController:
    """Manages one persistent dashboard subprocess across scenario switches."""

    def __init__(self, port: int = 8091, *, timeout: float = CONTROL_TIMEOUT_S) -> None:
        self.requested_port = port
        self.port: int = port
        self.timeout = timeout
        self._proc: subprocess.Popen[str] | None = None
        self._cwd: Path | None = None
        self._lock = threading.Lock()
        self._stderr_lines: deque[str] = deque(maxlen=50)
        self._ever_started: bool = False
        self.pid: int | None = None
        self.last_error: str = ""

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    @property
    def was_started(self) -> bool:
        return self._ever_started

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _start_stderr_drain(self, stream: Any) -> None:
        self._stderr_lines.clear()
        buf = self._stderr_lines

        def _drain() -> None:
            with contextlib.suppress(OSError, ValueError):
                for line in stream:
                    text = line.rstrip()
                    if text:
                        buf.append(text)

        threading.Thread(target=_drain, name="qa-dashboard-stderr", daemon=True).start()

    def _check_alive_locked(self) -> None:
        if self._ever_started and not self.running and not self.last_error:
            code = self._proc.poll() if self._proc is not None else None
            err_tail = self._drain_stderr()
            suffix = f"：{err_tail[-300:]}" if err_tail else ""
            self.last_error = f"儀表板子程序已意外中斷（結束碼 {code}）{suffix}"

    def status(self) -> dict[str, Any]:
        with self._lock:
            self._check_alive_locked()
            return {
                "running": self.running,
                "url": self.url if self.running else None,
                "port": self.port,
                "pid": self.pid if self.running else None,
                "error": self.last_error,
            }

    def ensure_started(self, db_path: Path, config_path: Path, sim_time: float) -> dict[str, Any]:
        with self._lock:
            if self.running:
                return self.status()
            self._cleanup_locked()
            self.last_error = ""
            self._cwd = Path(tempfile.mkdtemp(prefix="qa_dash_cwd_"))
            env = dict(os.environ)
            existing_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
            cmd = [
                sys.executable, "-m", "scripts.qa.dashboard_proc",
                "--port", str(self.requested_port),
                "--db", str(db_path),
                "--config", str(config_path),
                "--sim-time", str(sim_time),
            ]
            try:
                self._proc = subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true]
                    cmd, cwd=str(self._cwd), env=env,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, encoding="utf-8", bufsize=1,
                )
            except OSError as e:
                self.last_error = f"無法啟動儀表板子程序：{e}"
                self._cleanup_locked()
                raise DashboardError(self.last_error) from e

            if self._proc.stderr is not None:
                self._start_stderr_drain(self._proc.stderr)

            try:
                event = self._read_startup_event()
            except Exception as e:
                self.last_error = str(e)
                self._cleanup_locked()
                if isinstance(e, DashboardError):
                    raise
                raise DashboardError(self.last_error) from e
            self.pid = int(event["pid"])
            self.port = int(event["port"])
            self._ever_started = True
            self._stderr_lines.clear()  # drop startup messages so crash reports only show post-startup stderr
            return {
                "running": True,
                "url": self.url,
                "port": self.port,
                "pid": self.pid,
                "error": "",
            }

    def _read_startup_event(self) -> dict[str, Any]:
        if self._proc is None:
            msg = "儀表板子程序尚未啟動"
            raise DashboardError(msg)
        raw = _readline_with_timeout(self._proc.stdout, self.timeout)
        if not raw:
            err_text = self._drain_stderr()
            msg = f"儀表板子程序意外結束（結束碼 {self._proc.poll()}）：{err_text[:400]}"
            raise DashboardError(msg)
        event = json.loads(raw)
        if event.get("event") != "ready":
            raise DashboardError(str(event.get("error") or f"儀表板啟動失敗：{event}"))
        return event

    def switch(self, db_path: Path, config_path: Path, sim_time: float) -> dict[str, Any]:
        with self._lock:
            return self._send_locked({
                "cmd": "switch",
                "db": str(db_path),
                "config": str(config_path),
                "sim_time": sim_time,
            })

    def sync_clock(self, sim_time: float) -> dict[str, Any]:
        with self._lock:
            return self._send_locked({"cmd": "clock", "sim_time": sim_time})

    def close(self) -> None:
        with self._lock:
            self._ever_started = False
            self.last_error = ""
            self._cleanup_locked()

    def _send_locked(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.running or self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            self._check_alive_locked()
            msg = self.last_error or "儀表板子程序已中斷連線，無法同步狀態。"
            self.last_error = msg
            self._cleanup_locked()
            raise DashboardError(msg)
        try:
            reply = self._exchange_locked(payload)
        except Exception as e:
            self.last_error = str(e)
            self._cleanup_locked()
            if isinstance(e, DashboardError):
                raise
            raise DashboardError(self.last_error) from e
        if not reply.get("ok"):
            self.last_error = str(reply.get("error") or "儀表板控制指令失敗")
            raise DashboardError(self.last_error)
        self.last_error = ""
        return reply

    def _exchange_locked(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._proc is None or self._proc.stdin is None:
            msg = "儀表板子程序管線已關閉"
            raise DashboardError(msg)
        self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()
        raw = _readline_with_timeout(self._proc.stdout, self.timeout)
        if not raw:
            err_text = self._drain_stderr()
            msg = f"儀表板子程序沒有回應（結束碼 {self._proc.poll()}）：{err_text[:400]}"
            raise DashboardError(msg)
        return json.loads(raw)

    def _drain_stderr(self) -> str:
        return "\n".join(self._stderr_lines).strip()

    def _cleanup_locked(self) -> None:
        proc, self._proc = self._proc, None
        self.pid = None
        if proc is not None:
            try:
                if proc.poll() is None and proc.stdin is not None and not proc.stdin.closed:
                    with contextlib.suppress(OSError, ValueError):
                        proc.stdin.write(json.dumps({"cmd": "shutdown"}) + "\n")
                        proc.stdin.flush()
                if proc.stdin is not None:
                    with contextlib.suppress(OSError):
                        proc.stdin.close()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(OSError):
                        proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        with contextlib.suppress(OSError):
                            proc.kill()
                        with contextlib.suppress(Exception):
                            proc.wait(timeout=2.0)
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        with contextlib.suppress(OSError):
                            stream.close()
        cwd, self._cwd = self._cwd, None
        if cwd is not None:
            shutil.rmtree(cwd, ignore_errors=True)
