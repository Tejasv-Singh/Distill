"""HTML -> the standard document representation.

Every scraped page becomes one document dict:

{
  "source_url", "title", "description", "author", "published_date", "language",
  "site_name", "site_type", "headings": [{level, text}],
  "content": [blocks...],           # ordered, hierarchy preserved
  "tables": [{caption, headers, rows}],
  "images": [{src, alt}], "links": [{text, url, internal}],
  "metadata": {...}, "stats": {...}, "scraped_at", "extractor"
}

Block types: heading{level,text} | paragraph{text,md} | list{ordered,items} |
table{table} (index into tables) | code{text} | quote{text} | image{src,alt}
"""
from __future__ import annotations

import itertools
import json
import logging
import re
import warnings
from datetime import datetime, timezone
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, NavigableString, Tag, XMLParsedAsHTMLWarning
from bs4.element import PreformattedString

from ..security import clean_text, clean_value, count_words, join_url
from .classifier import classify
from .records import detect_records, image_src, image_url

try:
    import trafilatura
except ImportError:  # pragma: no cover
    trafilatura = None

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)   # XHTML pages are fine as HTML
log = logging.getLogger("distill")

# Elements that are never content
_ALWAYS_DROP = ("script, style, noscript, template, iframe, svg, canvas, button, input, select, textarea, dialog, "
                ".katex-html, .MathJax_Preview, .mwe-math-fallback-image-inline, .mwe-math-fallback-image-display, "
                # Wikipedia's "[edit]" links and notices to editors; the "¶" link beside headings in documentation
                ".mw-editsection, .ambox, a.headerlink, a.hash-link")
_LAYOUT_DROP = "nav, footer, aside, [role=navigation], [role=banner], [role=contentinfo], [aria-hidden=true], [hidden]"
# class/id tokens that mark ads, cookie banners, popups and other clutter
_CLUTTER = re.compile(
    r"(^|[\s_-])(cookie|cookies|consent|gdpr|cc-banner|onetrust|advert|advertisement|ads?|adsbygoogle|"
    r"sponsor(ed)?|promo|banner-ad|newsletter|subscribe|popup|modal|overlay|share|social|related-posts|"
    r"breadcrumbs?|skip-link|sidebar|comments?)([\s_-]|$)",
    re.I,
)
# Of these, the words that also describe a page's layout: "content-with-sidebar", "Page-ad-margins",
# "modal-enabled". An element named like that is often the wrapper of the whole article.
_LAYOUT_WORDS = {"advert", "advertisement", "ad", "ads", "sponsor", "sponsored", "promo", "modal", "overlay", "share",
                 "social", "sidebar"}


def _attr_tokens(el: Tag) -> str:
    cls = el.get("class") or []
    return " ".join(cls if isinstance(cls, list) else [cls]) + " " + (el.get("id") or "")


def _text_len(el: Tag) -> int:
    return sum(len(t.strip()) for t in el.find_all(string=True) if not isinstance(t, PreformattedString))


def _holds_the_content(el: Tag, words: set[str], total: int) -> bool:
    """Is this "clutter" really the wrapper around the page's content?"""
    share = _text_len(el) / max(1, total)
    if share < 0.15:
        return False
    landmark = el.find(["main", "h1"]) or el.find(attrs={"itemprop": "articleBody"}) or el.find(attrs={"role": "main"})
    if words <= _LAYOUT_WORDS:
        return share > 0.4 or bool(landmark or el.find("article"))
    return share > 0.4 and bool(landmark)      # cookie notices and comment threads can be long, too


def _gone(el: Tag) -> bool:
    """el.decomposed, which BeautifulSoup answers by searching all of el for a tag of that name."""
    return bool(el.__dict__.get("_decomposed"))


def remove_clutter(soup: BeautifulSoup) -> int:
    removed = 0
    for node in soup.find_all(string=lambda t: isinstance(t, PreformattedString)):
        node.extract()                         # comments (often commented-out HTML), CDATA, doctype
    for el in soup.select(_ALWAYS_DROP):
        if not _gone(el):
            el.decompose()
            removed += 1
    total = _text_len(soup)
    for form in soup.find_all("form"):
        if _gone(form):
            continue
        n = _text_len(form)
        if n > 400 or n > 0.3 * total:         # ASP.NET wraps whole pages in one form
            form.unwrap()
        else:                                  # search box, sign-up
            form.decompose()
            removed += 1
    marked = [(el, words) for el in soup.find_all(True) if el.name not in ("html", "body", "main", "article") and (words := _clutter_words(el))]
    own_words = _words_for_cards(marked, total)
    for el, words in marked:
        if not _gone(el) and (words := words - own_words) and not _holds_the_content(el, words, total):
            el.decompose()
            removed += 1
    return removed


def _clutter_words(el: Tag) -> set[str]:
    tokens = _attr_tokens(el)
    return {m.group(2).lower() for m in _CLUTTER.finditer(tokens.replace(" ", "  "))} if tokens.strip() else set()


def _words_for_cards(marked: list[tuple[Tag, set[str]]], total: int) -> set[str]:
    """On a news site's front page every story may be a "promo", with its headline in an "overlay".
    Returns the words that mark many different links which together are a good part of the page."""
    found = set()
    for word in {"promo", "overlay"} & {w for _, words in marked for w in words}:
        els = [el for el, words in marked if word in words and el.find("a", href=True) is not None]
        inner = {id(p) for el in els for p in el.parents}
        els = [el for el in els if id(el) not in inner]            # not the ones around others
        texts = {t for el in els if (t := _plain_text(el))}
        if len(texts) >= 5 and sum(map(len, texts)) >= 0.2 * total:
            found.add(word)
    return found


def _plain_text(el: Tag) -> str:
    return " ".join(" ".join(t for t in el.find_all(string=True) if not isinstance(t, PreformattedString)).split())


# ------------------------------------------------------------------- metadata
def _meta_tags(soup: BeautifulSoup) -> dict[str, str]:
    """{name: content} of the page's <meta> tags. Names are matched in any case ("Description")."""
    found = soup.find_all("meta", content=True)
    out: dict[str, str] = {}
    for attr in ("property", "name", "itemprop"):
        for el in found:
            key, value = str(el.get(attr) or "").strip().lower(), str(el["content"]).strip()
            if key and value:
                out.setdefault(key, clean_text(value, 2000))
    return out


def _json_ld(soup: BeautifulSoup) -> list[dict]:
    out: list[dict] = []
    for s in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = json.loads(s.string or "")
        except (ValueError, TypeError, RecursionError):
            continue
        items = data if isinstance(data, list) else [data]
        for it in items:
            if isinstance(it, dict) and "@graph" in it and isinstance(it["@graph"], list):
                out.extend(x for x in it["@graph"] if isinstance(x, dict))
            elif isinstance(it, dict):
                out.append(it)
    return out[:20]


def _ld_author(ld: list[dict]) -> str | None:
    for it in ld:
        a = it.get("author")
        if isinstance(a, list) and a:
            a = a[0]
        if isinstance(a, dict) and a.get("name"):
            return str(a["name"])
        if isinstance(a, str):
            return a
    return None


def extract_metadata(soup: BeautifulSoup, url: str) -> dict:
    ld = _json_ld(soup)
    tags = _meta_tags(soup)

    def meta(*names: str) -> str | None:
        return next((tags[n.lower()] for n in names if n.lower() in tags), None)
    h1 = soup.find("h1")
    h1_text = " ".join(h1.get_text(" ", strip=True).split()) if h1 else ""
    page_title = " ".join(soup.title.get_text(" ", strip=True).split()) if soup.title else ""
    site = meta("og:site_name", "application-name")
    title = meta("og:title", "twitter:title")
    if not title:
        if h1_text and page_title and h1_text.lower() in page_title.lower():
            title = h1_text            # "<h1> | Site name" -> "<h1>"
        elif page_title:
            title = re.sub(r"\s+[|\-–—·:]\s+" + re.escape(site) + r"$", "", page_title) if site else page_title
        else:
            title = h1_text or url
    author = (meta("author", "article:author", "dc.creator", "parsely-author")
              or _ld_author(ld))
    if not author:
        a = soup.select_one('[rel="author"], .author, .byline, [itemprop="author"]')
        if a:
            author = a.get_text(" ", strip=True)[:120] or None
    date = meta("article:published_time", "datePublished", "date", "dc.date", "pubdate")
    if not date:
        for it in ld:
            if it.get("datePublished"):
                date = str(it["datePublished"])
                break
    if not date:
        t = soup.find("time", attrs={"datetime": True})
        if t:
            date = t["datetime"]
    html_el = soup.find("html")
    canonical = soup.find("link", rel="canonical")
    keywords = meta("keywords")
    return {
        "title": clean_text(title, 500),
        "description": meta("description", "og:description", "twitter:description"),
        "author": clean_text(author, 200) or None,
        "published_date": date,
        "language": (html_el.get("lang") if html_el else None) or meta("og:locale"),
        "site_name": site or urlsplit(url).hostname,
        "metadata": {
            "canonical_url": join_url(url, canonical["href"]) if canonical and canonical.get("href") else None,
            "og_type": meta("og:type"),
            "og_image": join_url(url, og_image) if (og_image := meta("og:image")) else None,
            "keywords": [k.strip() for k in keywords.split(",")][:20] if keywords else [],
            "json_ld_types": sorted({str(t) for it in ld for t in
                                     (it.get("@type") if isinstance(it.get("@type"), list) else [it.get("@type")]) if t}),
            "structured_data": ld[:5],
        },
    }


# ------------------------------------------------------------------- tables
MAX_TABLE_ROWS = 5000
MAX_TABLE_COLS = 200


def _span(cell: Tag, attr: str, limit: int) -> int:
    try:
        return max(1, min(int(str(cell.get(attr, 1)).strip() or 1), limit))
    except ValueError:
        return 1


def _own_rows(t: Tag) -> list[Tag]:
    return [tr for tr in t.find_all("tr") if tr.find_parent("table") is t]


def is_layout_table(t: Tag) -> bool:
    """Tables used to position a page's content (common on older sites) rather than to hold data.
    Their cells are read like any other container."""
    if t.get("role") in ("presentation", "none"):
        return True
    if t.find("th") or t.find("caption"):
        return False
    if t.find(["table", "h1", "h2", "h3", "pre", "article", "section"]):
        return True
    rows = _own_rows(t)
    cells = [c for tr in rows for c in tr.find_all("td", recursive=False)]
    if not cells or max(len(tr.find_all("td", recursive=False)) for tr in rows) == 1:
        return True
    return len(cells) <= 6 and any(len(c.find_all(["p", "li", "div"])) >= 3 for c in cells)


def parse_table(t: Tag) -> dict | None:
    """Table -> {caption, headers, rows}. Merged cells keep every value under its own column: a
    rowspan repeats its value on each row it covers, a colspan leaves the extra cells empty (and
    repeats in headers)."""
    grid: list[list[str]] = []
    is_head: list[bool] = []
    hanging: dict[int, tuple[int, str]] = {}      # column -> (rows still covered, value) from rowspans
    first_cell_th: list[bool] = []
    for tr in _own_rows(t):
        cells = tr.find_all(["th", "td"], recursive=False)
        if not cells:
            continue
        head = all(c.name == "th" for c in cells) or tr.find_parent("thead") is not None
        row: list[str] = []

        def fill_hanging() -> None:
            while len(row) in hanging and len(row) < MAX_TABLE_COLS:
                col = len(row)
                left, val = hanging[col]
                row.append(val)
                if left > 1:
                    hanging[col] = (left - 1, val)
                else:
                    del hanging[col]
        for c in cells:
            fill_hanging()
            val = clean_text(_plain(c), 2000)
            down = _span(c, "rowspan", MAX_TABLE_ROWS)
            for i in range(_span(c, "colspan", MAX_TABLE_COLS)):
                if len(row) >= MAX_TABLE_COLS:
                    break
                v = val if i == 0 or head else ""
                if down > 1:
                    hanging[len(row)] = (down - 1, v)
                row.append(v)
        fill_hanging()
        if any(row):
            grid.append(row)
            is_head.append(head)
            first_cell_th.append(cells[0].name == "th")
        if len(grid) > MAX_TABLE_ROWS + 5:
            break
    if not grid:
        return None
    n_head = 0
    while n_head < min(4, len(grid)) and is_head[n_head]:
        n_head += 1
    if n_head == len(grid) and n_head > 1:         # every cell is a <th>: only the first row is a header
        n_head = 1
    width = max(len(r) for r in grid)
    grid = [r + [""] * (width - len(r)) for r in grid]
    headers = [" ".join(dict.fromkeys(r[c] for r in grid[:n_head] if r[c])) for c in range(width)]
    rows = grid[n_head:]
    if width == 1 and len(rows) < 2:
        return None
    if not n_head:
        headers = ["Field", "Value"] if width == 2 and all(first_cell_th) else [f"Column {i + 1}" for i in range(width)]
    cap = t.find("caption")
    out = {"caption": clean_text(_plain(cap), 300) or None if cap else None, "headers": headers, "rows": rows[:MAX_TABLE_ROWS]}
    if len(rows) > MAX_TABLE_ROWS:
        out["truncated"] = True
    return out


# ------------------------------------------------------------------- inline text
_INLINE = frozenset("a abbr acronym b bdi bdo big br cite code data del dfn em font i img ins kbd label mark math nobr output "
                    "picture q rb rp rt ruby s samp small span strike strong sub sup time tt u var wbr".split())
_GLUED = {"sub", "sup", "wbr", "br"}
_MD_SPECIAL = re.compile(r"""
    \\(?=[!-/:-@\[-`{-~])              # a backslash that would escape the next character
  | `
  | \*(?!\s)|(?<!\s)\*                  # an asterisk that could open or close emphasis
  | (?<![^\W_])_|_(?![^\W_])             # underscores, except inside words (snake_case is safe)
  | <(?=[A-Za-z/!?])                    # looks like a tag
  | &(?=\#?\w{1,31};)                   # looks like an entity
  | \[(?=[^\]]{0,1000}\]\s?[(\[:])     # looks like a link
  | ~(?=~)""", re.X)
_MD_LINE_START = re.compile(r"^(\#{1,6}(?=\s|$)|>|[-+](?=\s|$)|\||={2,}\s*$|-{2,}\s*$|~{3,})|^(\d{1,9})(?=[.)](\s|$))")


def md_escape(text: str, line_start: bool = False) -> str:
    """Scraped text as literal Markdown: __init__, *.txt, <div> and "2026. A year" stay what they are."""
    text = _MD_SPECIAL.sub(lambda m: "\\" + m.group(0), text)
    return md_line_start(text) if line_start else text


def md_line_start(text: str) -> str:
    """Escape what would turn a paragraph into a heading, list, quote or rule."""
    return _MD_LINE_START.sub(lambda m: m.group(2) + "\\" if m.group(2) else "\\" + m.group(1), text)


def md_dest(url: str) -> str:
    """URL as a Markdown link destination, safe for parentheses and spaces."""
    url = url.replace(" ", "%20").replace("<", "%3C").replace(">", "%3E").replace("\\", "%5C").replace("\n", "")
    return f"<{url}>" if "(" in url or ")" in url else url


def _math(el: Tag) -> str:
    tex = el.get("alttext") or getattr(el.find("annotation", attrs={"encoding": "application/x-tex"}), "string", None)
    return f"${tex.strip()}$" if tex else el.get_text(" ", strip=True)


def _inline(nodes, base: str, md: bool, marks: frozenset = frozenset()) -> str:  # noqa: ANN001
    """Inline nodes -> text (md=False) or Markdown with links, bold, italic and code. Spaces stay
    where the page has them; two elements with nothing in between get one."""
    out = ""
    prev_tag = False
    for node in nodes:
        if isinstance(node, NavigableString):
            if isinstance(node, PreformattedString):
                continue                        # HTML comments and the like
            out += md_escape(str(node)) if md and "code" not in marks else str(node)
            prev_tag = False
            continue
        name = node.name
        if name in ("br", "img", "wbr"):
            out += " " if name == "br" else ""
            continue
        if name == "math":
            part = _math(node)
        else:
            style = "code" if name in ("code", "kbd", "samp", "tt") else "bold" if name in ("strong", "b") else \
                "italic" if name in ("em", "i") else None
            part = _inline(node.children, base, md, marks | ({style} if style else set()))
            core = part.strip()
            if md and core:
                lead, trail = part[:len(part) - len(part.lstrip())], part[len(part.rstrip()):]
                if name == "a" and node.get("href") and "link" not in marks:
                    href = join_url(base, node["href"])
                    if href and href.startswith(("http://", "https://")):
                        label = re.sub(r"(?<!\\)([\[\]])", r"\\\1", core)
                        core = f"[{label}]({md_dest(href)})"
                elif style == "code" and "code" not in marks:
                    raw = " ".join(core.split())
                    fence = "`" * (max((len(m) for m in re.findall(r"`+", raw)), default=0) + 1)
                    core = f"{fence} {raw} {fence}" if raw[0] == "`" or raw[-1] == "`" else f"{fence}{raw}{fence}"
                elif style in ("bold", "italic") and style not in marks and core[0] not in "*_" and core[-1] not in "*_":
                    mark = "**" if style == "bold" else "*"
                    core = f"{mark}{core}{mark}"
                part = lead + core + trail
        if prev_tag and part and out and name not in _GLUED and not out[-1].isspace() and not part[0].isspace():
            out += " "
        out += part
        prev_tag = name not in _GLUED
    return out


def _squash(s: str) -> str:
    return " ".join(s.split())


_BLOCKISH = re.compile(r"^(p|div|li|ul|ol|dl|dt|dd|tr|td|th|table|h[1-6]|section|article|header|footer|blockquote|pre|figure)$")


_BLOCK_TAG = re.compile(r"</?(?:address|article|aside|blockquote|center|dd|div|dl|dt|fieldset|figcaption|figure|footer|form|h[1-6]|"
                        r"header|hr|li|main|nav|ol|p|section|table|tbody|td|tfoot|th|thead|tr|ul)\b[^>]*>")


def _plain(el: Tag) -> str:
    """Visible text of an element. Block-level children are separated by a space, inline ones aren't
    ("H<sub>2</sub>O" is H2O)."""
    if not el.find(_BLOCKISH):
        return _squash(_inline(el.children, "", False))
    parts: list[str] = []
    run: list = []
    for child in el.children:
        if isinstance(child, Tag) and (_BLOCKISH.match(child.name) or child.find(_BLOCKISH)):
            parts += [_inline(run, "", False), _plain(child)]
            run = []
        else:
            run.append(child)
    parts.append(_inline(run, "", False))
    return _squash(" ".join(parts))


def _code_text(pre: Tag) -> str:
    """Code exactly as shown: highlighters wrap every token in a <span>, some wrap lines in blocks."""
    out: list[str] = []

    def walk(el: Tag) -> None:
        for c in el.children:
            if isinstance(c, NavigableString):
                if not isinstance(c, PreformattedString):
                    out.append(str(c))
            elif c.name == "br":
                out.append("\n")
            elif re.search(r"(^|[\s_-])(line-?nos?|line-?numbers?|gutter)([\s_-]|$)", _attr_tokens(c), re.I) \
                    and re.fullmatch(r"[\s\d]*", c.get_text()):
                continue
            else:
                walk(c)
                if c.name in ("div", "li", "p", "tr") and out and not out[-1].endswith("\n"):
                    out.append("\n")
    walk(pre)
    return "\n".join(line.rstrip() for line in "".join(out).expandtabs(4).strip("\n").splitlines())


# Extraction libraries drop or reflow many code layouts, and in Python a lost space is a lost
# program. So each code block is swapped for a token first and restored afterwards, exactly.
_CODE_TOKEN = re.compile(r"`?DISTILLCODE(\d+)X`?")


def _set_code_aside(soup: BeautifulSoup) -> list[str]:
    """Replace every <pre> with a token. Returns the code, in token order."""
    codes: list[str] = []
    for pre in soup.find_all("pre"):
        if _gone(pre) or pre.find_parent("pre"):
            continue
        text = clean_text(_dedent(_code_text(pre)))
        if not text.strip() or re.fullmatch(r"[\s\d]+", text):       # a separate column of line numbers
            pre.decompose()
            continue
        target = pre
        table = pre.find_parent("table")
        if table is not None and _text_len(table) - _text_len(pre) < 0.35 * _text_len(table) + 20 \
                and not table.find(["h1", "h2", "h3", "p"]):
            target = table                                          # line numbers | code
        token = soup.new_tag("pre")
        token.string = f"DISTILLCODE{len(codes)}X"
        codes.append(text)
        target.replace_with(token)
    return codes


_NUMBERED = re.compile(r"//image\.invalid/(\d{1,7})\.jpg$")


def _number_images(soup: BeautifulSoup) -> list[tuple[Tag, str]]:
    """Trafilatura drops pictures whose address doesn't end in .jpg, .png etc., takes the blurry
    placeholder of lazy ones, and keeps the 1x1 ones that only count visitors. So the last go, and the
    others get numbered addresses. Returns [(element, real address)]."""
    found = []
    for img in soup.find_all("img"):
        if any(re.fullmatch(r"\s*[0-2](px)?\s*", str(img.get(side, ""))) for side in ("width", "height")):
            if not img.get("srcset") and not any(a.startswith("data-") and "src" in a for a in img.attrs):
                img.decompose()
                continue
            del img["width"], img["height"]                 # still to be loaded: 0x0, or a ratio such as 3x2
        if src := image_src(img):
            for attr in ("srcset", "sizes", *(a for a in img.attrs if a.startswith("data-"))):
                del img[attr]
            img["src"] = f"https://image.invalid/{len(found)}.jpg"
            found.append((img, src))
    return found


def _restore_code(blocks: list[dict], codes: list[str]) -> list[dict]:
    out: list[dict] = []
    for b in blocks:
        text = b.get("text", "")
        if b["type"] in ("code", "paragraph", "quote") and _CODE_TOKEN.search(text):
            md = b.get("md", text)
            for k, piece in enumerate(_CODE_TOKEN.split(text)):     # text, token number, text, ...
                if k % 2:
                    out.append({"type": "code", "text": codes[int(piece)]})
                elif len(piece.strip()) > 1:
                    out.append({"type": "paragraph", "text": piece.strip(), "md": _CODE_TOKEN.split(md)[k].strip() or piece.strip()})
            continue
        if b["type"] == "list":
            b = {**b, "items": [_CODE_TOKEN.sub(lambda m: _squash(codes[int(m.group(1))]), i) for i in b["items"]],
                 "md": [_CODE_TOKEN.sub(lambda m: "`" + _squash(codes[int(m.group(1))]).replace("`", "'") + "`", i) for i in b["md"]]}
        out.append(b)
    return out


# ------------------------------------------------------------------- blocks
def _br_lines(nodes: list) -> list[list]:
    """The lines that <br> makes of consecutive inline elements."""
    lines: list[list] = [[]]

    def walk(nodes) -> None:  # noqa: ANN001
        for n in nodes:
            if isinstance(n, Tag) and n.name == "br":
                lines.append([])
            elif isinstance(n, Tag) and n.name != "a" and n.find("br"):
                walk(n.children)                                # <font>..<br>..</font>
            else:
                lines[-1].append(n)
    walk(nodes)
    return lines


def _is_link_line(nodes: list) -> bool:
    """Nothing but one link, perhaps behind a bullet or number."""
    tags = [n for n in nodes if isinstance(n, Tag)]
    links = [a for t in tags for a in ([t] if t.name == "a" else t.find_all("a")) if a.get("href")]
    if len(links) != 1 or not _plain(links[0]):
        return False
    text = _squash("".join(str(n) if not isinstance(n, Tag) else n.get_text() for n in nodes if not isinstance(n, PreformattedString)))
    rest = text.replace(_squash(links[0].get_text()), "", 1).strip()
    return len(rest) <= 8 and not any(c.isalpha() for c in rest)


def html_to_blocks(container: Tag, base: str) -> tuple[list[dict], list[dict], list[dict]]:
    """Walk content HTML into ordered blocks. Returns (blocks, tables, images)."""
    blocks: list[dict] = []
    tables: list[dict] = []
    images: list[dict] = []
    seen_img: set[str] = set()

    def add_image(img: Tag) -> None:
        src = image_url(base, img)
        if not src:
            return
        try:
            w, h = int(img.get("width", 99)), int(img.get("height", 99))
        except ValueError:
            w = h = 99
        if w <= 2 or h <= 2 or src in seen_img:
            return
        seen_img.add(src)
        item = {"src": src, "alt": clean_text(_squash(img.get("alt", "")), 300)}
        images.append(item)
        blocks.append({"type": "image", **item})

    def add_text(nodes: list) -> None:
        text = _squash(_inline(nodes, base, False))
        if len(text) > 1 or text.isalnum():
            blocks.append({"type": "paragraph", "text": clean_text(text),
                           "md": clean_text(md_line_start(_squash(_inline(nodes, base, True))))})

    def add_run(run: list) -> None:
        """Consecutive text and inline elements -> one paragraph, plus the images among them.
        Links on lines of their own (<a>..</a><br><a>..</a><br>) are a list without <ul>."""
        lines = [(ln, _is_link_line(ln)) for ln in _br_lines(run) if _squash(_inline(ln, base, False))]
        if sum(link for _, link in lines) >= max(2, 0.6 * len(lines)):
            for link, group in itertools.groupby(lines, key=lambda x: x[1]):
                nodes = [ln for ln, _ in group]
                if link and len(nodes) > 1:
                    blocks.append({"type": "list", "ordered": False, "items": [clean_text(_squash(_inline(ln, base, False))) for ln in nodes],
                                   "md": [clean_text(md_line_start(_squash(_inline(ln, base, True)))) for ln in nodes]})
                else:
                    for ln in nodes:
                        add_text(ln)
        else:
            add_text(run)
        for node in run:
            if isinstance(node, Tag):
                for img in ([node] if node.name == "img" else node.find_all("img")):
                    add_image(img)

    def add_list(el: Tag) -> None:
        items: list[tuple[int, str, str, int | None]] = []      # level, text, markdown, number
        pending_images: list[Tag] = []

        def emit() -> None:
            if items:
                blk = {"type": "list", "ordered": items[0][3] is not None, "items": [i[1] for i in items], "md": [i[2] for i in items]}
                if any(i[0] for i in items) or items[0][3] not in (None, 1):
                    blk["levels"], blk["numbers"] = [i[0] for i in items], [i[3] for i in items]
                blocks.append(blk)
            items.clear()

        def collect(lst: Tag, level: int) -> None:
            number = _span(lst, "start", 10**6) if lst.name == "ol" else None
            for li in lst.find_all(["li", "ul", "ol"], recursive=False):
                if li.name != "li":                             # list directly inside a list
                    collect(li, level + 1)
                    continue
                nested = [n for n in li.find_all(["ul", "ol"]) if n.find_parent("li") is li]
                for n in nested:
                    n.extract()
                codes = li.find_all("pre")                      # "1. Run this: <pre>": the code is a block of its own
                for c in codes:
                    c.extract()
                pending_images.extend(li.find_all("img"))
                md = _squash(" ".join(_inline_blocks(li, base)))
                if md:
                    items.append((level, clean_text(_plain(li)), clean_text(md_line_start(md)), number))
                    number = number + 1 if number is not None else None
                if codes:
                    emit()
                    blocks.extend({"type": "code", "text": clean_text(_code_text(c))} for c in codes)
                for n in nested:
                    collect(n, level + 1 if md else level)
        collect(el, 0)
        emit()
        for img in pending_images:
            add_image(img)

    def walk(el: Tag) -> None:
        run: list = []
        breaks = 0

        def flush() -> None:
            nonlocal breaks
            if run:
                add_run(run)
            run.clear()
            breaks = 0
        for child in list(el.children):
            if isinstance(child, NavigableString):
                if child.strip():
                    breaks = 0
                run.append(child)
                continue
            name = child.name
            if name == "br":
                breaks += 1
                if breaks > 1:          # older pages separate paragraphs with <br><br>
                    flush()
                else:
                    run.append(child)
                continue
            if name in _INLINE and not child.find(_BLOCKISH):
                breaks = 0
                run.append(child)
                continue
            flush()
            if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
                t = _plain(child)
                if t:
                    blocks.append({"type": "heading", "level": int(name[1]), "text": clean_text(t, 500)})
                for img in child.find_all("img"):
                    add_image(img)
            elif name in ("ul", "ol"):
                items = child.find_all("li", recursive=False)
                rich = sum(1 for li in items if li.find(["h1", "h2", "h3", "h4", "h5", "h6", "table", "pre"]))
                if items and rich >= max(1, len(items) / 2):    # cards laid out as a list: keep their structure
                    for li in items:
                        walk(li)
                else:
                    add_list(child)
            elif name == "table":
                if is_layout_table(child):
                    for cell in [c for tr in _own_rows(child) for c in tr.find_all(["td", "th"], recursive=False)]:
                        walk(cell)
                    continue
                t = parse_table(child)
                if t:
                    tables.append(t)
                    blocks.append({"type": "table", "table": len(tables) - 1})
            elif name == "pre":
                t = _code_text(child)
                if t.strip() and not re.fullmatch(r"[\s\d]+", t):     # a column of line numbers isn't code
                    blocks.append({"type": "code", "text": clean_text(_dedent(t))})
            elif name == "blockquote":
                t = _plain(child)
                if t:
                    blocks.append({"type": "quote", "text": clean_text(t)})
            elif name == "figure" and not child.find(["table", "pre", "blockquote"]):
                for img in child.find_all("img"):
                    add_image(img)
                cap = child.find("figcaption")
                t = clean_text(_plain(cap)) if cap else ""
                if t:
                    blocks.append({"type": "paragraph", "text": t, "md": f"*{md_escape(t)}*" if t[-1] not in "*_" else t})
            elif name == "dl":
                pairs = []
                for dt in child.find_all("dt"):
                    dds = []
                    sib = dt.find_next_sibling()
                    while sib is not None and sib.name == "dd":
                        dds.append(_plain(sib))
                        sib = sib.find_next_sibling()
                    pairs.append((clean_text(_plain(dt)), clean_text("; ".join(d for d in dds if d))))
                pairs = [p for p in pairs if any(p)]
                if pairs:
                    blocks.append({"type": "list", "ordered": False,
                                   "items": [f"{t}: {d}" if d else t for t, d in pairs],
                                   "md": [f"**{md_escape(t)}**: {md_escape(d)}" if d else f"**{md_escape(t)}**" for t, d in pairs]})
            else:
                walk(child)
        flush()

    walk(container)
    # merge consecutive duplicate paragraphs (common with trafilatura + figure captions)
    out: list[dict] = []
    for b in blocks:
        if out and b["type"] == "paragraph" and out[-1].get("text") == b.get("text"):
            continue
        out.append(b)
    return out, tables, images


def _inline_blocks(el: Tag, base: str) -> list[str]:
    """Markdown of an element whose block-level children are flattened into one line (list items)."""
    parts: list[str] = []
    run: list = []
    for child in el.children:
        if isinstance(child, Tag) and (_BLOCKISH.match(child.name) or child.find(_BLOCKISH)):
            parts += [_inline(run, base, True), *_inline_blocks(child, base)]
            run = []
        else:
            run.append(child)
    return [p for p in [*parts, _inline(run, base, True)] if p.strip()]


def _dedent(t: str) -> str:
    lines = t.splitlines()
    indents = [len(line) - len(line.lstrip()) for line in lines if line.strip()]
    n = min(indents) if indents else 0
    return "\n".join(line[n:] for line in lines)


# ---------------------------------------------------------- main-content pick
def heuristic_main(soup: BeautifulSoup) -> Tag:
    arts = [a for a in soup.find_all("article") if not a.find_parent("article")]
    if len(arts) > 1:                          # a list of teasers: take all of them, not just the first
        sizes = [_text_len(a) for a in arts]
        if max(sizes) < 0.6 * sum(sizes):
            parent = arts[0].parent
            while parent is not None and parent.name != "body" and sum(1 for a in arts if parent in a.parents) < len(arts):
                parent = parent.parent
            if parent is not None and _text_len(parent) > 200:
                return parent
        elif max(sizes) > 200:
            return arts[sizes.index(max(sizes))]
    for sel in ("article", "main", "[role=main]", "#content", ".content", ".post", ".entry-content", ".article"):
        el = soup.select_one(sel)
        if el and _text_len(el) > 200:
            return el
    best, best_len = soup.body or soup, 0
    for el in soup.find_all(["div", "section", "td"]):
        n = sum(_text_len(p) for p in el.find_all(["p", "li", "tr"], recursive=False))
        n += sum(_text_len(p) for c in el.find_all(recursive=False) for p in c.find_all("p", recursive=False))
        if n > best_len:
            best, best_len = el, n
    body = soup.body or soup
    # the densest box is only the main content if it holds a fair part of the page; on pages
    # made of many small boxes it would drop most of them
    return best if best_len > 0.3 * _text_len(body) else body


MAX_LINKS = 5000


def _content_links(container: Tag, base: str) -> list[dict]:
    host = urlsplit(base).hostname
    links, seen = [], set()
    for a in container.find_all("a", href=True):
        href = (join_url(base, a["href"]) or "").split("#")[0]
        if not href.startswith(("http://", "https://")) or href in seen:
            continue
        seen.add(href)
        img = a.find("img")
        links.append({"text": clean_text(_plain(a) or (img.get("alt", "") if img else ""), 300), "url": href,
                      "internal": urlsplit(href).hostname == host})
        if len(links) >= MAX_LINKS:
            break
    return links


def is_followable(href: str) -> bool:
    href = href.strip().lower()
    return bool(href) and not href.startswith(("javascript:", "mailto:", "tel:", "#", "data:"))


def page_links(html: str, base: str, selector: str | None = None) -> list[str]:
    """All followable links on the page (for crawling)."""
    soup = BeautifulSoup(html, "lxml")
    base_el = soup.find("base", href=True)
    base = (join_url(base, base_el["href"]) if base_el else None) or base
    els = soup.select(selector) if selector else soup.find_all("a", href=True)
    out = []
    for el in els:
        # a selector may point at the element around the link(s), such as "li.next"
        for a in [el] if el.get("href") else el.find_all("a", href=True):
            if is_followable(a["href"]) and (url := join_url(base, a["href"])):
                out.append(url.split("#")[0])
    return list(dict.fromkeys(out))


# ------------------------------------------------------------------ entry point
# ------------------------------------------------------------------- parsing
MAX_DEPTH = 200
_TAG = re.compile(r"<!--.*?-->|<(script|style|textarea|title)\b.*?</\1\s*>|<(/?)([a-z][a-z0-9]*)[^>]*>", re.I | re.S)
_FORMATTING = frozenset("b big center em font i s small strike strong tt u".split())
_STRUCTURE = frozenset("blockquote dd div dl dt h1 h2 h3 h4 h5 h6 hr li ol p pre table tbody td tfoot th thead tr ul".split())


def parse_html(html: str) -> BeautifulSoup:
    """HTML -> tree, as a browser would read it where that matters. Old pages leave <font> and <b> tags
    open. A browser closes them at the next cell or paragraph, but lxml puts everything that follows
    inside: the next table row ends up in the last cell of this one, and so on, until Python's recursion
    limit stops the extraction."""
    soup = BeautifulSoup(html, "lxml")
    if not _swallowed(soup) and not _too_deep(soup):
        return soup
    soup = BeautifulSoup(_close_formatting(html), "lxml")
    for el in _too_deep(soup):
        _flatten(soup, el)
    return soup


def _swallowed(soup: BeautifulSoup) -> bool:
    """Is there a row, cell, item or paragraph inside an unclosed formatting tag?"""
    for el in soup.find_all(["tr", "td", "th", "li", "dt", "dd", "p"]):
        if el.parent.name in _FORMATTING and (el.name != "p" or el.find_parent("p") is not None):
            return True
    return False


def _too_deep(soup: BeautifulSoup) -> list[Tag]:
    """The elements at MAX_DEPTH that contain further elements."""
    depth = {id(soup): 0}
    out = []
    for el in soup.find_all(True):             # parents come before their children
        d = depth[id(el)] = depth[id(el.parent)] + 1
        if d == MAX_DEPTH and el.find(True) is not None:
            out.append(el)
    return out


def _close_formatting(html: str) -> str:
    """Close formatting tags that are still open where a new cell, row, item or paragraph begins."""
    still_open: list[str] = []

    def fix(m: re.Match) -> str:
        closing, name = m.group(2), (m.group(3) or "").lower()
        if name in _FORMATTING:
            if not closing:
                still_open.append(name)
            elif name in still_open:
                del still_open[len(still_open) - 1 - still_open[::-1].index(name)]
        elif name in _STRUCTURE and still_open:
            before = "".join(f"</{n}>" for n in reversed(still_open))
            still_open.clear()
            return before + m.group(0)
        return m.group(0)
    return _TAG.sub(fix, html)


def _flatten(soup: BeautifulSoup, top: Tag) -> None:
    """Everything inside `top` on one level, in its order: texts, and the innermost elements such as
    links and images, with a paragraph break where a block began."""
    flat: list = []
    for node in list(top.descendants):
        if isinstance(node, Tag):
            if node.name not in _INLINE:
                flat += [soup.new_tag("br"), soup.new_tag("br")]
            if node.find(True) is None:
                flat.append(node)
        elif node.parent.find(True) is not None:
            flat.append(node)
    top.clear()
    for node in flat:
        top.append(node)


def extract_document(html: str, url: str, rendered: bool = False) -> dict:
    full = parse_html(html)                    # untouched: metadata and classification
    meta = extract_metadata(full, url)
    base_el = full.find("base", href=True)
    base = (join_url(url, base_el["href"]) if base_el else None) or url

    work = parse_html(html)
    remove_clutter(work)
    codes = _set_code_aside(work)
    pictures = _number_images(work)
    cleaned_html = _guard_spaces(str(work))
    for img, src in pictures:
        img["src"] = src

    extractor = "heuristic"
    container: Tag | None = None
    if trafilatura is not None:
        try:
            out = trafilatura.extract(
                cleaned_html, url=url, output_format="html", include_tables=True,
                include_images=True, include_links=True, include_formatting=True,
                include_comments=False, favor_recall=True, deduplicate=False,
            )
        except Exception:  # noqa: BLE001
            out = None
        if out:
            out = _fix_inline_code(out.replace(_SPACE_MARK, ""))
            tsoup = BeautifulSoup(out, "lxml")
            for img in tsoup.find_all("img"):
                if (m := _NUMBERED.search(img.get("src") or "")) and int(m[1]) < len(pictures):
                    img["src"] = pictures[int(m[1])][1]
            if len(tsoup.get_text(" ", strip=True)) > 150:
                container = tsoup.body or tsoup
                extractor = "trafilatura"

    # tables as the page has them, for the swap below (before anything else changes the tree)
    originals = [t for t in (parse_table(el) for el in work.find_all("table") if not is_layout_table(el)) if t]
    try:
        records = detect_records(work, base)
    except Exception:  # noqa: BLE001  (an extra, never a reason to lose the page)
        log.exception("Looking for repeated items failed on %s", url)
        records = None
    for el in work.select(_LAYOUT_DROP):
        if not _gone(el) and not (el.name == "aside" and el.find("h1")):
            el.decompose()
    h_main = heuristic_main(work)
    h_links = _content_links(h_main, base)     # before html_to_blocks, which takes nested lists apart
    h_blocks, h_tables, h_images = html_to_blocks(h_main, base)
    h_blocks = _restore_code(h_blocks, codes)

    if container is None:
        blocks, tables, images, links = h_blocks, h_tables, h_images, h_links
    else:
        links = _content_links(container, base)
        blocks, tables, images = html_to_blocks(container, base)
        blocks = _restore_code(blocks, codes)
        if _heuristic_is_better(meta, blocks, tables, h_blocks, h_tables):
            blocks, tables, images, links, extractor = h_blocks, h_tables, h_images, h_links, "heuristic"

    # Trafilatura flattens <caption>/<thead>. Swap each extracted table for the matching
    # table from the original HTML, which keeps the real caption and header row.
    if tables and extractor == "trafilatura":
        for i, t in enumerate(tables):
            cells = {c for r in t["rows"] for c in r if c} | {h for h in t["headers"] if not h.startswith("Column ")}
            best, score = None, 0.0
            for o in originals:
                oc = {c for r in o["rows"] for c in r if c} | set(o["headers"])
                if not oc or not cells:
                    continue
                s = len(cells & oc) / len(cells | oc)
                if s > score:
                    best, score = o, s
            if best and score >= 0.6:
                tables[i] = best

    # images inside non-<img> wrappers can be missed; add og:image as a fallback
    og = meta["metadata"].get("og_image")
    if og and not any(i["src"] == og for i in images):
        images.insert(0, {"src": og, "alt": "Social preview image"})

    headings = [{"level": b["level"], "text": b["text"]} for b in blocks if b["type"] == "heading"]
    words = _words(blocks) + sum(count_words(" ".join(" ".join(r) for r in t["rows"])) for t in tables)

    doc = {
        "source_url": url,
        "title": meta["title"],
        "description": meta["description"],
        "author": meta["author"],
        "published_date": meta["published_date"],
        "language": meta["language"],
        "site_name": meta["site_name"],
        "site_type": None,
        "headings": headings,
        "content": blocks,
        "tables": tables,
        "images": images[:60],
        "links": links,
        "metadata": meta["metadata"],
        "stats": {
            "word_count": words,
            "reading_minutes": max(1, round(words / 230)),
            "headings": len(headings),
            "paragraphs": sum(1 for b in blocks if b["type"] == "paragraph"),
            "tables": len(tables),
            "images": len(images),
            "links": len(links),
        },
        "rendered_with_browser": rendered,
        "extractor": extractor,
        "scraped_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    doc["site_type"], doc["site_type_signals"] = classify(full, url, doc)
    if records:
        # "main": the repeated items are what this page is about, not a menu or a "related posts" box
        probes = records.pop("probes")
        records["main"] = records.pop("words") >= 0.5 * max(1, words) and len(records["rows"]) >= 4 and _in_content(records, probes, doc)
        doc["records"] = records
    if any(t.get("truncated") for t in tables):
        doc["warnings"] = [f"A table on this page has more than {MAX_TABLE_ROWS:,} rows; only the first {MAX_TABLE_ROWS:,} were kept."]
    if records and (more := records.pop("more")):
        doc.setdefault("warnings", []).append(f"This page lists {len(records['rows']) + more:,} items; the first {len(records['rows']):,} are in the "
                                              "Items table.")
    return clean_value(doc)


def _in_content(records: dict, probes: list[str], doc: dict) -> bool:
    """Most of the items are part of the page's content, and look like items: nearly all have a title."""
    def letters(t: str) -> str:
        return re.sub(r"\W+", "", t).lower()
    text = letters(document_text(doc))
    found = sum(bool(n) and n in text for n in (letters(p[:200])[:40] for p in probes))
    return found >= 0.5 * len(probes) and sum(bool(r.get("title")) for r in records["rows"]) >= 0.75 * len(records["rows"])


_SPACE_MARK = "\ue000"
_AFTER_INLINE = re.compile(r"(</(?:a|abbr|b|cite|code|em|font|i|small|span|strong|sub|sup|u)>)\s+(?=[^\s<])")
_BEFORE_INLINE = re.compile(r"(?<=[^\s>])\s+(?=<(?:a|abbr|b|cite|code|em|font|i|small|span|strong|u)\b)")


def _guard_spaces(html: str) -> str:
    """Trafilatura glues words: it joins the text of neighbouring blocks (<div>Price<div>20 is "Price20")
    and trims the space beside a link in a <div>. So block borders get a space, and those beside inline
    tags a mark that it leaves alone. It also takes minutes for a long run of spaces (sloppy templates).
    Code, where spaces matter, is set aside before."""
    html = re.sub(r"\s{100,}", " ", html.replace(_SPACE_MARK, " "))
    html = _BLOCK_TAG.sub(r" \g<0> ", html)
    return _BEFORE_INLINE.sub(f" {_SPACE_MARK}", _AFTER_INLINE.sub(rf"\1{_SPACE_MARK} ", html))


_PRE_ONE_LINE = re.compile(r"<pre>([^<\n]{1,120})</pre>")


def _fix_inline_code(html: str) -> str:
    """Trafilatura emits inline <code> as <pre>, which breaks paragraphs apart. Real code
    blocks come out as nested <pre><pre>…</pre></pre>; single-level one-liners were inline."""
    def repl(m: re.Match) -> str:
        before = html[max(0, m.start() - 40):m.start()].rstrip()
        after = html[m.end():m.end() + 40].lstrip()
        if before.endswith("<pre>") or after.startswith("</pre>"):
            return m.group(0)
        return f"<code>{m.group(1)}</code>"
    return _PRE_ONE_LINE.sub(repl, html)


_MD_LINK = re.compile(r"(?<!\\)\[(?:\\.|[^\]\\]){0,2000}\]\((?:<[^>]*>|[^)]*)\)")


def _solid_words(blocks: list[dict]) -> int:
    """Words that aren't link text: menus and tag clouds count for nothing."""
    n = 0
    for b in blocks:
        for t in (b.get("md") or b.get("items") or []) if b["type"] == "list" else [b.get("md") or b.get("text") or ""]:
            n += count_words(_MD_LINK.sub(" ", t))
    return n


def _heuristic_is_better(meta: dict, t_blocks: list[dict], t_tables: list[dict], h_blocks: list[dict], h_tables: list[dict]) -> bool:
    """Trafilatura is precise on articles but sometimes drops product grids, card layouts and
    tables. Prefer the structural extraction when it holds substantially more real content."""
    og_type = (meta["metadata"].get("og_type") or "").lower()
    is_article = og_type == "article" or any(re.search(r"article|blogposting", t, re.I) for t in meta["metadata"]["json_ld_types"])
    t_words, h_words = _solid_words(t_blocks), _solid_words(h_blocks)
    t_heads = sum(b["type"] == "heading" for b in t_blocks)
    h_heads = sum(b["type"] == "heading" for b in h_blocks)
    if sum(b["type"] == "code" for b in h_blocks) > sum(b["type"] == "code" for b in t_blocks) and h_words <= 2 * t_words + 100:
        return True
    longest_t, longest_h = (max((_words([b]) for b in blocks), default=0) for blocks in (t_blocks, h_blocks))
    if len(t_blocks) <= 2 and len(h_blocks) >= 5 and longest_t > 1.3 * longest_h and 0.8 * _words(t_blocks) <= _words(h_blocks) <= 1.5 * _words(t_blocks):
        return True                                        # the same text, but Trafilatura put it all in one paragraph
    if is_article:
        # What surrounds an article ("more stories") isn't more content, so switch only when text
        # was clearly lost, or a data table was. Thresholds tuned on 181 labelled pages
        # (scrapinghub/article-extraction-benchmark): F1 0.95, no article cut short.
        return h_words > 2 * t_words + 100 or (len(h_tables) > len(t_tables) and h_words <= 1.3 * t_words + 40)
    return h_words > 1.6 * t_words + 40 or len(h_tables) > len(t_tables) or (h_heads >= t_heads + 3 and h_words >= t_words * 0.9)


def _words(blocks: list[dict]) -> int:
    n = 0
    for b in blocks:
        if b["type"] == "list":
            n += sum(count_words(i) for i in b["items"])
        elif "text" in b:
            n += count_words(b["text"])
    return n


def list_items(block: dict, md: bool = False) -> list[tuple[int, str, str]]:
    """[(level, "-" or "3.", text)] of a list block. Documents stored by earlier versions have
    Markdown in `items` and no levels."""
    items = block.get("md") or block["items"] if md else block["items"]
    levels = block.get("levels") or [0] * len(items)
    numbers = block.get("numbers") or [(i + 1 if block["ordered"] else None) for i in range(len(items))]
    return [(lvl, f"{n}." if n is not None else "-", it) for lvl, n, it in zip(levels, numbers, items)]


def document_text(doc: dict, with_tables: bool = True) -> str:
    """Plain-text rendering of a document (used for AI input and TXT export)."""
    lines: list[str] = []
    for b in doc.get("content", []):
        t = b["type"]
        if t == "heading":
            lines.append("\n" + "#" * b["level"] + " " + b["text"])
        elif t == "paragraph":
            lines.append(b["text"])
        elif t == "list":
            lines.extend(f"{'  ' * lvl}{mark} {it}" for lvl, mark, it in list_items(b))
        elif t == "quote":
            lines.append("> " + b["text"])
        elif t == "code":
            lines.append("```\n" + b["text"] + "\n```")
        elif t == "table" and with_tables:
            tb = doc["tables"][b["table"]]
            lines.append(" | ".join(tb["headers"]))
            lines.extend(" | ".join(r) for r in tb["rows"])
    return "\n".join(lines).strip()
