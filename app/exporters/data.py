"""Documents -> CSV / XLSX / JSON / XML."""
from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter
from xml.etree import ElementTree as ET

from ..scraping.extractor import list_items
from ..security import clean_text

_MD_LINK = re.compile(r"(?<!\\)\[((?:\\.|[^\]\\]){0,2000})\]\(<?([^)>\s]*)>?\)")


def _snake(s: str) -> str:
    s = re.sub(r"[^\w]+", "_", s.strip().lower()).strip("_")
    return s or "column"


def _unique(names: list[str]) -> list[str]:
    """Column names without repeats ("total", "total_2"): columns are looked up by name later."""
    used: Counter = Counter()
    out = []
    for n in names:
        used[n] += 1
        cand = n if used[n] == 1 else f"{n}_{used[n]}"
        while cand in out:
            used[n] += 1
            cand = f"{n}_{used[n]}"
        out.append(cand)
    return out


_GROUPED = r"(?:\d{1,3}(?:,\d{3})+|\d{1,3}(?:,\d{2})*,\d{3}|\d+)"        # 1,234,567 or Indian 12,34,567 or plain
_NUMLIKE = re.compile(rf"\s*([-+]?)\s?(?:[$€£₹¥]|Rs\.?)?\s?({_GROUPED})(\.\d+)?\s?%?\s*", re.I)


def _to_number(v: str):  # noqa: ANN202
    """"£1,234.50" -> 1234.5. Codes that only look like numbers stay text: leading zeros (ZIP, phone,
    IDs), more digits than Excel can hold, and lists such as "1,2,3"."""
    m = _NUMLIKE.fullmatch(v) if isinstance(v, str) else None
    if not m:
        return v
    whole, frac = m.group(2).replace(",", ""), m.group(3) or ""
    if (len(whole) > 1 and whole[0] == "0") or len(whole + frac) > 16 or (m.group(1) == "+" and len(whole) > 7):
        return v
    n = float(f"{'-' if m.group(1) == '-' else ''}{whole}{frac}")
    return n if frac else int(n)


def _cell(v) -> str:  # noqa: ANN001
    if v is None:
        return ""
    if isinstance(v, (list, dict)):
        return json.dumps(v, ensure_ascii=False) if isinstance(v, dict) else "; ".join(map(str, v))
    return str(v)


def csv_safe(v: str) -> str:
    """Excel runs a CSV cell that starts with = + - @ as a formula, and this text comes from websites.
    A leading apostrophe makes it plain text; numbers and phone numbers are left alone."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") and not re.fullmatch(r"[-+]?[\d\s().,/%-]*", v):
        return "'" + v
    return v


def csv_bytes(headers: list[str], rows: list[list]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([csv_safe(h) for h in headers])
    w.writerows([csv_safe(v) for v in r] for r in rows)
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def _content_rows(d: dict) -> list[list]:
    """Every block of a page as rows, one per list item, with web addresses in their own column."""
    rows: list[list] = []
    for b in d.get("content", []):
        kind, level, entries = b["type"], b.get("level", ""), []
        if kind == "list":
            mds = b.get("md") or b["items"]
            for (lvl, _, text), md in zip(list_items(b), mds):
                links = [u for _, u in _MD_LINK.findall(md) if u.startswith(("http://", "https://"))]
                entries.append((_MD_LINK.sub(r"\1", text) if "md" not in b else text, links, lvl + 1))
        elif kind == "table":
            t = d["tables"][b["table"]]
            entries.append((f"[table: {len(t['rows'])} rows × {len(t['headers'])} columns]", [], level))
        elif kind == "image":
            entries.append((b.get("alt", ""), [b.get("src", "")], level))
        else:
            entries.append((b.get("text", ""), [u for _, u in _MD_LINK.findall(b.get("md", "")) if u.startswith("http")], level))
        for text, links, lvl in entries:
            rows.append([d["source_url"], d["title"], len(rows) + 1, "list item" if kind == "list" else kind, lvl, text,
                         " ".join(dict.fromkeys(links))])
    return rows


def _main_records(d: dict) -> list[dict]:
    r = d.get("records") or {}
    return r.get("rows", []) if r.get("main") else []


def choose_source(docs: list[dict]) -> str:
    """The most useful sheet for these pages: precise-mode records, else what the pages are mostly
    made of (repeated items or tables), else their text."""
    if any(d.get("rows") for d in docs):
        return "rows"
    in_records = sum(len(_main_records(d)) for d in docs)
    in_tables = sum(len(t["rows"]) for d in docs for t in d.get("tables", []))
    if in_records and in_records >= in_tables:
        return "records"
    return "tables" if in_tables else "content"


def build_tables(docs: list[dict], opts: dict) -> list[dict]:
    """Return named tables [{name, headers, rows}] according to the sheet options."""
    source = opts.get("sheet_source") or "auto"
    if source == "auto":
        source = choose_source(docs)
    norm = opts.get("normalize_tables", True)
    combine = opts.get("combine_pages", True)
    multi = len(docs) > 1
    out: list[dict] = []

    if source in ("rows", "records"):
        per_page = [(d["source_url"], d.get("rows", []) if source == "rows" else (d.get("records") or {}).get("rows", [])) for d in docs]
        cols = list(dict.fromkeys(k for _, rs in per_page for r in rs for k in r))
        # a field of the user's own may be called source_url, too
        page_col = _unique([*cols, "source_url"])[-1]
        rows, seen = [], set()
        for url, rs in per_page:
            for r in rs:
                vals = [_cell(r.get(c)) for c in cols]
                key = tuple(vals)
                if source == "records" and norm and key in seen:      # "featured" items repeat on every page
                    continue
                seen.add(key)
                rows.append(([url] if multi else []) + vals)
        if cols:
            out.append({"name": "Records" if source == "rows" else "Items", "headers": ([page_col] if multi else []) + cols, "rows": rows})
    elif source == "tables":
        groups: dict[tuple, dict] = {}
        n = 0
        for d in docs:
            on_page: set[str] = set()
            for ti, t in enumerate(d.get("tables", [])):
                fingerprint = json.dumps([t["headers"], t["rows"]], ensure_ascii=False)
                if norm and fingerprint in on_page:       # pages often carry a second copy for phones
                    continue
                on_page.add(fingerprint)
                headers = _unique([(_snake(h) if norm else h or f"Column {i + 1}") for i, h in enumerate(t["headers"])])
                key = tuple(headers) if combine else (d["source_url"], ti)
                if key not in groups:
                    n += 1
                    name = (t.get("caption") or f"Table {n}")[:28]
                    groups[key] = {"name": name, "headers": (["source_url"] if multi else []) + headers, "rows": []}
                for r in t["rows"]:
                    vals = [c.strip() for c in r] if norm else r
                    groups[key]["rows"].append(([d["source_url"]] if multi else []) + list(vals))
        # identical rows stay: two equal readings in a measurement table are both data
        out = list(groups.values())
    elif source == "links":
        rows = [[d["source_url"], lk["text"], lk["url"], "yes" if lk["internal"] else "no"]
                for d in docs for lk in d.get("links", [])]
        out.append({"name": "Links", "headers": ["page_url", "link_text", "url", "internal"], "rows": rows})
    else:  # content
        out.append({"name": "Content", "headers": ["page_url", "page_title", "position", "block_type", "heading_level", "text", "links"],
                    "rows": [r for d in docs for r in _content_rows(d)]})

    cols_wanted = [c.strip() for c in opts.get("columns") or [] if c.strip()]
    if cols_wanted:
        for t in out:
            idx = [i for i, h in enumerate(t["headers"])
                   if h in cols_wanted or _snake(h) in {_snake(c) for c in cols_wanted}]
            if idx:
                t["headers"] = [t["headers"][i] for i in idx]
                t["rows"] = [[r[i] if i < len(r) else "" for i in idx] for r in t["rows"]]
    return out or [{"name": "Empty", "headers": ["note"], "rows": [["No data found for this selection."]]}]


def to_csv(docs: list[dict], opts: dict) -> tuple[bytes, list[str]]:
    tables = build_tables(docs, opts)
    warnings = []
    if len(tables) > 1:
        # CSV holds one table: stack them with a table column
        headers = ["table"] + list(dict.fromkeys(h for t in tables for h in t["headers"]))
        rows = []
        for t in tables:
            pos = {h: i for i, h in enumerate(t["headers"])}
            for r in t["rows"]:
                rows.append([t["name"]] + [r[pos[h]] if h in pos and pos[h] < len(r) else "" for h in headers[1:]])
        tables = [{"name": "combined", "headers": headers, "rows": rows}]
        warnings.append("Several tables were combined into one CSV with a 'table' column. Use XLSX to get one sheet per table.")
    return csv_bytes(tables[0]["headers"], tables[0]["rows"]), warnings


def write_sheet(ws, headers: list[str], rows: list[list], numbers: bool = True) -> None:  # noqa: ANN001
    """Fill an empty sheet: header row, data, widths and filter. Text is always stored as text:
    openpyxl would turn a scraped "=HYPERLINK(...)" into a live formula."""
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    def add(n: int, values: list) -> None:
        values = [clean_text(v)[:32000] if isinstance(v, str) else v for v in values]
        ws.append(values)
        for i, v in enumerate(values, 1):
            if isinstance(v, str) and v[:1] in ("=", "#"):          # "#N/A" would become an error value
                ws.cell(n, i).data_type = "s"
    add(1, headers)
    fill, font = PatternFill("solid", fgColor="4F46E5"), Font(bold=True, color="FFFFFF")
    for c in ws[1]:
        c.fill, c.font, c.alignment = fill, font, Alignment(vertical="center")
    for n, r in enumerate(rows, 2):
        add(n, [_to_number(v) if numbers else v for v in r])
    ws.freeze_panes = "A2"
    if rows and headers:
        ws.auto_filter.ref = ws.dimensions
    for i, h in enumerate(headers, 1):
        width = max([len(str(h))] + [len(str(r[i - 1])) for r in rows[:300] if i - 1 < len(r)])
        ws.column_dimensions[get_column_letter(i)].width = min(60, max(10, width + 2))


def _sheet_name(name: str, used: set[str]) -> str:
    """Valid and unique for Excel: 31 characters, no []*?/\\:, no quote at either end, not "History"."""
    base = clean_text(re.sub(r"[\[\]*?/\\:]", " ", name))[:28].strip().strip("'").strip() or "Sheet"
    if base.lower() == "history":
        base = "History table"
    cand, k = base, 2
    while cand.lower() in used:
        cand, k = f"{base[:25]} {k}", k + 1
    used.add(cand.lower())
    return cand


def workbook_tables(docs: list[dict], opts: dict) -> list[dict]:
    """The data sheets of a workbook. Unlike a CSV it has room for everything, so "auto" adds a
    page's tables next to its repeated items (and the other way round)."""
    tables = build_tables(docs, opts)
    if (opts.get("sheet_source") or "auto") == "auto" and (main := choose_source(docs)) != "content":
        for other, present in (("records", any(_main_records(d) for d in docs)), ("tables", any(d.get("tables") for d in docs))):
            if present and other != main:
                tables += build_tables(docs, {**opts, "sheet_source": other, "columns": []})
    return tables


def to_xlsx(docs: list[dict], opts: dict) -> bytes:
    from openpyxl import Workbook

    numbers = opts.get("normalize_tables", True)
    wb = Workbook()
    ws = wb.active
    ws.title = "Overview"
    write_sheet(ws, ["title", "url", "site_type", "author", "published_date", "words", "tables", "images", "links"],
                [[d["title"], d["source_url"], d.get("site_type") or "", d.get("author") or "", d.get("published_date") or "",
                  d["stats"]["word_count"], d["stats"]["tables"], d["stats"]["images"], d["stats"]["links"]] for d in docs], False)
    used = {"overview"}
    tables = workbook_tables(docs, opts)
    for t in tables:
        write_sheet(wb.create_sheet(_sheet_name(t["name"], used)), t["headers"], t["rows"], numbers)
    if opts.get("sheet_source", "auto") != "links" and any(d.get("links") for d in docs):
        write_sheet(wb.create_sheet(_sheet_name("Links", used)), ["page_url", "link_text", "url", "internal"],
                    [[d["source_url"], lk["text"], lk["url"], "yes" if lk["internal"] else "no"]
                     for d in docs for lk in d.get("links", [])], False)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _public_doc(d: dict) -> dict:
    return {k: v for k, v in d.items() if k not in ("site_type_signals",)}


def to_json(docs: list[dict], project: dict) -> bytes:
    return json.dumps({"project": project, "pages": [_public_doc(d) for d in docs]},
                      ensure_ascii=False, indent=2, default=str).encode("utf-8")


_XML_BAD = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _xml_tag(k: str) -> str:
    t = re.sub(r"[^\w.-]", "_", str(k), flags=re.A)          # ASCII only: \w also allows letters XML names don't
    return t if re.match(r"[A-Za-z_]", t) else "_" + t


def _to_xml(parent: ET.Element, key: str, value) -> None:  # noqa: ANN001
    if isinstance(value, dict):
        el = ET.SubElement(parent, _xml_tag(key))
        for k, v in value.items():
            _to_xml(el, k, v)
    elif isinstance(value, list):
        el = ET.SubElement(parent, _xml_tag(key))
        item = "page" if key == "pages" else "row" if key in ("rows",) else "item"
        for v in value:
            _to_xml(el, item, v)
    else:
        el = ET.SubElement(parent, _xml_tag(key))
        el.text = _XML_BAD.sub("", "" if value is None else str(value))


def to_xml(docs: list[dict], project: dict) -> bytes:
    root = ET.Element("distill_export")
    _to_xml(root, "project", project)
    _to_xml(root, "pages", [_public_doc(d) for d in docs])
    ET.indent(root)
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")
