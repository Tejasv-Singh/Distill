"""Find repeated items on a page (products, datasets, posts, search results) and turn them into
rows, without CSS selectors and without AI.

Idea: items of a listing are siblings built from the same HTML. Group elements by (parent, tag,
class), keep the group that carries the most text, and make one column for each place inside the
items that holds a value. Column names come from the page's own class names where they mean
something ("price_color" -> price), otherwise from what the values look like."""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict

from bs4 import BeautifulSoup, NavigableString, Tag
from bs4.element import PreformattedString

from ..security import clean_text, count_words, join_url

MIN_ITEMS = 3
MAX_ROWS = 5000
MAX_COLUMNS = 15

# never the repeated item itself: running text, table parts (tables are exported as tables), form parts
_NOT_ITEMS = frozenset("p h1 h2 h3 h4 h5 h6 span a b i em strong br hr img code pre tr td th thead tbody tfoot col "
                       "colgroup caption option dt dd label sup sub html body head main nav header footer figure "
                       "figcaption picture source small time abbr blockquote cite q button form ul ol table".split())
_CHROME = frozenset("nav header footer aside".split())
_STATE_WORDS = frozenset("first last odd even active current selected alt open closed new hidden visible left right "
                         "clearfix row col column item li wrapper wrap inner outer container content box block".split())
_PRICE = re.compile(r"(?:[$€£₹¥]|\b(?:Rs\.?|USD|EUR|GBP|INR))\s?\d[\d.,]{0,14}|\d[\d.,]{0,14}\s?(?:[$€£₹¥]|\b(?:USD|EUR|GBP|INR)\b)", re.I)
_DATE = re.compile(r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}[/.]\d{1,2}[/.]\d{2,4}|\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*\.?,?\s+\d{4}|"
                   r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*\.?\s+\d{1,2},?\s+\d{4})\b", re.I)
_BLOCK = re.compile(r"^(address|article|aside|blockquote|dd|div|dl|dt|figure|footer|h[1-6]|header|hr|li|main|nav|ol|p|pre|"
                    r"section|table|tbody|td|tfoot|th|thead|tr|ul)$")
# class-name word -> column name
_MEANING = [(re.compile(p, re.I), name) for p, name in (
    (r"(^|_)(price|cost|amount|mrp)(_|$)", "price"), (r"(^|_)(date|time|published|posted|updated|ago)(_|$)", "date"),
    (r"(^|_)(author|byline|by_?line|user|username|writer|seller|vendor)(_|$)", "author"),
    (r"(^|_)(rating|stars?|score|reviews?)(_|$)", "rating"),
    (r"(^|_)(availability|stock|instock|status)(_|$)", "availability"),
    (r"(^|_)(desc|description|summary|excerpt|snippet|abstract|teaser|notes?|subtitle|tagline)(_|$)", "description"),
    (r"(^|_)(tags?|labels?|badges?|formats?|resources|topics?|keywords?|categor(y|ies))(_|$)", "tags"),
    (r"(^|_)(location|city|address|place)(_|$)", "location"), (r"(^|_)(company|brand|publisher|organi[sz]ation)(_|$)", "company"),
    (r"(^|_)(title|heading|headline|name)(_|$)", "title"))]


def _classes(el: Tag) -> list[str]:
    cls = el.get("class") or []
    return cls if isinstance(cls, list) else [str(cls)]


def _sig(el: Tag) -> str:
    """tag + first class, without numbers ("post-123" and "post-124" are the same kind)."""
    first = next((re.sub(r"\d+", "", c) for c in _classes(el) if re.sub(r"\d+", "", c).strip("-_").lower() not in _STATE_WORDS
                  and re.sub(r"[\d_-]+", "", c)), "")
    return f"{el.name}.{first}" if first else el.name


def _own_text(el: Tag) -> str:
    return " ".join(" ".join(t for t in el.find_all(string=True) if not isinstance(t, PreformattedString)).split())


def _candidates(root: Tag) -> list[list[Tag]]:
    groups: dict[tuple[str, str, str], list[Tag]] = defaultdict(list)
    for el in root.find_all(True):
        if el.name in _NOT_ITEMS or el.name in _CHROME or not isinstance(el.parent, Tag):
            continue
        if any(p.name in _CHROME for p in el.parents):
            continue
        grand = el.parent.parent
        groups[(_sig(grand) if isinstance(grand, Tag) else "", _sig(el.parent), _sig(el))].append(el)
    out = []
    for els in groups.values():
        # real listings have siblings; one-per-parent groups are parts of some other item
        if len(els) >= MIN_ITEMS and Counter(id(e.parent) for e in els).most_common(1)[0][1] >= 2:
            out.append(els)
    return out


def _score(els: list[Tag]) -> tuple[float, int]:
    """(score, words) of a group; 0 when it isn't a listing."""
    texts = [_own_text(e) for e in els[:200]]
    filled = [t for t in texts if t]
    if len(filled) < MIN_ITEMS or len(filled) < 0.7 * len(texts):
        return 0, 0
    if len(set(filled)) < 0.7 * len(filled):               # the same button or label over and over
        return 0, 0
    counts = [count_words(t) for t in filled]
    words = sum(counts)
    avg = words / len(counts)
    if avg > 400 or max(counts) > 0.7 * words:             # sections of one long document
        return 0, 0
    linked = sum(1 for e in els[:200] if e.name == "a" or e.find("a", href=True)) / len(texts)
    priced = sum(1 for t in filled if _PRICE.search(t)) / len(filled)
    if linked < 0.5 and priced < 0.5:
        return 0, 0
    only_link = sum(1 for e, t in zip(els[:200], texts) if (a := e.find("a", href=True)) is not None and _own_text(a) == t) / len(texts)
    if only_link > 0.8 and avg < 4:                        # a menu
        return 0, 0
    headed = sum(1 for e in els[:200] if e.find(["h1", "h2", "h3", "h4", "h5", "h6"])) / len(texts)
    scale = len(els) / len(texts)
    return words * scale * math.log2(len(els) + 1) * (1 + headed + 0.5 * priced), int(words * scale)


def _leaves(item: Tag, base: str) -> list[tuple[str, str, str, Tag]]:
    """Every value in an item: [(path, kind, value, element)], kind = text | link | image | date | class."""
    out: list[tuple[str, str, str, Tag]] = []

    def value(path: str, el: Tag, text: str) -> None:
        a = el if el.name == "a" else el.find("a", href=True)
        if text:
            # the link's title attribute holds the full name when the visible one is shortened ("A Light in the ...")
            full = a.get("title", "").strip() if a is not None and re.search(r"(\.\.\.|…)$", text) else ""
            out.append((path, "text", full or text, el))
        if a is not None and a.get("href"):
            url = join_url(base, a["href"])
            if url and url.startswith(("http://", "https://")):
                out.append((path, "link", url, el))

    def walk(el: Tag, path: str) -> None:
        run: list[str] = []
        for c in el.children:
            if isinstance(c, NavigableString):
                if not isinstance(c, PreformattedString) and c.strip():
                    run.append(str(c))
                continue
            here = f"{path}>{_sig(c)}"
            if c.name == "img":
                src = join_url(base, c.get("src") or c.get("data-src") or "")
                if src and src.startswith(("http://", "https://")):
                    out.append((here, "image", src, c))
                continue
            if c.name == "time" and c.get("datetime"):
                out.append((here, "date", c["datetime"], c))
                continue
            text = _own_text(c)
            if not text:
                # <p class="star-rating Three"></p>: the value is in the class name
                cl = _classes(c)
                if len(cl) >= 2 and not c.find("img"):
                    out.append((f"{path}>{c.name}.{cl[0]}", "class", " ".join(cl[1:]), c))
                for img in c.find_all("img"):
                    walk(img.parent, here)
                    break
                if c.find("a", href=True) is not None and c.find("img"):
                    value(here, c, "")
                continue
            if c.find(_BLOCK) or (len(c.find_all(["a", "span", "time", "img"], recursive=False)) >= 2):
                walk(c, here)
            else:
                for img in c.find_all("img"):
                    src = join_url(base, img.get("src") or img.get("data-src") or "")
                    if src and src.startswith(("http://", "https://")):
                        out.append((here + ">img", "image", src, img))
                value(here, c, text)
        rest = " ".join(" ".join(run).split())
        if len(rest) > 1:
            out.append((path + ">#text", "text", rest, el))
    if item.name == "a":
        value("", item, _own_text(item)) if not item.find(_BLOCK) else walk(item, "")
        if item.find(_BLOCK) and item.get("href") and (u := join_url(base, item["href"])):
            out.append(("", "link", u, item))
    else:
        walk(item, "")
    return out


def _name(kind: str, el: Tag, item: Tag, values: list[str]) -> str:
    if kind in ("image", "date"):
        return kind
    if el.name in ("h1", "h2", "h3", "h4", "h5", "h6") or el.find_parent(re.compile(r"^h[1-6]$")):
        return "title"
    chain, node = [], el
    while node is not None and node is not item and len(chain) < 3:
        chain += [re.sub(r"[^a-z0-9]+", "_", re.sub(r"([a-z])([A-Z])", r"\1_\2", c).lower()).strip("_") for c in _classes(node)]
        node = node.parent
    for c in chain:                                         # closest class name first
        for pattern, name in _MEANING:
            if pattern.search(c):
                return name
    if sum(1 for v in values if _PRICE.search(v) and len(v) < 40) > 0.6 * len(values):
        return "price"
    if sum(1 for v in values if _DATE.search(v) and len(v) < 60) > 0.6 * len(values):
        return "date"
    if kind == "class" and chain:
        return chain[0]
    if sum(len(v.split()) for v in values) / max(1, len(values)) >= 8:
        return "description"
    own = [c for c in chain[:len(_classes(el))] if c and c not in _STATE_WORDS and not re.search(r"\d|^(text|font|col|mt|mb|ml|mr|p|m|d|w|h)_", c)]
    return own[0][:40] if own else "text"


def detect_records(soup: BeautifulSoup, base: str) -> dict | None:
    """{"columns", "rows", "selector", "words", "more"} for the page's main repeated items, or None."""
    root = soup.body or soup
    best, best_score, best_words = None, 0.0, 0
    for els in _candidates(root):
        score, words = _score(els)
        if score > best_score:
            best, best_score, best_words = els, score, words
    if not best:
        return None
    items = best[:MAX_ROWS]
    n = len(items)

    # collect values by place; the same place several times in one item (tags, badges) is joined
    table: dict[tuple[str, str], dict[int, list[str]]] = defaultdict(lambda: defaultdict(list))
    sample: dict[tuple[str, str], Tag] = {}
    for i, item in enumerate(items):
        for path, kind, val, el in _leaves(item, base):
            table[(path, kind)][i].append(val)
            sample.setdefault((path, kind), el)

    columns: list[tuple[str, list[str], str]] = []         # name, values, kind
    for key, cells in table.items():
        if len(cells) < max(2, 0.3 * n):
            continue
        vals = ["; ".join(dict.fromkeys(cells.get(i, []))) for i in range(n)]
        filled = [v for v in vals if v]
        name = _name(key[1], sample[key], items[0], filled)
        meaningful = name in ("price", "date", "availability", "author", "rating", "company", "location", "tags")
        if len(set(filled)) == 1 and n >= 4 and not meaningful:
            continue                                        # "Add to basket", "Read more"
        if any(vals == c[1] for c in columns):
            continue
        columns.append((name, vals, key[1]))
    texts = [c for c in columns if c[2] != "link"]
    links = [c for c in columns if c[2] == "link"]
    if not texts:
        return None

    # the title: a heading, else the first linked text, else the first text
    ti = next((i for i, c in enumerate(texts) if c[0] == "title"), None)
    if ti is None:
        distinct = [i for i, c in enumerate(texts) if c[2] == "text" and c[0] not in ("price", "date", "rating", "availability")
                    and len({v for v in c[1] if v}) > 0.6 * n]
        ti = distinct[0] if distinct else None
    ordered: list[tuple[str, list[str]]] = []
    if ti is not None:
        ordered.append(("title", texts[ti][1]))
    if links:
        ordered.append(("link", max(links, key=lambda c: len({v for v in c[1] if v}))[1]))
    rank = {"description": 0, "price": 1, "date": 2, "author": 3, "rating": 4, "availability": 5}
    rest = sorted((c for i, c in enumerate(texts) if i != ti), key=lambda c: (c[0] == "image", rank.get(c[0], 6)))
    ordered += [(c[0], c[1]) for c in rest]

    used: Counter = Counter()
    final: list[tuple[str, list[str]]] = []
    for name, vals in ordered[:MAX_COLUMNS]:
        used[name] += 1
        final.append((name if used[name] == 1 else f"{name}_{used[name]}", vals))
    if len(final) < 2:                                      # a plain list of texts says no more than the content
        return None
    rows = [{name: clean_text(vals[i], 5000) or None for name, vals in final} for i in range(n)]
    rows = [r for r in rows if sum(v is not None for v in r.values()) >= 1]
    if len(rows) < MIN_ITEMS:
        return None
    return {"columns": [name for name, _ in final], "rows": rows, "selector": _sig(best[0]), "words": best_words,
            "more": len(best) - len(items)}
