"""The only way out for the headless browser: a small forward proxy on localhost that checks
every connection.

Intercepting requests inside the browser isn't enough. Playwright's route handler never sees the
target of a redirect or a WebSocket, so a public page could bounce the browser to an internal
address. Chromium is therefore started with this proxy as its only network path (including for
localhost, which it would normally contact directly). For each connection the proxy resolves the
host, refuses private addresses, and connects to the address it checked, so a name can't resolve
to something else a moment later (DNS rebinding)."""
from __future__ import annotations

import asyncio
import contextlib
import os
import urllib.request
from collections import deque
from urllib.parse import urlsplit

from ..security import UnsafeURL, resolve_public

_CONNECT_TIMEOUT = 10
_IDLE_TIMEOUT = 60
_MAX_HEAD = 256 * 1024
_HOP_HEADERS = {b"connection", b"proxy-connection", b"keep-alive", b"proxy-authorization"}


def _upstream_proxy(scheme: str, host: str) -> tuple[str, int] | None:
    """The machine's own HTTP proxy (company networks), if one is configured for this host."""
    if not any(os.getenv(v) for v in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")):
        return None
    url = urllib.request.getproxies().get(scheme)
    if not url or urllib.request.proxy_bypass(host):
        return None
    p = urlsplit(url if "://" in url else "http://" + url)
    return (p.hostname, p.port or 80) if p.hostname else None


async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
    with contextlib.suppress(OSError, asyncio.TimeoutError):
        while data := await asyncio.wait_for(src.read(65536), _IDLE_TIMEOUT):
            dst.write(data)
            await dst.drain()


def _rewrite_head(head: bytes, first_line: bytes | None = None) -> bytes:
    """Same head with 'Connection: close': one request per connection, so a second request for
    another host can't travel over a connection that was checked for the first."""
    lines = head.rstrip(b"\r\n").split(b"\r\n")
    kept = [ln for ln in lines[1:] if ln.split(b":", 1)[0].strip().lower() not in _HOP_HEADERS]
    return b"\r\n".join([first_line or lines[0], *kept, b"Connection: close"]) + b"\r\n\r\n"


class GuardProxy:
    def __init__(self) -> None:
        self._server: asyncio.AbstractServer | None = None
        self._clients: set[asyncio.Task] = set()
        self.port = 0
        self.blocked: deque[tuple[str, str]] = deque(maxlen=100)      # (host, reason)

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0, limit=_MAX_HEAD)
        self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        if self._server:
            self._server.close()
        for t in list(self._clients):
            t.cancel()
        await asyncio.gather(*self._clients, return_exceptions=True)

    def why_blocked(self, url: str) -> str | None:
        host = (urlsplit(url).hostname or "").lower()
        return next((why for h, why in reversed(self.blocked) if h == host), None)

    # ---------------------------------------------------------------- one client connection
    async def _accept(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._clients.add(task)
        try:
            await self._serve(r, w)
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
            pass   # the browser or the site hung up; the browser reports that itself
        finally:
            self._clients.discard(task)
            with contextlib.suppress(Exception):
                w.close()

    async def _serve(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 30)
        method, target, version = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ", 2)
        tunnel = method == "CONNECT"                         # https and WebSockets
        url = f"https://{target}" if tunnel else target      # plain http: "GET http://host/path"
        try:
            ips = await resolve_public(url)
        except UnsafeURL as e:
            self.blocked.append(((urlsplit(url).hostname or "").lower(), str(e)))
            w.write(b"HTTP/1.1 403 Blocked by Distill\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await w.drain()
            return
        p = urlsplit(url)
        port = p.port or (443 if tunnel else 80)
        upstream = _upstream_proxy("https" if tunnel else "http", p.hostname)
        try:
            ur, uw = await self._connect([upstream[0]] if upstream else (ips or [p.hostname]),
                                         upstream[1] if upstream else port)
        except OSError:
            w.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await w.drain()
            return
        try:
            if tunnel:
                if upstream:
                    uw.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode("latin-1"))
                    await uw.drain()
                    w.write(await asyncio.wait_for(ur.readuntil(b"\r\n\r\n"), 30))
                else:
                    w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:
                path = (p.path or "/") + (f"?{p.query}" if p.query else "")
                uw.write(_rewrite_head(head, f"{method} {url if upstream else path} {version}".encode("latin-1")))
            await w.drain()
            await uw.drain()
            up = asyncio.create_task(_pipe(r, uw))           # request body / tunnel, browser -> site
            try:
                if not tunnel:
                    w.write(_rewrite_head(await asyncio.wait_for(ur.readuntil(b"\r\n\r\n"), _IDLE_TIMEOUT)))
                await _pipe(ur, w)
            finally:
                up.cancel()
        finally:
            with contextlib.suppress(Exception):
                uw.close()

    @staticmethod
    async def _connect(hosts: list[str], port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        last: Exception = OSError("no address")
        for host in hosts[:4]:
            try:
                return await asyncio.wait_for(asyncio.open_connection(host, port, limit=_MAX_HEAD), _CONNECT_TIMEOUT)
            except (OSError, asyncio.TimeoutError) as e:
                last = e
        raise OSError(str(last))
