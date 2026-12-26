"""Lightweight outbound protection: fake DNS + httpx interception (no irreversible sys.addaudithook).

* Scenarios register fake HTTP responses with `guard.add(url, body=..., status=200, headers=...)` and optional
  `guard.add_dns(host, ip)` (for SSRF tests).
* Real DNS is never queried on the world's `SimLoop`: IP literals and `localhost` resolve directly (preserving
  `assert_public_url` SSRF checks), registered overrides return their configured IP, and other hostnames resolve to
  a synthetic public IP (`93.184.216.34`) so requests reach the `httpx` guard and are logged with their full URL.
* Any non-loopback `httpx` request without a registered fake response is rejected with `httpx.ConnectError` and
  recorded in `guard.log`. Loopback requests to allowed ports (e.g. the local QA dashboard bridge) pass through.
"""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import socket
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from scripts.qa.clock import SimLoop

PUBLIC_SYNTHETIC_IP = "93.184.216.34"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


@dataclass(frozen=True)
class FakeResponse:
    body: bytes
    status: int = 200
    headers: dict[str, str] | None = None


def _addrinfo(ip: str, port: int) -> list[tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple[Any, ...]]]:
    addr = ipaddress.ip_address(ip)
    if addr.version == 6:
        return [(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port, 0, 0))]
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))]


class OutboundGuard:
    """Scoped fake DNS + httpx interceptor bound to one `SimLoop`."""

    def __init__(self, loop: SimLoop, *, allowed_loopback_ports: set[int] | None = None) -> None:
        self.loop = loop
        self.allowed_loopback_ports: set[int] = set(allowed_loopback_ports or ())
        self._routes: dict[str, FakeResponse | Callable[[httpx.Request], httpx.Response]] = {}
        self._dns: dict[str, str | None] = {}
        self.log: list[dict[str, Any]] = []

    def add(
        self,
        url: str,
        body: str | bytes = b"",
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        handler: Callable[[httpx.Request], httpx.Response] | None = None,
    ) -> None:
        """Register a fake HTTP response for `url`."""
        if handler is not None:
            self._routes[url] = handler
            return
        raw = body.encode("utf-8") if isinstance(body, str) else body
        self._routes[url] = FakeResponse(raw, status=status, headers=dict(headers or {}))

    def add_dns(self, host: str, ip: str | None) -> None:
        """Override fake DNS for `host` (e.g. map to a private IP to test SSRF, or None to simulate NXDOMAIN)."""
        self._dns[host.lower()] = ip

    def clear_routes(self) -> None:
        self._routes.clear()
        self._dns.clear()
        self.log.clear()

    def resolve(self, host: str, port: int) -> list[tuple[Any, ...]]:
        """Fake DNS resolver for `SimLoop.getaddrinfo`. Never hits real DNS."""
        lower = host.strip().lower()
        if not lower:
            raise socket.gaierror(socket.EAI_NONAME, "empty host")
        if lower in self._dns:
            mapped = self._dns[lower]
            if mapped is None:
                raise socket.gaierror(socket.EAI_NONAME, f"fake NXDOMAIN: {host}")
            return _addrinfo(mapped, port)
        try:
            ipaddress.ip_address(lower)
        except ValueError:
            pass
        else:
            return _addrinfo(lower, port)
        if lower == "localhost":
            return _addrinfo("127.0.0.1", port)
        return _addrinfo(PUBLIC_SYNTHETIC_IP, port)

    def _is_allowed_loopback(self, url: httpx.URL) -> bool:
        host = (url.host or "").lower()
        port = url.port or (443 if url.scheme == "https" else 80)
        return host in LOOPBACK_HOSTS and port in self.allowed_loopback_ports

    def _record(self, request: httpx.Request, *, allowed: bool, status: int | str, reason: str = "") -> None:
        entry: dict[str, Any] = {
            "url": str(request.url),
            "method": request.method,
            "allowed": allowed,
            "status": status,
        }
        if reason:
            entry["reason"] = reason
        self.log.append(entry)

    @contextlib.contextmanager
    def installed(self) -> Generator[OutboundGuard]:
        """Install fake DNS on `self.loop` and intercept `httpx` requests made on `self.loop`."""
        guard = self
        prev_dns = self.loop.dns_resolver
        self.loop.dns_resolver = self.resolve
        original_handle = httpx.AsyncHTTPTransport.handle_async_request

        async def guarded_handle(transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is not guard.loop:
                return await original_handle(transport, request)

            if guard._is_allowed_loopback(request.url):
                return await original_handle(transport, request)

            url_str = str(request.url)
            route = guard._routes.get(url_str)
            if route is not None:
                if callable(route):
                    response = route(request)
                else:
                    response = httpx.Response(
                        status_code=route.status,
                        headers=route.headers,
                        content=route.body,
                        request=request,
                    )
                guard._record(request, allowed=True, status=response.status_code)
                return response

            reason = "未註冊的外部網址（已由 QA 測試台拒絕）"
            guard._record(request, allowed=False, status="blocked", reason=reason)
            msg = f"QA 測試台拒絕外部連線：{url_str}"
            raise httpx.ConnectError(msg, request=request)

        httpx.AsyncHTTPTransport.handle_async_request = guarded_handle  # type: ignore[method-assign]
        try:
            yield self
        finally:
            httpx.AsyncHTTPTransport.handle_async_request = original_handle  # type: ignore[method-assign]
            self.loop.dns_resolver = prev_dns
