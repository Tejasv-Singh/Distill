"""Standard documents -> Markdown (the editable source for every document format)."""
from __future__ import annotations

import re

from ..scraping.extractor import list_items, md_dest, md_escape

# Rows of one table that go into a document. Longer tables belong in a spreadsheet; the cut is
# announced under the table and in the output's warnings.
MAX_DOC_ROWS = 1000


def slugify(text: str, seen: dict[str, int]) -> str:
    """GitHub-style anchor for a heading, unique within the document."""
    slug = re.sub(r"[^\w\- ]", "", text.lower()).strip().replace(" ", "-") or "section"
    n = seen.get(slug, 0)
    seen[slug] = n + 1
    return f"{slug}-{n}" if n else slug


def _line(t: str) -> str:
    return " ".join(str(t).split())


def _label(text: str) -> str:
    """Link text: brackets inside it would end the link early."""
    return re.sub(r"(?<!\\)([\[\]])", r"\\\1", md_escape(_line(text)))


def _heading(level: int, text: str) -> str:
    # a "#" at the end, as in "Learning C #", would be read as decoration and dropped
    return "#" * level + " " + re.sub(r"(?<=\s)(#+)$", r"\\\1", md_escape(_line(text)))


def _cell_md(s) -> str:  # noqa: ANN001
    return md_escape(_line(s)).replace("|", "\\|")


def table_md(t: dict, max_rows: int = MAX_DOC_ROWS) -> str:
    """A table as Markdown, its text escaped so that every renderer shows it literally."""
    lines = ["| " + " | ".join(_cell_md(h) for h in t["headers"]) + " |", "|" + "---|" * len(t["headers"])]
    lines += ["| " + " | ".join(_cell_md(c) for c in r) + " |" for r in t["rows"][:max_rows]]
    out = ("**" + md_escape(_line(t["caption"])) + "**\n\n" if t.get("caption") else "") + "\n".join(lines)
    if len(t["rows"]) > max_rows:
        out += f"\n\n*First {max_rows:,} of {len(t['rows']):,} rows. Export as XLSX or CSV for the complete table.*"
    return out


def long_table_warnings(docs: list[dict]) -> list[str]:
    n = sum(len(t["rows"]) > MAX_DOC_ROWS for d in docs for t in d.get("tables", []))
    return [f"{n} table(s) have more than {MAX_DOC_ROWS:,} rows, so this document shows the first {MAX_DOC_ROWS:,}. "
            "Export as XLSX or CSV for complete tables."] if n else []


def docs_to_markdown(docs: list[dict], opts: dict) -> str:
    """Faithful conversion (no AI): preserves heading hierarchy, lists, tables, code, images."""
    multi = len(docs) > 1
    title = _line(opts.get("title") or (docs[0]["title"] if not multi else
                                        f"{docs[0].get('site_name') or 'Website'} — {len(docs)} pages")) or "Untitled page"
    headings: list[tuple[int, str]] = [(1, title)]      # every heading in order: gives the contents their anchors
    out: list[str] = []

    def heading(level: int, text: str) -> None:
        headings.append((level, _line(text)))
        out.extend([_heading(level, text), ""])

    intro: list[str] = []
    d0 = docs[0]
    if not multi:
        byline = [f"By {md_escape(_line(d0['author']))}"] if d0.get("author") else []
        if d0.get("published_date"):
            byline.append(str(d0["published_date"])[:10])
        if byline:
            intro += ["*" + " · ".join(byline) + "*", ""]
        intro += [f"Source: <{d0['source_url']}>", ""]
        if d0.get("description"):
            intro += [f"> {md_escape(_line(d0['description']))}", ""]

    if opts.get("include_toc"):
        headings.append((2, "Contents"))

    for d in docs:
        shift = 1 if multi else 0
        page_title = _line(d["title"]) or d["source_url"]
        if multi:
            heading(2, page_title)
            out += [f"Source: <{d['source_url']}>", ""]
        skipped_title = False
        for b in d.get("content", []):
            t = b["type"]
            if t == "heading":
                if not skipped_title and b["level"] == 1 and _line(b["text"]) == page_title:
                    skipped_title = True  # already used as the document/page title
                    continue
                heading(min(6, max(2, b["level"] + shift)), b["text"])
            elif t == "paragraph":
                out += [b.get("md") or md_escape(b["text"], line_start=True), ""]
            elif t == "list":
                out += [f"{'    ' * lvl}{mark} {it}" for lvl, mark, it in list_items(b, md=True)]
                out.append("")
            elif t == "quote":
                out += ["> " + md_escape(_line(b["text"]), line_start=True), ""]
            elif t == "code":
                # a fence longer than any run of backticks inside, so code about Markdown stays whole
                fence = "`" * max(3, 1 + max((len(m) for m in re.findall(r"`+", b["text"])), default=0))
                out += [fence, b["text"], fence, ""]
            elif t == "table" and opts.get("include_tables", True):
                out += [table_md(d["tables"][b["table"]]), ""]
            elif t == "image" and opts.get("include_images", True):
                alt = re.sub(r"[\[\]\\]", "", _line(b.get("alt") or ""))
                out += [f"![{alt}]({md_dest(b['src'])})", ""]
        if d.get("rows"):
            heading(3 if multi else 2, "Extracted records")
            cols = list(dict.fromkeys(k for r in d["rows"] for k in r))
            out += [table_md({"headers": cols, "rows": [[_cell(r.get(c)) for c in cols] for r in d["rows"]]}), ""]

    if opts.get("include_sources", True):
        heading(2, "Sources")
        out += [f"- [{_label(d['title'] or d['source_url'])}]({md_dest(d['source_url'])})" for d in docs]

    toc: list[str] = []
    if opts.get("include_toc"):
        seen: dict[str, int] = {}
        toc = ["## Contents", ""]
        for i, (level, text) in enumerate(headings):
            anchor = slugify(text, seen)
            if i < 2 or level > (4 if multi else 3):    # the title and "Contents" itself; deep levels
                continue
            toc.append(f"{'    ' * max(0, level - 2)}- [{_label(text)}](#{anchor})")
        toc = _close_gaps(toc) + [""]
    md = "\n".join([_heading(1, title), "", *intro, *toc, *out])
    return _collapse_blank_lines(md).strip() + "\n"


def _close_gaps(lines: list[str]) -> list[str]:
    """A list can't jump two levels at once in Markdown (it would become a code block)."""
    out, prev = lines[:2], -1
    for ln in lines[2:]:
        depth = min((len(ln) - len(ln.lstrip())) // 4, prev + 1)
        out.append("    " * depth + ln.lstrip())
        prev = depth
    return out


def _collapse_blank_lines(md: str) -> str:
    """At most one blank line in a row, except inside code."""
    out: list[str] = []
    fence = None
    for ln in md.split("\n"):
        m = re.match(r"^(`{3,})\s*$", ln)
        if m and (fence is None or len(m.group(1)) >= len(fence)):
            fence = m.group(1) if fence is None else None
        if fence is None and not ln.strip() and out and not out[-1].strip():
            continue
        out.append(ln)
    return "\n".join(out)


def _cell(v) -> str:  # noqa: ANN001
    if v is None:
        return ""
    if isinstance(v, list):
        return ", ".join(map(str, v))
    return str(v)
