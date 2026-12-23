"""URL validation, SSRF protection, rate limiting, and untrusted-text helpers."""
from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import time
from collections import defaultdict, deque
from urllib.parse import urljoin, urlsplit, urlunsplit

from .config import settings

MAX_URL_LEN = 2048
_ALLOWED_SCHEMES = {"http", "https"}


class UnsafeURL(ValueError):
    """The URL is malformed, uses a blocked scheme, or points at an internal address."""


def normalize_url(raw: str) -> str:
    """Validate and normalise a user-supplied URL. Adds https:// if no scheme was given."""
    raw = (raw or "").strip()
    if not raw:
        raise UnsafeURL("Enter a URL.")
    if len(raw) > MAX_URL_LEN:
        raise UnsafeURL("URL is too long.")
    if re.search(r"[\s\x00-\x1f]", raw):
        raise UnsafeURL("URL contains spaces or control characters.")
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
    except ValueError as e:
        raise UnsafeURL("That URL isn't valid.") from e
    if parts.scheme.lower() not in _ALLOWED_SCHEMES:
        raise UnsafeURL(f"Only http and https URLs are supported (got '{parts.scheme}').")
    if not parts.hostname:
        raise UnsafeURL("URL has no host name.")
    if parts.username or parts.password:
        raise UnsafeURL("URLs with embedded credentials are not allowed.")
    host = parts.hostname.lower().rstrip(".")
    if "." not in host and not _is_ip(host) and host != "localhost":
        raise UnsafeURL(f"'{host}' is not a valid public host name.")
    host = _ascii_host(host)
    try:
        port = parts.port
    except ValueError as e:
        raise UnsafeURL("URL has an invalid port.") from e
    netloc = host if ":" not in host else f"[{host}]"
    if port:
        netloc += f":{port}"
    path = parts.path or "/"
    return urlunsplit((parts.scheme.lower(), netloc, path, parts.query, ""))


def _ascii_host(host: str) -> str:
    """Host name as DNS and HTTP need it: internationalised names become punycode
    (münchen.de -> xn--mnchen-3ya.de), and impossible names are refused."""
    if _is_ip(host):
        return host
    try:
        if not host.isascii():
            try:
                import idna  # installed with httpx; follows the current standard
                host = idna.encode(host, uts46=True).decode("ascii")
            except ImportError:  # pragma: no cover
                host = host.encode("idna").decode("ascii")
    except UnicodeError as e:  # idna.IDNAError is a UnicodeError
        raise UnsafeURL(f"'{host[:80]}' is not a valid host name.") from e
    if len(host) > 253 or any(not 0 < len(label) < 64 for label in host.split(".")):
        raise UnsafeURL(f"'{host[:80]}' is not a valid host name.")
    return host


def join_url(base: str, href: str) -> str | None:
    """urljoin for addresses found on pages. Returns None for the ones that can't be parsed
    ("http://[broken", bad ports), so a single bad link can't fail a whole page."""
    href = re.sub(r"[\t\r\n]", "", href or "").strip()
    try:
        url = urljoin(base, href)
        urlsplit(url).port  # noqa: B018  (raises ValueError when invalid)
    except ValueError:
        return None
    return url.replace(" ", "%20")


def same_site(a: str, b: str) -> bool:
    """Same host for crawling purposes: example.com and www.example.com are one site (most sites
    redirect one to the other). Other subdomains and ports are not."""
    try:
        pa, pb = urlsplit(a), urlsplit(b)
        ha, hb = (pa.hostname or "").lower().removeprefix("www."), (pb.hostname or "").lower().removeprefix("www.")
        return bool(ha) and ha == hb and (pa.port or 0) == (pb.port or 0)
    except ValueError:
        return False


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _host_port(url: str) -> tuple[str, int]:
    p = urlsplit(url)
    port = p.port or (443 if p.scheme == "https" else 80)
    return (p.hostname or "").lower(), port


def is_allowlisted(url: str) -> bool:
    host, port = _host_port(url)
    return f"{host}:{port}" in settings.private_host_allowlist


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def ip_is_public(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:   # how IPv6-only networks (many mobile carriers) reach IPv4: judge the IPv4 inside
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


_dns_cache: dict[str, tuple[float, list[str]]] = {}


async def resolve_public(url: str) -> list[str]:
    """Resolve the URL's host and return its IPs. Raises UnsafeURL if any IP is internal.

    All addresses must be public: a host that resolves to both a public and a private
    address is rejected, since the connection could use either.
    """
    try:
        p = urlsplit(url)
        host, port = _host_port(url)
    except ValueError as e:      # "http://[broken", port 99999
        raise UnsafeURL(f"That address isn't valid: {url[:200]}") from e
    if p.scheme not in _ALLOWED_SCHEMES or not host:
        raise UnsafeURL(f"Unsupported URL: {url[:200]}")
    if is_allowlisted(url):
        return []  # explicitly trusted (e.g. local demo site); let the client resolve normally
    if _is_ip(host):
        ips = [host]
    else:
        cached = _dns_cache.get(host)
        if cached and cached[0] > time.monotonic():
            ips = cached[1]
        else:
            loop = asyncio.get_running_loop()
            try:
                infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except (OSError, UnicodeError) as e:   # unknown host; or a label that is empty or too long
                raise UnsafeURL(f"Could not resolve '{host[:100]}'. Check the address.") from e
            # IPv4 first: Docker, serverless platforms and many home networks have no working IPv6
            # route even though DNS returns IPv6 addresses. Otherwise keep the resolver's order.
            ips = sorted(dict.fromkeys(i[4][0] for i in infos), key=lambda a: ":" in a)
            if len(_dns_cache) > 5000:
                _dns_cache.clear()
            _dns_cache[host] = (time.monotonic() + 60, ips)
    if not ips:
        raise UnsafeURL(f"'{host}' has no addresses.")
    for ip in ips:
        if not ip_is_public(ipaddress.ip_address(ip.split("%")[0])):
            raise UnsafeURL(
                f"'{host}' points to a private or internal address ({ip}). "
                "Only public websites can be scraped."
            )
    return ips


# --------------------------------------------------------------------- rate limit
class RateLimiter:
    """Sliding-window limiter keyed by client (IP). In-memory; use Redis when scaling out."""

    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self.hits: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str) -> float | None:
        """Returns None if allowed, otherwise seconds until the next request is allowed."""
        if self.per_minute <= 0:
            return None
        now = time.monotonic()
        if len(self.hits) > 10_000:      # forget idle clients so the table can't grow forever
            self.hits = defaultdict(deque, {k: v for k, v in self.hits.items() if v and v[-1] > now - 60})
        q = self.hits[key]
        while q and q[0] <= now - 60:
            q.popleft()
        if len(q) >= self.per_minute:
            return round(60 - (now - q[0]), 1)
        q.append(now)
        return None


rate_limiter = RateLimiter(settings.rate_limit_per_minute)


# ------------------------------------------------------------- untrusted content
# Control characters, halves of broken surrogate pairs and non-characters: none of them can be
# stored in PostgreSQL text or written to UTF-8, XML, DOCX or XLSX files.
_CTRL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff\ufffe\uffff]")


def clean_text(s: str | None, limit: int | None = None) -> str:
    """Strip characters that no storage or file format accepts from scraped text."""
    if not s:
        return ""
    s = _CTRL.sub("", s)
    return s[:limit] if limit else s


# scripts written without spaces between words: Chinese, Japanese, Korean (Hangul has spaces), Thai, Lao, Khmer, Burmese
_UNSPACED = re.compile("[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\U00020000-\U0003ffff]")


def count_words(text: str) -> int:
    """Words in any script. Two characters count as a word where words aren't separated by spaces;
    counting spaces alone would make a long Chinese article three words long."""
    n = len(text.split())
    dense = len(_UNSPACED.findall(text))
    return n + dense // 2 if dense else n


def clean_value(v):  # noqa: ANN001, ANN201
    """clean_text for every string (and key) inside nested lists and dicts."""
    if isinstance(v, str):
        return clean_text(v)
    if isinstance(v, dict):
        return {clean_text(k) if isinstance(k, str) else k: clean_value(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [clean_value(x) for x in v]
    return v


_WINDOWS_RESERVED = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?$", re.I)


def safe_filename(name: str, default: str = "output") -> str:
    name = re.sub(r"[^\w\-. ]+", "", name or "").strip().replace(" ", "_")
    name = re.sub(r"_+", "_", name).strip("._")[:80] or default
    return "_" + name if _WINDOWS_RESERVED.match(name) else name
