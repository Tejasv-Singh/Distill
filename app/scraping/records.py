"""Find repeated items on a page (products, datasets, posts, search results) and turn them into
rows, without CSS selectors and without AI.

Idea: items of a listing are siblings built from the same HTML. Group elements by (parent, tag,
class), keep the group that carries the most text, and make one column for each place inside the
items that holds a value. Column names come from the page's own class names where they mean
something ("price_color" -> price), otherwise from what the values look like."""
from __future__ import annotations

import heapq
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from bs4 import BeautifulSoup, NavigableString, Tag
from bs4.element import PreformattedString

from ..security import clean_text, count_words, join_url

MIN_ITEMS = 3
MAX_ROWS = 5000
MAX_COLUMNS = 15
_HEADINGS = ["h1", "h2", "h3", "h4", "h5", "h6"]

# never the repeated item itself: running text, table parts (tables are exported as tables), form parts
_NOT_ITEMS = frozenset("p h1 h2 h3 h4 h5 h6 span b i em strong br hr img code pre tr td th thead tbody tfoot col "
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
    (r"(^|_)(sub_?title|sub_?heading|sub_?headline|tagline)(_|$)", "subtitle"),
    (r"(^|_)(desc|description|summary|excerpt|snippet|abstract|teaser|notes?)(_|$)", "description"),
    (r"(^|_)(tags?|labels?|badges?|formats?|resources|topics?|keywords?|categor(y|ies))(_|$)", "tags"),
    (r"(^|_)(location|city|address|place)(_|$)", "location"), (r"(^|_)(company|brand|publisher|organi[sz]ation)(_|$)", "company"),
    (r"(^|_)(title|heading|headline|name)(_|$)", "title"))]

_KNOWN = frozenset([*(name for _, name in _MEANING), "old_price", "image"])
_FACTS = _KNOWN - {"title", "subtitle", "description", "image"}
_WAS_PRICE = re.compile(r"(^|_)(old|was|original|compare|before|mrp|strike\w*|crossed|list_price)(_|$)")
_STRUCK = ["del", "s", "strike"]
# class names that say how something looks ("text-muted", "col-9", "mr-3"), not what it is
_LOOKS = re.compile(r"^(text|font|col|row|m[trblxy]?|p[trblxy]?|d|w|h|f|fs|fw|lh|bg|color|flex|align|justify|border|rounded|shadow|space|gap|grid|"
                    r"float|pull|display|is|has|js|no|css|sc|jsx|order|overflow|opacity|inline|self|items|link|btn|button|sr|visually|screen|hidden)(_|$)")
_VAGUE = _STATE_WORDS | frozenset("value text label link main regular sale final info body number count amount name".split())
# made of words, unlike the names that build tools generate ("KzDlHZ", "css-1x2y3z", "_4b5DiR")
_WORDS = re.compile(r"(?:[a-z]{1,2}[-_]+)?[A-Z]?[a-z]{2,}(?:[A-Z][a-z]+|[-_]+[A-Za-z][a-z]+)*$")
# texts for screen readers, often a copy of what everyone sees ("Original price was: ₹3,999")
_UNSEEN = re.compile(r"(^|[\s_-])(sr[_-]?only|screen[_-]?reader|visually[_-]?hidden|off[_-]?screen|assistive|show[_-]for[_-]sr|a11y)([\s_-]|$)", re.I)

_LAZY_ATTRS = ("data-src", "data-original", "data-lazy-src", "data-lazy", "data-hi-res-src")
# files shown until the real picture is there; and those that never are a picture
_STAND_IN = re.compile(r"(placeholder|spacer|blank|loading|loader|lazy|missing|fallback|transparent|dummy|no-?image|1x1)[\w-]*\.(gif|png|svg)", re.I)
_NOTHING = re.compile(r"/(placeholder|spacer|space|blank|clear|leer|pixel|transparent|missing-image|no-?image|1x1)\.(gif|png|svg)$", re.I)


def image_src(img: Tag) -> str:
    """The real address of an image, also when a script would only load it on scroll."""
    lazy = next((img[a] for a in _LAZY_ATTRS if re.match(r"(?!data:)\S*[/.]", str(img.get(a) or ""), re.I)), None)
    if lazy:
        return lazy
    src = img.get("src") or ""
    srcset = img.get("data-srcset")
    if not srcset and (not src or src.startswith("data:") or _STAND_IN.search(src)):
        srcset = img.get("srcset")
        if not srcset and img.parent and img.parent.name == "picture":
            srcset = next((v for s in img.parent.find_all("source") if (v := s.get("srcset") or s.get("data-srcset"))), None)
    # "small.jpg 300w, big.jpg 900w": the biggest one, within reason. Addresses may contain commas themselves.
    choices = [(float(size) if re.fullmatch(r"\d+(\.\d+)?", size) else 1.0, address) for address, size in
               re.findall(r"([^\s,]\S*?)(?:\s+([\d.]{1,8})[wx])?\s*(?:,\s|,?\s*$)", (srcset or "")[:20_000])]
    if choices:
        fitting = [c for c in choices if c[0] <= 1600]
        src = max(fitting, key=lambda c: c[0])[1] if fitting else min(choices, key=lambda c: c[0])[1]
    return "" if src.startswith("data:") or _NOTHING.search(src) else src


def image_url(base: str, img: Tag) -> str | None:
    """The complete web address of an image, or None ("//:0" and "about:blank" stand for "none yet")."""
    src = image_src(img)
    url = join_url(base, src) if src else None
    return url if url and re.match(r"https?://[^/:?#]", url, re.I) else None


def _classes(el: Tag) -> list[str]:
    cls = el.get("class") or []
    return cls if isinstance(cls, list) else [str(cls)]


def _sig(el: Tag) -> str:
    """tag + first class, without numbers ("post-123" and "post-124" are the same kind)."""
    first = next((re.sub(r"\d+", "", c) for c in _classes(el) if re.sub(r"\d+", "", c).strip("-_").lower() not in _STATE_WORDS
                  and re.sub(r"[\d_-]+", "", c)), "")
    return f"{el.name}.{first}" if first else el.name


def _own_text(el: Tag) -> str:
    text = " ".join(" ".join(t for t in el.find_all(string=True) if not isinstance(t, PreformattedString)).split())
    return re.sub(r"(?<=[$€£₹¥]) (?=\d)", "", text)          # <span>₹</span>499


def _unseen(el: Tag) -> bool:
    """Is all the text of an element meant for screen readers only, or a copy hidden from them?"""
    while True:
        if el.get("aria-hidden") == "true" or _UNSEEN.search(" ".join(_classes(el))):
            return True
        parts = [c for c in el.children if (_own_text(c) if isinstance(c, Tag) else c.strip())]
        if len(parts) != 1 or not isinstance(parts[0], Tag):
            return False
        el = parts[0]


def _wrapped(el: Tag) -> Tag | None:
    """The block that is all a block holds, when the outer one adds no meaning of its own."""
    if el.name not in ("div", "section") or len(_classes(el)) > 1:
        return None
    inner = None
    for c in el.children:
        if isinstance(c, Tag):
            if inner is not None or not _BLOCK.match(c.name):
                return None
            inner = c
        elif c.strip() and not isinstance(c, PreformattedString):
            return None
    return inner


def _leads_away(a: Tag | None) -> bool:
    """A link to another page, not to a place on this one ("#top") or to a script."""
    return a is not None and bool(re.match(r"\s*(?!#|javascript:|mailto:|tel:)\S", a.get("href") or "", re.I))


def _title_is_link(item: Tag, text: str) -> bool:
    """The item's heading, or else its first words, lead to a page: an entry of a list, not a section of a text."""
    if item.name == "a":
        return True
    heading = item.find(_HEADINGS)
    if heading is not None:
        return any(_leads_away(a) for a in heading.find_all("a")) or _leads_away(heading.find_parent("a"))
    first = next((a for a in item.find_all("a", href=True) if _leads_away(a) and _own_text(a)), None)
    return first is not None and text.startswith(_own_text(first))


def _is_card(a: Tag) -> bool:
    """A link that wraps a whole item (picture, title, price), not just words."""
    return bool(a.get("href")) and (a.find(_BLOCK) is not None or sum(1 for c in a.find_all(True, recursive=False) if _own_text(c)) >= 2)


def _on_its_own(pattern: re.Pattern, item: Tag, text: str) -> bool:
    """A price or date in an element of its own, not one mentioned in a sentence."""
    return bool(pattern.search(text)) and any(len(t) < 60 and pattern.search(t) for t in map(_own_text, item.find_all(lambda el: el.name != "a")))


def _candidates(root: Tag) -> list[list[Tag]]:
    groups: dict[tuple[str, str, str], list[Tag]] = defaultdict(list)
    for el in root.find_all(True):
        if el.name in _NOT_ITEMS or el.name in _CHROME or not isinstance(el.parent, Tag):
            continue
        if el.name == "a" and not _is_card(el):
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


def _fields(els: list[Tag]) -> int:
    """How many short values (name, place, year) nearly all items have at the same place inside them."""
    few = els[:12]
    seen: dict[str, dict[int, str]] = defaultdict(dict)
    for i, e in enumerate(few):
        for path, kind, val, _ in _leaves(e, ""):
            if kind in ("text", "date") and path:
                seen[path][i] = f"{seen[path][i]}; {val}" if i in seen[path] else val
    return sum(1 for cells in seen.values() if len(cells) >= 0.7 * len(few) and len(set(cells.values())) > 1
               and sum(len(v.split()) for v in cells.values()) < 8 * len(cells))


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
    if avg > 400 or max(counts) > max(0.4, min(0.7, 2.5 / len(counts))) * words:     # one long text and what's around it
        return 0, 0
    linked = sum(1 for e in els[:200] if e.name == "a" or any(_leads_away(a) for a in e.find_all("a", href=True))) / len(texts)
    priced = sum(1 for t in filled if _PRICE.search(t)) / len(filled)
    if linked < 0.5 and priced < 0.5 and _fields(els) < 3:
        return 0, 0
    if avg > 40:                                           # running text: posts and reviews, or parts of an article?
        def share(test) -> float:  # noqa: ANN001
            return sum(1 for e, t in zip(els[:200], texts) if test(e, t)) / len(texts)
        priced = share(lambda e, t: _on_its_own(_PRICE, e, t))
        if (priced < 0.5 and share(_title_is_link) < 0.5 and _fields(els) < 3
                and share(lambda e, t: e.find("time") is not None or _on_its_own(_DATE, e, t)) < 0.5):
            return 0, 0
    only_link = sum(1 for e, t in zip(els[:200], texts) if e.name == "a" or ((a := e.find("a", href=True)) is not None and _own_text(a) == t)) / len(texts)
    headed = sum(1 for e in els[:200] if e.find(_HEADINGS)) / len(texts)
    if only_link > 0.8 and avg < 4 and priced < 0.5 and headed < 0.5:      # a menu
        return 0, 0
    scale = len(els) / len(texts)
    return words * scale * math.log2(len(els) + 1) * (1 + headed + 0.5 * priced), int(words * scale)


def _leaves(item: Tag, base: str) -> list[tuple[str, str, str, Tag]]:
    """Every value in an item: [(path, kind, value, element)], kind = text | link | image | date | class."""
    out: list[tuple[str, str, str, Tag]] = []
    unseen: list[int] = []                                      # positions in out

    def value(path: str, el: Tag, text: str, hidden: bool) -> None:
        a = el if el.name == "a" else el.find("a", href=True)
        if text:
            if hidden or _unseen(el):
                unseen.append(len(out))
            # the link's title attribute holds the full name when the visible one is shortened ("A Light in the ...")
            full = a.get("title", "").strip() if a is not None and re.search(r"(\.\.\.|…)$", text) else ""
            out.append((path, "text", full or text, el))
        if a is not None:
            link(path, a, el)

    def link(path: str, a: Tag, el: Tag) -> None:
        url = join_url(base, a["href"]) if _leads_away(a) else None
        if url and url.startswith(("http://", "https://")):
            out.append((path, "link", url, el))

    def image(path: str, img: Tag) -> None:
        if src := image_url(base, img):
            out.append((path, "image", src, img))

    def walk(el: Tag, path: str, hidden: bool = False) -> None:
        run: list[str] = []
        hidden = hidden or el.get("aria-hidden") == "true" or bool(_UNSEEN.search(" ".join(_classes(el))))
        for c in el.children:
            if isinstance(c, NavigableString):
                if not isinstance(c, PreformattedString) and c.strip():
                    run.append(str(c))
                continue
            here = f"{path}>{_sig(c)}"
            while (inner := _wrapped(c)) is not None:           # <div><div><div>...: go to what they hold
                c = inner
                here = f"{here}>{_sig(c)}"
            if c.name == "img":
                image(here, c)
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
                if (img := c.find("img")) is not None:
                    walk(img.parent, here)
                value(here, c, "", False)                       # <a href="..."><img></a>, or a link stretched over the item
                continue
            own = count_words(" ".join(t for t in c.find_all(string=True, recursive=False) if not isinstance(t, PreformattedString)))
            # several parts ("by <a>Ann</a> <span>3 May</span>"), unless they are words of one sentence
            parts = c.find_all(["a", "span", "time", "img", "del", "ins", "s"], recursive=False)
            if c.find(_BLOCK) or (own < 8 and (len(parts) >= 2 or c.find(_STRUCK))):
                walk(c, here, hidden)
                if c.name == "a":
                    link(here, c, c)
            else:
                for img in c.find_all("img"):
                    image(here + ">img", img)
                value(here, c, text, hidden)
        rest = " ".join(" ".join(run).split())
        if len(rest) > 1:
            out.append((path + ">#text", "text", rest, el))
    walk(item, "")
    if item.name == "a":
        link("", item, item)
    if unseen:
        texts = {i: _letters(v) for i, (_, kind, v, _) in enumerate(out) if kind == "text"}
        copies = {i for i in unseen if any(t == texts[i] or (len(t) >= 4 and t in texts[i]) or (len(texts[i]) >= 4 and texts[i] in t)
                                           for j, t in texts.items() if j not in unseen or j < i)}
        out = [leaf for i, leaf in enumerate(out) if i not in copies]
    return out


def _letters(text: str) -> str:
    return re.sub(r"\W+", "", text).lower()


def _words_of(class_name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", re.sub(r"([a-z])([A-Z])", r"\1_\2", class_name).lower()).strip("_")


def _part(class_name: str, item: Tag) -> str:
    """What a class name says about an element, without the name of the item it is in: "post-summary--title" in
    a "post-summary" -> title; "teaser__duration" -> duration; but "price__value" -> price_value."""
    for block in _classes(item):
        if class_name.startswith(block) and class_name[len(block):][:1] in ("-", "_"):
            class_name = class_name[len(block):].lstrip("-_") or class_name
    last = _words_of(class_name.split("__")[-1])
    return last if last and last.split("_")[0] not in _VAGUE else _words_of(class_name)


def _meaning(words: str, values: list[str]) -> str | None:
    for pattern, name in _MEANING:
        # ("Regular price" is a label, "Original price was: ₹3,999" a sentence)
        if pattern.search(words) and (name != "price" or sum(bool(re.search(r"\d", v)) and len(_PRICE.sub("", v)) < 20 for v in values) >= 0.5 * len(values)):
            return name
    return None


def _itemprop(el: Tag) -> str:
    """schema.org's name for a value: <span itemprop="programmingLanguage">."""
    prop = el.get("itemprop") or next((c["itemprop"] for c in el.find_all(itemprop=True)), "")
    return _words_of((prop if isinstance(prop, str) else " ".join(prop)).split(" ")[0]) if prop else ""


def _name(kind: str, el: Tag, item: Tag, values: list[str]) -> str:
    """The column name for the values found at one place of the items, "" for values that mean nothing."""
    if kind in ("image", "date"):
        return kind
    chain: list[list[str]] = []                             # classes of the element and of what it is in
    node = el
    while node is not None and node is not item and len(chain) < 3:
        chain.append(_classes(node))
        node = node.parent
    mine = chain[0] if chain else []                        # (none for text directly in the item)
    prop = _itemprop(el) if el is not item else ""
    name = _meaning(prop, values) if prop else None
    for depth, classes in enumerate(chain if name is None else []):         # closest class name first
        name = next((m for c in classes if (m := _meaning(_part(c, item), values))), None)
        # what it is in says less: a "teaser" holds more than descriptions
        if name and (name in _FACTS or not any(chain[:depth])):
            break
        name = None
    if kind == "class":                                     # <p class="star-rating Three">
        return name or ""
    if name not in _FACTS and sum(1 for v in values if _PRICE.search(v) and len(_PRICE.sub("", v).strip()) < 16) > 0.6 * len(values):
        name = "price"
    if name == "price" and (el.name in _STRUCK or el.find_parent(_STRUCK) or el.find(_STRUCK) or any(_WAS_PRICE.search(_words_of(c)) for c in mine)):
        return "old_price"
    if name not in _FACTS and name != "subtitle" and _level(el) < 7:
        return "title"
    if name:
        return name
    if sum(1 for v in values if _DATE.search(v) and len(v) < 60) > 0.6 * len(values):
        return "date"
    if sum(len(v.split()) for v in values) / max(1, len(values)) >= 8:
        return "description"
    own = [words for c in mine if _WORDS.match(c) and (words := _part(c, item)) not in _STATE_WORDS and not _LOOKS.match(words)]
    return (prop or (own[0] if own else "text"))[:40]


def _level(el: Tag) -> int:
    """1-6 inside a heading, else 7."""
    heading = el if el.name in _HEADINGS else el.find_parent(_HEADINGS)
    return int(heading.name[1]) if heading is not None else 7


def _amount(text: str) -> float | None:
    """12499.0 for "₹12,499"; None when there's more to it ("₹40 delivery", "-₹500", "₹99/kg")."""
    m = re.fullmatch(r"(?:[$€£₹¥]|Rs\.?|USD|EUR|GBP|INR)?\s*(\d[\d.,\s]{0,14})\s*(?:[$€£₹¥]|USD|EUR|GBP|INR)?", text.strip(), re.I)
    if not m:
        return None
    digits = m[1].strip(" .,")
    cents = re.search(r"[.,](\d{1,2})$", digits)
    whole = re.sub(r"\D", "", digits[:cents.start()] if cents else digits)
    return float(f"{whole or 0}.{cents[1] if cents else 0}")


@dataclass
class _Column:
    name: str
    kind: str
    paths: list[str]            # places inside the item
    cells: dict[int, str]       # item number -> value
    level: int                  # of the heading it is in


def _mark_old_price(columns: list[_Column]) -> None:
    """Of two prices in an item, the higher one is what it cost before the discount."""
    prices = [c for c in columns if c.name == "price" and c.kind == "text"]
    for c in prices:
        pairs = [(_amount(c.cells[i]), max(others)) for i in c.cells
                 if (others := [a for o in prices if o is not c and i in o.cells and (a := _amount(o.cells[i])) is not None])]
        above = sum(1 for own, other in pairs if own is not None and own > other)
        below = sum(1 for own, other in pairs if own is None or own < other)
        if len(pairs) >= 2 and above >= 0.5 * len(pairs) and below <= 0.1 * len(pairs):
            c.name = "old_price"
            return


def _table_cells(leaves: list[list[tuple[str, str, str, Tag]]], item: Tag) -> dict[str, int]:
    """{path: how many} for places that hold the same number of short values in (nearly) every item:
    <div class="cell">Lamp</div><div class="cell">30 cm</div><div class="cell">2 kg</div>."""
    seen: dict[str, list[list[str]]] = defaultdict(list)
    sample: dict[str, Tag] = {}
    for values in leaves:
        here: dict[str, list[str]] = defaultdict(list)
        for path, kind, val, el in values:
            if kind in ("text", "date"):
                here[path].append(val)
                sample.setdefault(path, el)
        for path, vals in here.items():
            seen[path].append(vals)
    out = {}
    for path, rows in seen.items():
        size, often = Counter(len(r) for r in rows).most_common(1)[0]
        flat = [v for r in rows for v in r]
        if 2 <= size <= 12 and len(rows) >= max(3, 0.5 * len(leaves)) and often >= 0.9 * len(rows) \
                and sum(len(v.split()) for v in flat) < 8 * len(flat) and _name("text", sample[path], item, flat) != "tags":
            out[path] = size
    return out


def detect_records(soup: BeautifulSoup, base: str) -> dict | None:
    """{"columns", "rows", "selector", "words", "more", "probes"} for the page's main repeated items, or None.
    Probes: the longest text of each of the first items, as the page shows it."""
    scored = [(els, *_score(els)) for els in _candidates(soup.body or soup)]
    for els, _, words in heapq.nlargest(5, (x for x in scored if x[1]), key=lambda x: x[1]):
        if (found := _rows(els, base)) is not None:
            columns, rows = found
            probes = [max((t for t in e.find_all(string=True) if not isinstance(t, PreformattedString)), key=len, default="") for e in els[:100]]
            return {"columns": columns, "rows": rows, "selector": _sig(els[0]), "words": words, "more": max(0, len(els) - MAX_ROWS), "probes": probes}
    return None


def _rows(els: list[Tag], base: str) -> tuple[list[str], list[dict]] | None:
    """The table (columns, rows) of a group of items, or None when they have too little in common."""
    items = els[:MAX_ROWS]
    n = len(items)

    # collect values by place; the same place several times in one item (tags, badges) is joined,
    # unless the items are the rows of a table built from <div>s
    leaves = [_leaves(item, base) for item in items]
    cells_of = _table_cells(leaves, items[0])
    table: dict[tuple[str, str], dict[int, list[str]]] = defaultdict(lambda: defaultdict(list))
    sample: dict[tuple[str, str], Tag] = {}
    for i, values in enumerate(leaves):
        order: dict[str, dict[int, int]] = defaultdict(dict)
        for path, kind, val, el in values:
            if path in cells_of:
                nth = order[path].setdefault(id(el), len(order[path]))
                path = f"{path}[{min(nth, cells_of[path] - 1)}]"
            table[(path, kind)][i].append(val)
            sample.setdefault((path, kind), el)

    places = []
    for (path, kind), cells in table.items():
        vals = {i: "; ".join(dict.fromkeys(v)) for i, v in cells.items()}
        if name := _name(kind, sample[(path, kind)], items[0], list(vals.values())):
            places.append(_Column(name, kind, [path], vals, _level(sample[(path, kind)])))
    _mark_old_price(places)
    found: list[_Column] = []
    for c in places:
        # one thing under different markup ("price", but "sale-price" on some items) never occurs twice in an item
        twin = next((o for o in found if o.name == c.name and o.kind == c.kind != "link" and c.name != "text" and not o.cells.keys() & c.cells.keys()), None)
        if twin:
            twin.cells.update(c.cells)
            twin.paths += c.paths
        else:
            found.append(c)
    if not any(c.name == "price" for c in found) and (was := [c for c in found if c.name == "old_price"]):
        max(was, key=lambda c: len(c.cells)).name = "price"     # the only price there is

    texts: list[_Column] = []
    fullest = {c.name: c for c in sorted(found, key=lambda c: len(c.cells)) if c.kind != "link"}
    for c in found:
        # "Out of stock" matters even when it's on one item in twenty
        if c.kind == "link" or len(c.cells) < (0.05 * n if c.name in _FACTS and fullest[c.name] is c else max(2, 0.3 * n)):
            continue
        distinct = set(c.cells.values())
        if len(distinct) == 1 and n >= 4:                   # "Add to basket", "Read more"; and labels: "Tags:", "Price"
            only = next(iter(distinct)).strip()
            if c.name not in _FACTS or only.endswith(":") or only.lower().rstrip("s") == c.name.rstrip("s"):
                continue
        same = next((t for t in texts if t.cells == c.cells), None)
        if same is None:
            texts.append(c)
        elif (c.level, c.name not in _KNOWN) < (same.level, same.name not in _KNOWN):     # the same text twice: keep the better name
            texts[texts.index(same)] = c
    if not texts:
        return None

    # the title: the highest heading, else the first linked text, else the first text
    titles = [c for c in texts if c.name == "title"]
    title = min((c for c in titles if len(c.cells) >= 0.8 * max(len(t.cells) for t in titles)), key=lambda c: c.level) if titles else next(
        (c for c in texts if c.kind == "text" and c.name not in _FACTS - {"company", "location", "tags", "author"} and len(set(c.cells.values())) > 0.6 * n), None)
    ordered: list[tuple[str, dict[int, str]]] = [("title", title.cells)] if title else []

    def rank_link(c: _Column) -> tuple[bool, bool, int]:
        """The title's own link, then a place with one link per item (not a list of tags), then the most varied."""
        around = title is not None and any(p == t or p == "" or t.startswith(p + ">") or p.startswith(t + ">") for p in c.paths for t in title.paths)
        return around, sum("; " not in v for v in c.cells.values()) >= 0.8 * len(c.cells), len(set(c.cells.values()))
    links = sorted((c for c in found if c.kind == "link" and (len(c.cells) >= max(2, 0.3 * n) or rank_link(c)[0])), key=rank_link, reverse=True)
    if links:
        ordered.append(("link", {i: next((c.cells[i] for c in links if i in c.cells), "") for i in range(n)}))
    rank = {"subtitle": 0, "description": 1, "price": 2, "old_price": 3, "date": 4, "author": 5, "rating": 6, "availability": 7}
    ordered += [(c.name, c.cells) for c in sorted((c for c in texts if c is not title), key=lambda c: (c.name == "image", rank.get(c.name, 8)))]
    # a plain list of texts says no more than the content; parts of a page's layout have nothing in common
    if sum(1 for _, cells in ordered if sum(bool(v) for v in cells.values()) >= 0.5 * n) < 2:
        return None

    used: Counter = Counter()
    final: list[tuple[str, dict[int, str]]] = []
    for name, vals in ordered[:MAX_COLUMNS]:
        used[name] += 1
        final.append((name if used[name] == 1 else f"{name}_{used[name]}", vals))
    rows = [{name: clean_text(vals.get(i, ""), 5000) or None for name, vals in final} for i in range(n)]
    rows = [r for r in rows if any(v is not None for v in r.values())]
    return ([name for name, _ in final], rows) if len(rows) >= MIN_ITEMS else None
