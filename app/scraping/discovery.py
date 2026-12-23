"""robots.txt, sitemap discovery, and URL filtering for crawls."""
from __future__ import annotations

import fnmatch
import html as htmllib
import re
import zlib
from urllib.parse import quote, unquote, urlsplit

from bs4 import BeautifulSoup

from ..config import settings
from ..security import join_url, same_site
from .extractor import is_followable
from .fetcher import Fetcher, FetchError


def robots_token(user_agent: str) -> str:
    """The product name robots.txt files address us by: 'Distill' in both
    'Distill/2.0' and 'Mozilla/5.0 (compatible; Distill/2.0; +https://...)'."""
    m = re.search(r"compatible;\s*([\w-]+)", user_agent) or re.match(r"\s*([\w-]+)", user_agent)
    return m.group(1).lower() if m else "distill"


def _norm_path(path: str) -> str:
    return quote(unquote(path), safe="/?&=*$%:@!'()+,;~.-_[]")


def _rule_matches(pattern: str, path: str) -> bool:
    """'*' matches anything, a final '$' anchors the end. Linear time, unlike a regex."""
    anchored = pattern.endswith("$")
    parts = (pattern[:-1] if anchored else pattern).split("*")
    if not path.startswith(parts[0]):
        return False
    pos = len(parts[0])
    for i, part in enumerate(parts[1:], 1):
        if anchored and i == len(parts) - 1:
            return path.endswith(part) and len(path) - len(part) >= pos
        j = path.find(part, pos)
        if j < 0:
            return False
        pos = j + len(part)
    return not anchored or pos == len(path)


class RobotsRules:
    """robots.txt as RFC 9309 defines it: rules addressed to us by name replace the '*' rules, the
    longest matching path wins, Allow wins a tie, and '*' and '$' work in paths. Python's own
    parser only does this in its latest releases, so results would depend on the version."""

    def __init__(self, text: str, agent: str):
        groups: list[tuple[list[str], list[tuple[bool, str]], list[float]]] = []
        self.sitemaps: list[str] = []
        reading_agents = False
        for raw in text.lstrip("\ufeff").splitlines()[:20000]:
            key, sep, value = raw.split("#", 1)[0].partition(":")
            key, value = key.strip().lower(), value.strip()
            if not sep:
                continue
            if key == "user-agent":
                if not reading_agents:
                    groups.append(([], [], []))
                groups[-1][0].append(value.lower())
                reading_agents = True
                continue
            if key == "sitemap":                      # not part of any group
                self.sitemaps.append(raw.split(":", 1)[1].split(" #")[0].strip())
                continue
            reading_agents = False
            if not groups:
                continue
            if key in ("allow", "disallow") and value:
                groups[-1][1].append((key == "allow", _norm_path(value)))
            elif key == "crawl-delay":
                try:
                    groups[-1][2].append(max(0.0, float(value)))
                except ValueError:
                    pass
        mine = [g for g in groups if agent in g[0]] or [g for g in groups if "*" in g[0]]
        self.rules = [r for g in mine for r in g[1]]
        self.delay = max((d for g in mine for d in g[2]), default=None)

    def allowed(self, url: str) -> bool:
        p = urlsplit(url)
        path = _norm_path((p.path or "/") + (f"?{p.query}" if p.query else ""))
        best = max(((len(pat), ok) for ok, pat in self.rules if _rule_matches(pat, path)), default=(0, True))
        return best[1]


class Robots:
    def __init__(self, fetcher: Fetcher):
        self.fetcher = fetcher
        self._cache: dict[str, RobotsRules | None] = {}

    async def _load(self, url: str) -> RobotsRules | None:
        p = urlsplit(url)
        root = f"{p.scheme}://{p.netloc}"
        if root not in self._cache:
            try:
                status, text = await self.fetcher.get_text(root + "/robots.txt", max_bytes=500_000)
                rules = RobotsRules(text, robots_token(settings.user_agent)) if status < 400 else None
            except FetchError:
                rules = None
            self._cache[root] = rules
        return self._cache[root]

    async def allowed(self, url: str) -> bool:
        rules = await self._load(url)
        return rules is None or rules.allowed(url)

    async def sitemaps(self, url: str) -> list[str]:
        rules = await self._load(url)
        return rules.sitemaps if rules else []

    async def crawl_delay(self, url: str) -> float | None:
        rules = await self._load(url)
        return rules.delay if rules else None


def _gunzip(body: bytes, limit: int) -> bytes:
    """Decompress at most `limit` bytes. A 1 MB file can unpack to gigabytes, so the limit has to
    apply while unpacking. A damaged or cut-off file gives whatever could be read."""
    d = zlib.decompressobj(wbits=31)
    try:
        return d.decompress(body, limit)
    except zlib.error:
        return b""


_LOC = re.compile(rb"<(?:\w+:)?loc[^>]*>\s*(?:<!\[CDATA\[)?\s*([^<\]]+)", re.I)


async def discover_sitemap_urls(fetcher: Fetcher, robots: Robots, start_url: str, limit: int = 500) -> list[str]:
    """URLs listed in the site's sitemap(s): robots.txt Sitemap: lines, then /sitemap.xml."""
    p = urlsplit(start_url)
    root = f"{p.scheme}://{p.netloc}"
    queue = list(dict.fromkeys(await robots.sitemaps(start_url) + [root + "/sitemap.xml", root + "/sitemap_index.xml"]))
    seen_maps: set[str] = set()
    found: dict[str, None] = {}
    while queue and len(found) < limit and len(seen_maps) < 15:
        sm = join_url(root + "/", queue.pop(0))
        if not sm or sm in seen_maps or not same_site(sm, start_url):
            continue
        seen_maps.add(sm)
        try:
            _, status, _, body = await fetcher.get(sm, max_bytes=20_000_000)
        except FetchError:
            continue
        if status >= 400 or not body:
            continue
        if body[:2] == b"\x1f\x8b":
            body = _gunzip(body, 50_000_000)
        # Read with a pattern instead of an XML parser: sitemaps are flat and often slightly broken,
        # and this can't be made to load external entities or build a huge tree.
        locs = (htmllib.unescape(m.group(1).decode("utf-8", "replace")).strip() for m in _LOC.finditer(body))
        if re.search(rb"<(?:\w+:)?sitemapindex", body[:5000], re.I):
            queue.extend(u for _, u in zip(range(500), locs))
            continue
        for loc in locs:
            u = join_url(sm, loc)
            if u and u.startswith(("http://", "https://")):
                found[u] = None
                if len(found) >= limit:
                    break
    return list(found)


def _match(pattern: str, url: str) -> bool:
    """Patterns: 're:<regex>', a glob with *, or a plain substring."""
    pattern = pattern.strip()
    if not pattern:
        return False
    if pattern.startswith("re:"):
        try:
            return re.search(pattern[3:], url) is not None
        except re.error:
            return False
    if "*" in pattern or "?" in pattern:
        return fnmatch.fnmatch(url, pattern) or fnmatch.fnmatch(urlsplit(url).path, pattern)
    return pattern in url


def url_passes(url: str, include: list[str], exclude: list[str]) -> bool:
    if include and not any(_match(p, url) for p in include):
        return False
    return not any(_match(p, url) for p in exclude)


_SKIP_EXT = re.compile(r"\.(png|jpe?g|gif|webp|svg|ico|css|js|mjs|json|xml|pdf|zip|gz|tar|rar|7z|exe|dmg|"
                       r"mp3|mp4|webm|mov|avi|woff2?|ttf|eot|docx?|xlsx?|pptx?|csv)(\?|$)", re.I)


def is_crawlable(url: str) -> bool:
    return url.startswith(("http://", "https://")) and not _SKIP_EXT.search(urlsplit(url).path)


_NEXT_TEXT = re.compile(r"^\s*(next|next page|older posts|more|›|»|→|>|>>|next\s*[›»→>])\s*$", re.I)


def find_next_link(html: str, base: str) -> str | None:
    """Detect a pagination "next" link without a selector: rel=next, aria-label, class or text, or
    the number after the current page's."""
    soup = BeautifulSoup(html, "lxml")
    links = [a for a in soup.find_all("a", href=True) if is_followable(a["href"])]
    cand = next((el for el in soup.select('a[rel~="next"], link[rel~="next"]') if is_followable(el.get("href") or "")), None)
    if not cand:
        for a in links:
            label = " ".join([a.get("aria-label") or "", *(a.get("class") or []), *((a.parent.get("class") or []) if a.parent else [])])
            if re.search(r"\bnext\b", label, re.I) or _NEXT_TEXT.match(a.get_text(" ", strip=True)):
                cand = a
                break
    if not cand:
        here = soup.select_one('[aria-current="page"], .pagination .active, .pagination .current, .pager .current, .page-numbers.current')
        number = here.get_text(strip=True) if here else ""
        if number.isascii() and number.isdigit():
            cand = next((a for a in links if a.get_text(strip=True) == str(int(number) + 1)), None)
    url = join_url(base, cand["href"]) if cand else None
    return url.split("#")[0] if url else None
