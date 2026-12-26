"""One simulated time for everything in the console's process (and its dashboard subprocess).

The bot reads time in two ways: `datetime.now()` / `time_ns()` (stored timestamps, quiet hours, prompts) and the event
loop's clock (Mailbox timers). `Clock` shifts both by the same amount, so production code runs unchanged:

* `SimLoop.time()` adds the skipped seconds, so timers that became due fire on the next loop iteration;
* `Clock.installed()` swaps the names `datetime` and `time_ns` inside the bot/webui modules, and puts them back.

Turn traces keep the real time: they measure how long a request took.
"""
from __future__ import annotations

import asyncio
import contextlib
import sys
import time
from datetime import datetime, tzinfo
from typing import TYPE_CHECKING, Any

from persona_db.helper_func import TWTZ

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable, Generator

PACKAGES = ("helper_func", "persona_db", "cog", "webui")


class Clock:
    def __init__(self) -> None:
        self.skipped = 0.0  # seconds fast-forwarded; moves the event loop too
        self._start_shift = 0.0  # from the real time to the scenario's start; wall clock only

    def start_at(self, moment: datetime) -> None:
        self._start_shift = moment.timestamp() - time.time() - self.skipped

    def set_epoch(self, epoch: float) -> None:
        """Align wall-clock simulated time to an exact Unix timestamp (used by the dashboard subprocess)."""
        self._start_shift = epoch - time.time() - self.skipped

    def skip(self, seconds: float) -> None:
        if seconds < 0:
            msg = "time only moves forward"
            raise ValueError(msg)
        self.skipped += seconds

    def time(self) -> float:
        return time.time() + self._start_shift + self.skipped

    def time_ns(self) -> int:
        return time.time_ns() + int((self._start_shift + self.skipped) * 1e9)

    def now(self, tz: tzinfo | None = TWTZ) -> datetime:
        return datetime.fromtimestamp(self.time(), tz)

    @contextlib.contextmanager
    def installed(self, packages: tuple[str, ...] = PACKAGES) -> Generator[None]:
        """Every loaded bot/webui module sees this clock until the block ends."""
        clock = self

        class _Meta(type):
            def __instancecheck__(cls, obj: object) -> bool:
                return isinstance(obj, datetime)

        class SimDatetime(datetime, metaclass=_Meta):
            @classmethod
            def now(cls, tz: tzinfo | None = None) -> datetime:
                return clock.now(tz)

        swaps: dict[str, tuple[Any, Any]] = {"datetime": (datetime, SimDatetime), "time_ns": (time.time_ns, clock.time_ns)}
        changed: list[tuple[dict[str, Any], str, Any]] = []
        for name, module in list(sys.modules.items()):
            if name.split(".", 1)[0] not in packages:
                continue
            names = vars(module)
            for attribute, (real, simulated) in swaps.items():
                if names.get(attribute) is real:
                    names[attribute] = simulated
                    changed.append((names, attribute, real))
        try:
            yield
        finally:
            for names, attribute, real in changed:
                names[attribute] = real


class SimLoop(asyncio.SelectorEventLoop):
    """An event loop whose clock can jump ahead and whose DNS lookups can be intercepted."""

    def __init__(self, clock: Clock) -> None:
        self._sim_clock = clock
        self.dns_resolver: Callable[[str, int], list[tuple[Any, ...]]] | None = None
        super().__init__()

    def time(self) -> float:
        return super().time() + self._sim_clock.skipped

    async def getaddrinfo(  # type: ignore[override]
        self, host: bytes | str | None, port: bytes | str | int | None, *, family: int = 0,
        type: int = 0,  # ruff: ignore[builtin-argument-shadowing]
        proto: int = 0, flags: int = 0,
    ) -> list[tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple[str, int] | tuple[str, int, int, int]]]:
        if self.dns_resolver is not None:
            host_str = host.decode() if isinstance(host, bytes) else str(host or "")
            port_int = int(port) if port is not None else 0
            return self.dns_resolver(host_str, port_int)  # type: ignore[return-value]
        return await super().getaddrinfo(host, port, family=family, type=type, proto=proto, flags=flags)
