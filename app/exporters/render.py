"""Markdown -> HTML / PDF / DOCX / PPTX / TXT."""
from __future__ import annotations

import asyncio
import contextlib
import html as htmllib
import io
import logging
import re
import textwrap
from datetime import date

from markdown_it import MarkdownIt

from ..scraping.fetcher import Fetcher
from .document_md import slugify
from .mdparse import image_srcs, inline_runs, parse, runs_text
from .pdf_basic import render_pdf_basic, split_wide

log = logging.getLogger("distill")

_md_html = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": True}).enable(["table", "strikethrough"])

ACCENT = (79, 70, 229)  # indigo-600

PRINT_CSS = """
@page { size: A4; margin: 22mm 18mm; }
* { box-sizing: border-box; }
body { font: 11pt/1.6 "Inter", "Segoe UI", system-ui, -apple-system, sans-serif; color: #1f2328; max-width: 760px; margin: 40px auto; padding: 0 20px; }
h1 { font-size: 24pt; line-height: 1.2; margin: 0 0 12px; letter-spacing: -0.02em; }
h2 { font-size: 16pt; margin: 28px 0 8px; padding-bottom: 4px; border-bottom: 1px solid #e5e7eb; }
h3 { font-size: 13pt; margin: 20px 0 6px; }
h4, h5, h6 { font-size: 11pt; margin: 16px 0 4px; }
p { margin: 0 0 10px; }
a { color: #4f46e5; text-decoration: none; }
blockquote { margin: 12px 0; padding: 8px 14px; border-left: 3px solid #4f46e5; background: #f5f5ff; color: #374151; }
code { font: 9.5pt/1.4 "JetBrains Mono", Consolas, monospace; background: #f3f4f6; padding: 1px 4px; border-radius: 4px; }
pre { background: #0f172a; color: #e2e8f0; padding: 12px 14px; border-radius: 8px; overflow-x: auto; white-space: pre-wrap; }
pre code { background: none; color: inherit; padding: 0; }
table { border-collapse: collapse; width: 100%; margin: 12px 0 16px; font-size: 9.5pt; page-break-inside: auto; }
th, td { border: 1px solid #e5e7eb; padding: 6px 8px; text-align: left; vertical-align: top; }
th { background: #f9fafb; font-weight: 600; }
tr { page-break-inside: avoid; }
img { max-width: 100%; height: auto; border-radius: 6px; margin: 8px 0; }
hr { border: 0; border-top: 1px solid #e5e7eb; margin: 20px 0; }
ul, ol { padding-left: 22px; margin: 0 0 10px; }
li { margin: 2px 0; }
.meta { color: #6b7280; font-size: 9pt; margin-bottom: 24px; }
"""


def first_title(md: str, fallback: str = "Document") -> str:
    m = re.search(r"(?m)^# (.+)$", md)
    blocks = parse(m.group(0)) if m else []       # through the parser: "\\_\\_init\\_\\_" is __init__
    return (runs_text(blocks[0]["runs"]).strip() if blocks and "runs" in blocks[0] else "") or fallback


def render_html(md: str, opts: dict) -> str:
    tokens = _md_html.parse(md)
    seen: dict[str, int] = {}
    for i, t in enumerate(tokens):
        if t.type == "heading_open":       # anchors for the table of contents
            t.attrSet("id", slugify(runs_text(inline_runs(tokens[i + 1])), seen))
        elif t.type == "inline" and not opts.get("include_images", True):
            t.children = [c for c in t.children or [] if c.type != "image"]
    body = _md_html.renderer.render(tokens, _md_html.options, {})
    body = re.sub(r'<a href="(?!#)', '<a rel="noopener noreferrer nofollow" target="_blank" href="', body)
    title = htmllib.escape(first_title(md))
    lang = opts.get("language") if re.fullmatch(r"[A-Za-z]{2,3}([-_][A-Za-z0-9]{2,8})*", opts.get("language") or "") else "en"
    return (f'<!DOCTYPE html><html lang="{lang.replace("_", "-")}"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<meta name="generator" content="Distill"><title>{title}</title>'
            f"<style>{PRINT_CSS}</style></head><body>{body}"
            f'<p class="meta">Generated with Distill on {date.today().isoformat()}.</p></body></html>')


# --------------------------------------------------------------------- images
MAX_IMAGES = 40
IMAGE_SECONDS = 45          # for all images of a document together


def _usable_image(body: bytes) -> bytes | None:
    """The image in a format every renderer reads, scaled down to document size; None if it isn't
    an image worth including."""
    from PIL import Image

    try:
        img = Image.open(io.BytesIO(body))
        if img.width < 16 or img.height < 16 or img.width * img.height > 50_000_000:   # icons; decompression bombs
            return None
        img.load()
        fmt = img.format
        big = max(img.size) > 1600
        if fmt in ("PNG", "JPEG", "GIF") and img.mode in ("RGB", "RGBA", "L", "P") and not (big and len(body) > 300_000):
            return body
        img = img.convert("RGBA" if "A" in img.getbands() or "transparency" in img.info else "RGB")
        if big:
            img.thumbnail((1600, 1600))
        buf = io.BytesIO()
        if img.mode == "RGB" and fmt != "PNG":
            img.save(buf, "JPEG", quality=85)
        else:
            img.save(buf, "PNG")
        return buf.getvalue()
    except Exception:  # noqa: BLE001 - not an image we can use
        return None


async def fetch_images(srcs: list[str], limit: int = MAX_IMAGES, fetcher: Fetcher | None = None) -> dict[str, bytes]:
    """Download images through the SSRF-safe fetcher, a few at a time. Whatever hasn't arrived when
    the time is up is left out, so one slow server can't hold up a document."""
    own = fetcher is None
    fetcher = fetcher or Fetcher()
    out: dict[str, bytes] = {}
    sem = asyncio.Semaphore(6)

    async def one(src: str) -> None:
        async with sem:
            with contextlib.suppress(Exception):
                _, status, _, body = await asyncio.wait_for(fetcher.get(src, max_bytes=10_000_000), 20)
                if status == 200 and body and (img := await asyncio.to_thread(_usable_image, body)):
                    out[src] = img
    try:
        wanted = [s for s in dict.fromkeys(srcs) if s and s.startswith(("http://", "https://"))][:limit]
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.gather(*(one(s) for s in wanted)), IMAGE_SECONDS)
    finally:
        if own:
            await fetcher.close()
    return out


async def load_images(md: str, opts: dict) -> tuple[dict[str, bytes], list[str]]:
    """(images, warnings) for a document."""
    srcs = image_srcs(md) if opts.get("include_images", True) else []
    if not srcs:
        return {}, []
    images = await fetch_images(srcs)
    left = len(srcs) - len(images)
    return images, [f"{left} of {len(srcs)} image(s) couldn't be included (unavailable, too small or in a format "
                    "documents don't support)."] if left else []


# ------------------------------------------------------------------------ PDF
async def render_pdf(md: str, opts: dict) -> tuple[bytes, list[str]]:
    from ..config import settings
    if settings.js_rendering:
        fetcher = Fetcher()
        try:
            return await asyncio.wait_for(_chromium_pdf(fetcher, render_html(md, opts)), 120), []
        except Exception as e:  # noqa: BLE001  (no browser, or it failed on this document)
            log.warning("PDF: Chromium unavailable, using the basic renderer: %s", str(e).splitlines()[0][:200] if str(e) else type(e).__name__)
            fallback = ["PDF made with the basic renderer (no browser available)."]
        finally:
            await fetcher.close()
    else:
        fallback = []           # expected on this deployment (e.g. Vercel)
    images, warnings = await load_images(md, opts)
    pdf, more = await asyncio.to_thread(render_pdf_basic, md, opts, images)
    return pdf, fallback + warnings + more


async def _chromium_pdf(fetcher: Fetcher, html: str) -> bytes:
    ctx, page = await fetcher.new_guarded_page()   # every image request is SSRF-checked
    try:
        await page.set_content(html, wait_until="domcontentloaded", timeout=30000)
        with contextlib.suppress(Exception):       # images that don't arrive in time are left out
            await page.wait_for_load_state("load", timeout=20000)
        return await page.pdf(format="A4", print_background=True,
                              margin={"top": "18mm", "bottom": "18mm", "left": "16mm", "right": "16mm"},
                              display_header_footer=True, header_template="<span></span>",
                              footer_template='<div style="font-size:8px;color:#9ca3af;width:100%;text-align:center">'
                                              '<span class="pageNumber"></span> / <span class="totalPages"></span></div>')
    finally:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(ctx.close(), 5)


def render_pdf_reportlab(md: str, opts: dict, images: dict[str, bytes]) -> bytes:
    """The basic renderer's PDF alone, without its warnings."""
    return render_pdf_basic(md, opts, images)[0]


# ----------------------------------------------------------------------- DOCX
def _docx_hyperlink(paragraph, url: str, text: str, bold: bool, italic: bool, bookmark: str | None = None):  # noqa: ANN001, ANN202
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    link = OxmlElement("w:hyperlink")
    if bookmark:
        link.set(qn("w:anchor"), bookmark)
    else:
        # part.relate_to() searches all earlier links on every call
        known = paragraph.part.__dict__.setdefault("_distill_links", {})
        if url not in known:
            known[url] = f"rIdLink{len(known) + 1}"
            paragraph.part.rels.add_relationship(RT.HYPERLINK, url, known[url], is_external=True)
        link.set(qn("r:id"), known[url])
    run = OxmlElement("w:r")
    rpr = OxmlElement("w:rPr")
    color = OxmlElement("w:color")
    color.set(qn("w:val"), "4F46E5")
    rpr.append(color)
    u = OxmlElement("w:u")
    u.set(qn("w:val"), "single")
    rpr.append(u)
    if bold:
        rpr.append(OxmlElement("w:b"))
    if italic:
        rpr.append(OxmlElement("w:i"))
    run.append(rpr)
    t = OxmlElement("w:t")
    t.text = text
    t.set(qn("xml:space"), "preserve")
    run.append(t)
    link.append(run)
    paragraph._p.append(link)


def _docx_bookmark(paragraph, name: str, number: int) -> None:  # noqa: ANN001
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    for tag in ("w:bookmarkStart", "w:bookmarkEnd"):
        el = OxmlElement(tag)
        el.set(qn("w:id"), str(number))
        if tag.endswith("Start"):
            el.set(qn("w:name"), name)
        paragraph._p.append(el)


def _docx_numbering(doc, style: str, start: int, known: dict) -> int | None:  # noqa: ANN001
    """A fresh numbering sequence for a list style. Without one, Word continues counting from the
    previous numbered list in the document. `known` is kept between calls: finding a free number
    means reading all earlier ones."""
    from docx.oxml.numbering import CT_Num
    try:
        numbering = doc.part.numbering_part.numbering_definitions._numbering
        if style not in known:
            num_id = doc.styles[style].element.pPr.numPr.numId.val
            known[style] = numbering.num_having_numId(num_id).abstractNumId.val
            known.setdefault("next", numbering._next_numId)
        num = CT_Num.new(known["next"], known[style])
        numbering._insert_num(num)
        known["next"] += 1
        num.add_lvlOverride(ilvl=0).add_startOverride(start)
        return num.numId
    except (AttributeError, KeyError):
        return None


def _docx_runs(par, runs: list[dict], bookmarks: dict[str, str] | None = None) -> None:  # noqa: ANN001
    from docx.shared import Pt

    for r in runs:
        if "image" in r or not r["text"]:
            continue
        if r["link"] and r["link"].startswith("#") and (bookmarks or {}).get(r["link"][1:]):
            _docx_hyperlink(par, "", r["text"], r["bold"], r["italic"], bookmarks[r["link"][1:]])
            continue
        if r["link"] and r["link"].startswith(("http://", "https://")):
            _docx_hyperlink(par, r["link"], r["text"], r["bold"], r["italic"])
            continue
        run = par.add_run(r["text"])
        run.bold, run.italic = r["bold"] or None, r["italic"] or None
        if r["code"]:
            run.font.name = "Consolas"
            run.font.size = Pt(9.5)


def _docx_toc(p) -> None:  # noqa: ANN001
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    run = p.add_run()
    for kind, text in (("begin", None), (None, 'TOC \\o "1-3" \\h \\z \\u'), ("separate", None),
                       (None, None), ("end", None)):
        if kind:
            el = OxmlElement("w:fldChar")
            el.set(qn("w:fldCharType"), kind)
            run._r.append(el)
        elif text:
            instr = OxmlElement("w:instrText")
            instr.set(qn("xml:space"), "preserve")
            instr.text = text
            run._r.append(instr)
        else:
            t = OxmlElement("w:t")
            t.text = "Right-click and choose Update Field to build the table of contents."
            run._r.append(t)


DOCX_MAX_COLS = 12          # more don't fit a page; Word itself refuses tables above 63


def render_docx(md: str, opts: dict, images: dict[str, bytes]) -> bytes:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt, RGBColor
    from docx.text.paragraph import Paragraph

    doc = Document()
    st = doc.styles["Normal"]
    st.font.name = "Calibri"
    st.font.size = Pt(11)
    for lvl in range(1, 4):
        doc.styles[f"Heading {lvl}"].font.color.rgb = RGBColor(*ACCENT) if lvl > 1 else RGBColor(0x11, 0x18, 0x27)
    sec = doc.sections[0]
    sec.left_margin = sec.right_margin = Inches(0.9)
    doc.core_properties.title = first_title(md)[:255]          # the format's limit
    doc.core_properties.author = "Distill"

    end = doc.element.body.sectPr
    style_ids: dict[str, str] = {}
    numbering: dict = {}

    def add(style: str = "") -> Paragraph:
        """doc.add_paragraph(), which goes through all paragraphs and all of Word's styles on every call."""
        p = OxmlElement("w:p")
        end.addprevious(p)
        if style:
            if style not in style_ids:
                style_ids[style] = doc.styles[style].style_id
            p.style = style_ids[style]
        return Paragraph(p, doc)

    blocks = [b for b in parse(md) if b["type"] != "image" or opts.get("include_images", True)]
    seen: dict[str, int] = {}
    slugs = [slugify(runs_text(b["runs"]), seen) for b in blocks if b["type"] == "heading"]
    bookmarks = {slug: f"_distill_{i}" for i, slug in enumerate(slugs)}
    n_heading = 0
    first_h1 = True
    for b in blocks:
        t = b["type"]
        if t == "heading":
            if b["level"] == 1 and first_h1:
                p = add("Title")
                p.add_run(runs_text(b["runs"]))
                first_h1 = False
                _docx_bookmark(p, bookmarks[slugs[n_heading]], n_heading)
                n_heading += 1
                if opts.get("include_toc") and "## Contents" not in md:
                    _docx_toc(add())
                continue
            p = add(f"Heading {min(b['level'], 4)}")
            _docx_runs(p, b["runs"], bookmarks)
            _docx_bookmark(p, bookmarks[slugs[n_heading]], n_heading)
            n_heading += 1
        elif t == "paragraph":
            _docx_runs(add(), b["runs"], bookmarks)
        elif t == "quote":
            p = add("Intense Quote" if "AI interpretation" not in runs_text(b["runs"]) else "Quote")
            _docx_runs(p, b["runs"], bookmarks)
        elif t == "list":
            sequence: dict[int, tuple[int, int | None]] = {}       # level -> (last number, Word numbering id)
            for it in b["items"]:
                lvl, number = min(it["level"], 2), it["number"]
                style = ("List Bullet" if number is None else "List Number") + (f" {lvl + 1}" if lvl else "")
                p = add(style)
                _docx_runs(p, it["runs"], bookmarks)
                for deeper in [k for k in sequence if k > lvl]:
                    del sequence[deeper]
                if number is not None:
                    last, num_id = sequence.get(lvl, (None, None))
                    if last is None or number != last + 1:
                        num_id = _docx_numbering(doc, style, number, numbering)
                    sequence[lvl] = (number, num_id)
                    if num_id is not None:
                        pr = p._p.get_or_add_pPr().get_or_add_numPr()
                        pr.get_or_add_ilvl().val, pr.get_or_add_numId().val = 0, num_id
        elif t == "code":
            p = add()
            shd = OxmlElement("w:shd")
            shd.set(qn("w:val"), "clear")
            shd.set(qn("w:fill"), "F3F4F6")
            p._p.get_or_add_pPr().append(shd)
            run = p.add_run(b["text"])
            run.font.name = "Consolas"
            run.font.size = Pt(9)
        elif t == "table":
            for label, headers, rows in split_wide(b["headers"], b["rows"], DOCX_MAX_COLS):
                if label:
                    add().add_run(label).italic = True
                data = ([headers] if headers else []) + rows
                if not data:
                    continue
                table = doc.add_table(rows=len(data), cols=len(data[0]))
                table.style = "Light Grid Accent 1"
                # written through the XML elements: python-docx's cell objects take minutes on long tables
                for i, (tr, row) in enumerate(zip(table._tbl.tr_lst, data)):
                    for tc, value in zip(tr.tc_lst, row):
                        run = tc.p_lst[0].add_r()
                        run.text = value
                        if i == 0 and headers:
                            run.get_or_add_rPr().append(OxmlElement("w:b"))
                add()
        elif t == "image" and b["src"] in images:
            try:
                from PIL import Image as PILImage
                im = PILImage.open(io.BytesIO(images[b["src"]]))
                scale = min(1.0, 5.8 * 96 / im.width, 7.5 * 96 / im.height)      # never enlarge; fit the page
                p = add()
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                p.add_run().add_picture(io.BytesIO(images[b["src"]]), width=Inches(im.width * scale / 96))
                if b.get("alt"):
                    cap = add()
                    run = cap.add_run(b["alt"])
                    run.italic = True
                    run.font.size = Pt(9)
                    cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
            except Exception:  # noqa: BLE001
                pass
        elif t == "hr":
            add()
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ------------------------------------------------------------------------ TXT
def render_txt(md: str, opts: dict) -> bytes:
    out: list[str] = []
    for b in parse(md):
        t = b["type"]
        if t == "heading":
            text = runs_text(b["runs"])
            under = "=" if b["level"] == 1 else "-" if b["level"] == 2 else ""
            out += ["", text.upper() if b["level"] == 1 else text] + ([under * min(len(text), 80)] if under else []) + [""]
        elif t in ("paragraph", "quote"):
            pad = "  " if t == "quote" else ""
            out += _wrap(_txt_inline(b["runs"]), 88, pad, pad) + [""]
        elif t == "list":
            for it in b["items"]:
                bullet = f"{it['number']}." if it["number"] is not None else "-"
                ind = "  " * it["level"]
                out += _wrap(_txt_inline(it["runs"]), 88, f"{ind}{bullet} ", ind + " " * (len(bullet) + 1))
            out.append("")
        elif t == "code":
            out += ["    " + line for line in b["text"].splitlines()] + [""]
        elif t == "table":
            out += _txt_table(b["headers"], b["rows"]) + [""]
        elif t == "hr":
            out += ["-" * 40, ""]
    return ("\n".join(out).strip() + "\n").encode("utf-8")


def _wrap(text: str, width: int, first: str = "", rest: str = "") -> list[str]:
    # long words (web addresses) stay in one piece so they can still be copied
    return textwrap.wrap(text, width, initial_indent=first, subsequent_indent=rest, break_long_words=False, break_on_hyphens=False)


def _txt_table(headers: list[str], rows: list[list[str]]) -> list[str]:
    """Aligned columns; long cells continue on the next line instead of being cut."""
    data = ([headers] if headers else []) + rows
    if not data:
        return []
    ncol = max(len(r) for r in data)
    data = [r + [""] * (ncol - len(r)) for r in data]
    cap = max(12, min(40, 120 // ncol))
    widths = [min(cap, max(len(r[i]) for r in data)) for i in range(ncol)]
    out: list[str] = []
    for n, r in enumerate(data):
        cells = [textwrap.wrap(c, widths[i] or 1) or [""] for i, c in enumerate(r)]
        for line in range(max(len(c) for c in cells)):
            out.append("  ".join((c[line] if line < len(c) else "").ljust(widths[i]) for i, c in enumerate(cells)).rstrip())
        if n == 0 and headers:
            out.append("  ".join("-" * w for w in widths))
    return out


def _txt_inline(runs: list[dict]) -> str:
    parts = []
    for r in runs:
        if "image" in r:
            continue
        parts.append(f"{r['text']} ({r['link']})" if r["link"] and r["link"] != r["text"] else r["text"])
    return "".join(parts)
