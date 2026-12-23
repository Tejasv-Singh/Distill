"""Fetching pages safely: static HTTP with validated redirects + DNS pinning, and a
guarded headless browser for JavaScript-rendered sites."""
from __future__ import annotations

import asyncio
import codecs
import contextlib
import html as htmllib
import os
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit

import httpx

from ..config import settings
from ..security import UnsafeURL, _ascii_host, count_words, join_url, resolve_public
from .guard import GuardProxy

_USING_PROXY = bool(os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY")
                    or os.getenv("https_proxy") or os.getenv("http_proxy"))

FRIENDLY = {
    "invalid_url": "That URL isn't valid.",
    "blocked_url": "That address can't be scraped.",
    "dns": "The website's address couldn't be found. Check the URL for typos.",
    "timeout": "The website took too long to respond.",
    "connection": "Couldn't connect to the website. It may be down.",
    "access_denied": "The website refused access (it may require a login).",
    "not_found": "The website says this page doesn't exist (404). If it opens in your browser, the site may be "
                 "hiding it from automated tools.",
    "rate_limited": "The website is rate-limiting requests. Try again in a few minutes.",
    "server_error": "The website returned a server error.",
    "bot_protection": "The website is protected by an anti-bot check (e.g. Cloudflare or a CAPTCHA). "
                      "Distill doesn't bypass these.",
    "too_large": "The page is larger than the size limit.",
    "off_site": "This link leads to another website, so it was skipped.",
    "not_html": "That URL isn't a web page.",
    "js_failed": "The page needed JavaScript and the browser couldn't render it.",
    "robots": "The site's robots.txt asks crawlers not to visit this page.",
    "empty": "The page loaded but had no readable content.",
}


class FetchError(Exception):
    def __init__(self, kind: str, detail: str = "", status: int | None = None):
        self.kind, self.detail, self.status = kind, detail, status
        msg = FRIENDLY.get(kind, "Fetching failed.")
        super().__init__(f"{msg} {detail}".strip())


@dataclass
class Page:
    url: str
    status: int
    html: str
    headers: dict = field(default_factory=dict)
    rendered: bool = False


# text that only appears on challenge pages
_CHALLENGE = re.compile(
    r"(<title>\s*(Just a moment|Attention Required! \| Cloudflare|Access denied|Robot Check|Are you a robot)|"
    r"cf-chl-|_cf_chl_opt|captcha-delivery|px-captcha|Please verify you are (a )?human|"
    r"Verify you are human|Checking (if the site connection is secure|your browser)|"
    r"Access to this page has been denied)", re.I)
# CAPTCHA widgets, which ordinary pages also use in contact and sign-up forms
_CAPTCHA = re.compile(r"(g-recaptcha|hcaptcha\.com/1/api|challenges\.cloudflare\.com/turnstile)", re.I)


def visible_words(html: str) -> int:
    body = re.sub(r"(?is)<(script|style|noscript|template)[^>]*>.*?</\1>", " ", html)
    return count_words(re.sub(r"(?s)<[^>]+>", " ", body))


def detect_bot_wall(status: int, headers: dict, html: str) -> bool:
    if headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    head = html[:20000]
    if not (_CHALLENGE.search(head) or _CAPTCHA.search(head)):
        return False
    # Error statuses with a challenge are a wall. A 200 is one only when the page holds nothing
    # else: normal pages embed reCAPTCHA in a form and mention these words in articles.
    return status in (401, 403, 429, 503) or (len(html) < 60000 and visible_words(html) < 60)


def looks_like_js_shell(html: str) -> bool:
    if not re.search(r"<script\b", html, re.I):
        return False                                       # just a short page
    words = visible_words(html)
    markers = ('id="root"', 'id="app"', "id='root'", "__NEXT_DATA__", "ng-version", "data-reactroot", 'id="__nuxt"')
    return words < 80 or (words < 250 and any(m in html for m in markers))


def _status_error(status: int) -> FetchError | None:
    if status in (401, 403):
        return FetchError("access_denied", f"(HTTP {status})", status)
    if status == 404 or status == 410:
        return FetchError("not_found", status=status)
    if status == 429:
        return FetchError("rate_limited", status=status)
    if status >= 500:
        return FetchError("server_error", f"(HTTP {status})", status)
    if status >= 400:
        return FetchError("connection", f"(HTTP {status})", status)
    return None


def _reason(e: Exception) -> str:
    """First line of an error, or its type when it has no message."""
    return (str(e).strip().splitlines() or [type(e).__name__])[0][:160]


async def _quietly(coro, seconds: float = 5) -> None:  # noqa: ANN001
    """Await a clean-up step that must neither fail nor hang (a page stuck in an endless script
    can block even closing its tab)."""
    with contextlib.suppress(Exception):
        await asyncio.wait_for(coro, seconds)


class Fetcher:
    """One per scrape job: owns an HTTP client and (lazily) a browser."""

    def __init__(self) -> None:
        self.client = httpx.AsyncClient(
            headers={"User-Agent": settings.user_agent,
                     "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.5",
                     "Accept-Language": "en;q=0.9,*;q=0.5"},
            follow_redirects=False,
            timeout=httpx.Timeout(settings.request_timeout, connect=min(10.0, settings.request_timeout)),
        )
        # httpx's timeout restarts with every byte received, so a server that drips data could hold
        # a job forever. This one covers the whole request, redirects included.
        self.deadline = settings.request_timeout * 3
        self._pw = None
        self._browser = None
        self._guard: GuardProxy | None = None
        self._lock = asyncio.Lock()
        self.browser_error: str | None = None

    async def close(self) -> None:
        await _quietly(self.client.aclose())
        await self._stop_browser()

    async def _stop_browser(self) -> None:
        if self._browser:
            await _quietly(self._browser.close(), 10)
        if self._pw:
            await _quietly(self._pw.stop(), 10)
        if self._guard:
            await _quietly(self._guard.close())
        self._browser = self._pw = self._guard = None

    # ------------------------------------------------------------ static HTTP
    async def _send(self, url: str, headers: dict, ext: dict, max_bytes: int) -> tuple[httpx.Response, bytes]:
        req = self.client.build_request("GET", url, headers=headers, extensions=ext)
        resp = await self.client.send(req, stream=True)
        try:
            chunks, size = [], 0
            if resp.status_code < 300 or resp.status_code >= 400:
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise FetchError("too_large", f"(limit {max_bytes // 1_000_000} MB)")
                    chunks.append(chunk)
            return resp, b"".join(chunks)
        finally:
            await resp.aclose()

    async def _one_request(self, url: str, max_bytes: int) -> tuple[httpx.Response, bytes]:
        """One hop, connecting to a pre-validated IP (DNS pinning) so the name can't
        be re-resolved to an internal address between the check and the connection."""
        ips = await resolve_public(url)
        if not ips or _USING_PROXY:
            return await self._send(url, {}, {}, max_bytes)
        p = urlsplit(url)
        host = _ascii_host(p.hostname)
        port = f":{p.port}" if p.port else ""
        headers = {"Host": (f"[{host}]" if ":" in host else host) + port}
        ext = {"sni_hostname": host} if p.scheme == "https" else {}
        last: httpx.HTTPError | None = None
        for ip in ips[:4]:      # like a browser: if one address doesn't answer, try the site's next one
            pinned = urlunsplit((p.scheme, (f"[{ip}]" if ":" in ip else ip) + port, p.path or "/", p.query, ""))
            try:
                return await self._send(pinned, headers, ext, max_bytes)
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                last = e
        raise last

    async def _follow(self, url: str, max_bytes: int) -> tuple[str, int, dict, bytes]:
        current = url
        for _ in range(settings.max_redirects + 1):
            try:
                resp, body = await self._one_request(current, max_bytes)
            except UnsafeURL as e:
                kind = "dns" if "resolve" in str(e) else "blocked_url"
                raise FetchError(kind, str(e) if kind == "blocked_url" else "") from e
            except httpx.TimeoutException as e:
                raise FetchError("timeout") from e
            except httpx.HTTPError as e:
                raise FetchError("connection", type(e).__name__) from e
            except (httpx.InvalidURL, UnicodeError) as e:
                raise FetchError("invalid_url") from e
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                target = join_url(current, resp.headers["location"])
                if target is None:
                    raise FetchError("connection", "(it redirected to an address that isn't valid)")
                current = target.split("#")[0]
                continue
            return current, resp.status_code, {k.lower(): v for k, v in resp.headers.items()}, body
        raise FetchError("connection", "(too many redirects)")

    async def get(self, url: str, max_bytes: int | None = None) -> tuple[str, int, dict, bytes]:
        """GET with manual redirect following; every hop is re-validated."""
        try:
            return await asyncio.wait_for(self._follow(url, max_bytes or settings.max_page_bytes), self.deadline)
        except asyncio.TimeoutError as e:
            raise FetchError("timeout") from e

    async def get_text(self, url: str, max_bytes: int = 2_000_000) -> tuple[int, str]:
        _, status, headers, body = await self.get(url, max_bytes)
        return status, decode_html(body, headers)

    async def _get_page(self, url: str) -> tuple[str, int, dict, bytes]:
        """get(), with one polite retry for the hiccups that usually pass within seconds."""
        try:
            final, status, headers, body = await self.get(url)
        except FetchError as e:
            if e.kind != "connection" or e.detail not in ("ReadError", "RemoteProtocolError"):
                raise
            await asyncio.sleep(1)
            return await self.get(url)
        if status in (429, 502, 503, 504) and not detect_bot_wall(status, headers, body[:60000].decode("utf-8", "replace")):
            wait = headers.get("retry-after", "2").strip()
            if wait.isdigit() and int(wait) <= 10:
                await asyncio.sleep(max(1, int(wait)))
                return await self.get(url)
        return final, status, headers, body

    async def fetch_static(self, url: str) -> Page:
        try:
            final, status, headers, body = await self._get_page(url)
        except FetchError as e:
            # like a browser: if https can't connect at all, try plain http once
            if e.kind != "connection" or not url.startswith("https://"):
                raise
            final, status, headers, body = await self.get("http://" + url[len("https://"):])
        ctype = headers.get("content-type", "").lower()
        html = decode_html(body, headers)
        if detect_bot_wall(status, headers, html):
            raise FetchError("bot_protection", status=status)
        err = _status_error(status)
        if err:
            raise err
        if ctype and not any(t in ctype for t in ("html", "xml", "text/plain")):
            raise FetchError("not_html", f"(content-type: {ctype.split(';')[0]})")
        return Page(final, status, html, headers)

    # ---------------------------------------------------------- headless browser
    async def _ensure_browser(self):
        async with self._lock:
            if self._browser and self._browser.is_connected():
                return self._browser
            if self._browser:            # it crashed: start a fresh one
                await self._stop_browser()
            if self.browser_error:
                raise FetchError("js_failed", self.browser_error)
            try:
                from playwright.async_api import async_playwright
            except ImportError:
                self.browser_error = "(Playwright is not installed)"
                raise FetchError("js_failed", self.browser_error) from None
            try:
                self._pw = await async_playwright().start()
            except Exception as e:  # noqa: BLE001  (e.g. `run.py --reload` on Windows can't start programs)
                self.browser_error = f"(the browser driver couldn't start: {_reason(e)})"
                raise FetchError("js_failed", self.browser_error) from e
            self._guard = GuardProxy()
            await self._guard.start()
            channels = [settings.browser_channel] if settings.browser_channel else [None, "chrome"]
            for ch in channels:
                try:
                    self._browser = await self._pw.chromium.launch(
                        headless=True, channel=ch,
                        # "<-loopback>" removes Chromium's habit of contacting localhost directly
                        proxy={"server": f"http://127.0.0.1:{self._guard.port}", "bypass": "<-loopback>"},
                        args=["--disable-dev-shm-usage", "--no-first-run", "--disable-extensions",
                              "--dns-prefetch-disable", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"])
                    return self._browser
                except Exception:  # noqa: BLE001  (not installed, or this channel isn't)
                    continue
            self.browser_error = "(no browser available; run `playwright install chromium`)"
            raise FetchError("js_failed", self.browser_error)

    async def _guard_route(self, route) -> None:  # noqa: ANN001
        """Skip what a scrape never needs and refuse unsafe addresses early. This is only the first
        check: the guard proxy sees every connection, including redirects and WebSockets."""
        req = route.request
        url = req.url
        with contextlib.suppress(Exception):       # the page may close while a request is in flight
            if url.startswith(("data:", "blob:")):
                return await route.continue_()
            if req.resource_type in ("media", "font", "websocket", "eventsource"):
                return await route.abort()
            try:
                await resolve_public(url)
            except UnsafeURL:
                return await route.abort("blockedbyclient")
            await route.continue_()

    async def new_guarded_page(self):
        browser = await self._ensure_browser()
        ctx = await browser.new_context(
            user_agent=settings.user_agent, viewport={"width": 1280, "height": 900},
            java_script_enabled=True, accept_downloads=False, service_workers="block")
        try:
            await ctx.route("**/*", self._guard_route)
            return ctx, await ctx.new_page()
        except BaseException:
            await _quietly(ctx.close())
            raise

    async def fetch_js(self, url: str, wait_for: str | None = None, scrolls: int = 0) -> Page:
        scrolls = max(0, min(scrolls, 30))
        limit = settings.request_timeout * (2 if wait_for else 1) + scrolls * 1.5 + 20
        try:
            ctx, page = await self.new_guarded_page()
        except FetchError:
            raise
        except Exception as e:  # noqa: BLE001  (the browser died while opening a tab)
            raise FetchError("js_failed", f"({_reason(e)})") from e
        try:
            return await asyncio.wait_for(self._render(page, url, wait_for, scrolls), limit)
        except asyncio.TimeoutError as e:      # e.g. a script that never stops
            raise FetchError("timeout") from e
        finally:
            await _quietly(ctx.close())

    async def _render(self, page, url: str, wait_for: str | None, scrolls: int) -> Page:  # noqa: ANN001
        try:
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=settings.request_timeout * 1000)
        except Exception as e:  # noqa: BLE001
            msg = _reason(e)
            blocked = self._guard.why_blocked(url) or (
                self._guard.blocked[-1][1] if self._guard.blocked and "TUNNEL" in msg else None)
            if blocked:
                raise FetchError("blocked_url", blocked) from e
            if "Timeout" in msg:
                raise FetchError("timeout") from e
            raise FetchError("js_failed", f"({msg})") from e
        with contextlib.suppress(Exception):   # some pages never go idle
            await page.wait_for_load_state("networkidle", timeout=6000)
        if wait_for:
            try:
                await page.wait_for_selector(wait_for, timeout=settings.request_timeout * 1000)
            except Exception as e:  # noqa: BLE001
                raise FetchError("js_failed", f"(selector '{wait_for}' never appeared)") from e
        for _ in range(scrolls):
            await page.mouse.wheel(0, 20000)
            await page.wait_for_timeout(900)
        # the final URL (after in-browser redirects) must also be public
        if not page.url.startswith(("http://", "https://")):
            raise FetchError("connection", "(the browser couldn't open it)")
        try:
            await resolve_public(page.url)
        except UnsafeURL as e:
            raise FetchError("blocked_url", str(e)) from e
        try:
            html = await asyncio.wait_for(page.content(), 8)
        except asyncio.TimeoutError as e:
            raise FetchError("js_failed", "(a script on the page never finishes)") from e
        except Exception:  # noqa: BLE001  (the page was navigating at that moment)
            await page.wait_for_timeout(1500)
            try:
                html = await page.content()
            except Exception as e:  # noqa: BLE001
                raise FetchError("js_failed", f"({_reason(e)})") from e
        if len(html) > settings.max_page_bytes:
            raise FetchError("too_large", f"(limit {settings.max_page_bytes // 1_000_000} MB)")
        html = html.encode("utf-8", "replace").decode()      # scripts shorten texts in the middle of an emoji
        status = resp.status if resp else 200
        headers = {k.lower(): v for k, v in (resp.headers if resp else {}).items()}
        if detect_bot_wall(status, headers, html):
            raise FetchError("bot_protection", status=status)
        err = _status_error(status)
        if err:
            raise err
        return Page(page.url, status, html, headers, rendered=True)

    async def screenshot_html(self, html: str, base_url: str) -> bytes:
        """Screenshot already-fetched HTML (used for the project preview). Returns PNG bytes;
        nothing is written to disk."""
        ctx, page = await self.new_guarded_page()
        try:
            await page.set_content(_with_base(html, base_url), wait_until="domcontentloaded", timeout=15000)
            await page.wait_for_timeout(500)
            return await page.screenshot(full_page=False, type="png")
        finally:
            await _quietly(ctx.close())

    async def fetch(self, url: str, mode: str = "auto", wait_for: str | None = None,
                    scrolls: int = 0) -> Page:
        if mode == "js":
            # follow + validate redirects on the static side first, then render the final URL,
            # so the browser never follows a redirect chain we haven't checked
            final, *_ = await self.get(url)
            return await self.fetch_js(final, wait_for, scrolls)
        page = await self.fetch_static(url)
        if mode != "auto" or not (looks_like_js_shell(page.html) or wait_for or scrolls):
            return page
        if not settings.js_rendering:
            if visible_words(page.html) < 80:
                page.headers["x-distill-js-error"] = ("This page seems to build its content with JavaScript, and browser "
                                                      "rendering is off here, so parts of it may be missing.")
            return page
        try:
            rendered = await self.fetch_js(page.url, wait_for, scrolls)
        except FetchError as e:
            if e.kind in ("bot_protection", "blocked_url"):
                raise
            page.headers["x-distill-js-error"] = f"JavaScript rendering failed, used static HTML instead: {e}"
            return page
        # short static pages also look like shells; keep whichever version says more
        return rendered if visible_words(rendered.html) >= visible_words(page.html) else page


# ------------------------------------------------------------------- text decoding
# Web pages use these labels loosely: browsers read each one as the wider encoding on the right
# (WHATWG Encoding Standard), and pages rely on it (“smart quotes” in "iso-8859-1", for example).
_WIDER = {"iso8859-1": "cp1252", "latin-1": "cp1252", "ascii": "cp1252", "iso8859-9": "cp1254",
          "iso8859-11": "cp874", "tis-620": "cp874", "gb2312": "gb18030", "gbk": "gb18030",
          "shift_jis": "cp932", "euc_kr": "cp949", "big5": "big5hkscs"}


def _codec(label: str | None) -> str | None:
    """Python codec for a charset label, or None when the label means nothing."""
    try:
        name = codecs.lookup((label or "").strip().lower().replace("x-sjis", "shift_jis").replace("x-gbk", "gbk")).name
        "".encode(name)          # rejects non-text codecs such as "hex" and "zip"
    except (LookupError, ValueError, TypeError, UnicodeError):
        return None
    return _WIDER.get(name, name)


def _is_utf8(body: bytes) -> bool:
    try:
        body.decode("utf-8")
        return True
    except UnicodeDecodeError as e:
        return e.start >= len(body) - 3 and e.reason == "unexpected end of data"


def decode_html(body: bytes, headers: dict) -> str:
    """Bytes to text the way browsers do it: byte-order mark, then the HTTP charset, then
    <meta charset>, then a guess. Never raises, whatever the page claims."""
    for bom, enc in ((codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be")):
        if body.startswith(bom):
            return body[len(bom):].decode(enc, errors="replace")
    enc = _codec(_charset(headers))
    if not enc:
        enc = _codec(_sniff_charset(body))
        if enc and enc.startswith(("utf-16", "utf-32")):
            enc = "utf-8"      # a <meta> readable as ASCII can't be in a UTF-16 page
    if enc == "cp1252" and not body.isascii() and _is_utf8(body):
        enc = "utf-8"          # servers that label everything latin-1; valid UTF-8 is never an accident
    if not enc:
        enc = "utf-8" if _is_utf8(body) else _guess_charset(body)
    return body.decode(enc, errors="replace")


def _guess_charset(body: bytes) -> str:
    try:
        from charset_normalizer import from_bytes  # installed with trafilatura
        best = from_bytes(body[:60000]).best()
        return _codec(best.encoding if best else None) or "cp1252"
    except Exception:  # noqa: BLE001  (a guess must never fail a page)
        return "cp1252"


def _charset(headers: dict) -> str | None:
    m = re.search(r"charset=([\w-]+)", headers.get("content-type", ""), re.I)
    return m.group(1) if m else None


def _sniff_charset(body: bytes) -> str | None:
    m = (re.search(rb'<meta[^>]+charset\s*=\s*["\']?\s*([\w-]+)', body[:4096], re.I)
         or re.match(rb'\s*<\?xml[^>]+encoding\s*=\s*["\']([\w-]+)', body[:200], re.I))
    return m.group(1).decode("ascii", "ignore") if m else None


def _with_base(html: str, base_url: str) -> str:
    base = f'<base href="{htmllib.escape(base_url)}">'
    if re.search(r"<head[^>]*>", html, re.I):
        return re.sub(r"(<head[^>]*>)", r"\1" + base.replace("\\", "\\\\"), html, count=1, flags=re.I)
    return base + html
