"""Markdown -> PDF without a browser (ReportLab). Used where Chromium isn't available, such as
serverless platforms, and as the fallback when it fails.

PDF's built-in fonts only cover Western European text. Everything else is drawn with the fonts in
app/assets/fonts (Latin, Greek, Cyrillic, currency signs, arrows, Devanagari) or with the Asian fonts
that PDF viewers provide; characters none of them has are reported in the output's warnings."""
from __future__ import annotations

import html as htmllib
import io
import logging
import re
import threading
from functools import lru_cache
from itertools import groupby
from pathlib import Path

from .document_md import slugify
from .mdparse import parse, runs_text

log = logging.getLogger("distill")
FONTS = Path(__file__).resolve().parent.parent / "assets" / "fonts"
_lock = threading.Lock()
_ready: dict | None = None
_DEVANAGARI = re.compile("[\u0900-\u097f\ua8e0-\ua8ff]")
_WORD = re.compile(r"\S+")
_ENDLESS = re.compile(r"\S{90,}")
_INVISIBLE = "\u200b\u200c\u200d\u200e\u200f\ufeff\ufe0e\ufe0f\u2060"
_KANA = re.compile("[\u3040-\u30ff]")
_HANGUL = re.compile("[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]")
_HAN = re.compile("[\u2e80-\u2fff\u3000-\u303f\u3100-\u312f\u31c0-\u9fff\uf900-\ufaff\uff00-\uffef]")
_RTL = re.compile("[\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufefc]")
MAX_COLS = 8


def _fonts() -> dict:
    """Register the bundled fonts once. {"glyphs": {font: code points}, "shaping": bool}"""
    global _ready
    with _lock:
        if _ready is not None:
            return _ready
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        from reportlab.pdfbase.ttfonts import TTFont

        shaping = _shape_fonts_separately()
        _fix_copied_text()
        glyphs: dict[str, set[int]] = {}
        for name, file in (("DejaVuSans", "DejaVuSans.ttf"), ("DejaVuSans-Bold", "DejaVuSans-Bold.ttf"),
                           ("DejaVuSansMono", "DejaVuSansMono.ttf"), ("NotoDevanagari", "NotoSansDevanagari-Regular.ttf"),
                           ("NotoDevanagari-Bold", "NotoSansDevanagari-Bold.ttf")):
            try:
                font = TTFont(name, str(FONTS / file), shapable=True) if shaping else TTFont(name, str(FONTS / file))
            except TypeError:                              # older ReportLab without text shaping
                font, shaping = TTFont(name, str(FONTS / file)), False
            except Exception:  # noqa: BLE001  (a missing font file must not stop the PDF)
                continue
            pdfmetrics.registerFont(font)
            glyphs[name] = set(font.face.charToGlyph)
        for name in ("STSong-Light", "HeiseiKakuGo-W5", "HYGothic-Medium"):
            pdfmetrics.registerFont(UnicodeCIDFont(name))
            pdfmetrics.registerFontFamily(name, normal=name, bold=name, italic=name, boldItalic=name)
        for name in ("DejaVuSans", "NotoDevanagari"):
            if name in glyphs:
                bold = f"{name}-Bold" if f"{name}-Bold" in glyphs else name
                pdfmetrics.registerFontFamily(name, normal=name, bold=bold, italic=name, boldItalic=bold)
        if "DejaVuSansMono" in glyphs:
            pdfmetrics.registerFontFamily("DejaVuSansMono", normal="DejaVuSansMono", bold="DejaVuSansMono",
                                          italic="DejaVuSansMono", boldItalic="DejaVuSansMono")
        _ready = {"glyphs": glyphs, "shaping": shaping}
        return _ready


def _shape_fonts_separately() -> bool:
    """Prepare ReportLab for Devanagari, whose letters join and change places when written: the sign ि is
    stored after its letter and drawn before it. HarfBuzz works that out, but ReportLab hands it a whole
    word with the font of the word's first letter. Words here can mix fonts ("PM-किसान"), so each font's
    part is done by itself. Returns whether shaping is possible."""
    try:
        import uharfbuzz  # noqa: F401
        from reportlab.pdfbase.pdfmetrics import stringWidth
        from reportlab.pdfbase.ttfonts import makeShapedFragWord
        from reportlab.pdfgen.textobject import PDFTextObject
        from reportlab.platypus import paragraph
        original, original_rise = paragraph.shapeFragWord, PDFTextObject.setRise
    except (ImportError, AttributeError):                  # not installed, or a ReportLab without shaping
        return False
    if getattr(original, "by_font", False):
        return True

    def shape(word):  # noqa: ANN001, ANN202  ([width, (style, text), ...])
        if not any(f.fontName.startswith("NotoDevanagari") for f, _ in word[1:]):
            return word
        try:
            total, parts = 0, []
            for font, group in groupby(word[1:], key=lambda p: (p[0].fontName, p[0].fontSize, hasattr(p[0], "cbDefn"))):
                group = list(group)
                width = sum(stringWidth(s, f.fontName, f.fontSize) for f, s in group)
                done = [width, *group]
                if font[0].startswith("NotoDevanagari") and not font[2]:
                    done = original(done)
                    data = [d for _, part in done[1:] for d in getattr(part, "__shapeData__", None) or []]
                    if data:
                        _remember_glyphs(font[0], "".join(s for _, s in group), "".join(p for _, p in done[1:]), [d.cluster for d in data])
                total += done[0]
                parts += done[1:]
            out = makeShapedFragWord(word)([total])
            out.extend(parts)
            return out
        except Exception:  # noqa: BLE001  (better an unshaped word than no document)
            return word

    def set_rise(self, rise):  # noqa: ANN001, ANN202
        if not self._code:                                 # it looks at the command before, and there may be none
            self._code.append("")
        original_rise(self, rise)
    shape.by_font = True
    paragraph.shapeFragWord = shape
    PDFTextObject.setRise = set_rise
    return True


def _remember_glyphs(font: str, text: str, shaped: str, clusters: list[int]) -> None:
    """Joined and moved letters are glyphs without a character of their own. ReportLab numbers them in the
    private range, so they would be blanks in copied text. Note which letters each one stands for."""
    from reportlab.pdfbase.pdfmetrics import getFont
    face = getFont(font).face.name
    book = _glyph_book.setdefault(face.decode("latin-1") if isinstance(face, bytes) else str(face), _GlyphBook())
    starts = [*sorted(set(clusters)), len(text)]
    for start, end in zip(starts, starts[1:]):
        letters, private = text[start:end], []
        for glyph, cluster in zip(shaped, clusters):
            if cluster == start:
                if "\ue000" <= glyph <= "\uf8ff":
                    private.append(ord(glyph))
                else:
                    letters = letters.replace(glyph, "", 1)
        if any(code not in book.letters for code in private):
            book.open.setdefault((tuple(private), letters))
            book.solve()


class _GlyphBook:
    """Private code -> letters. Two unknown glyphs in one group of letters can't be told apart until one of
    them turns up alone, so such groups stay open."""

    def __init__(self) -> None:
        self.letters: dict[int, str] = {}
        self.open: dict[tuple[tuple[int, ...], str], None] = {}

    def solve(self, guess: bool = False) -> None:
        solved = True
        while solved:
            solved = False
            for group in list(self.open):
                codes, letters = group
                for code in codes:
                    letters = letters.replace(self.letters.get(code, ""), "", 1)
                unknown = [c for c in codes if c not in self.letters]
                if len(unknown) <= 1 or guess:
                    self.letters.update(zip(unknown, [letters] + [""] * len(unknown)))
                    self.open.pop(group, None)
                    solved = True


_glyph_book: dict[str, _GlyphBook] = {}                  # font face -> what its glyphs stand for


def _fix_copied_text() -> None:
    """Correct the table that viewers use to copy and search text: the glyphs above, and characters
    above U+FFFF such as emoji, which ReportLab writes as five digits instead of two UTF-16 units."""
    from reportlab.pdfbase import ttfonts
    original = getattr(ttfonts, "makeToUnicodeCMap", None)
    if original is None or getattr(original, "fixed", False):
        return

    def make(fontname: str, *rest):  # noqa: ANN002, ANN202
        book = _glyph_book.get(str(fontname).split("+")[-1], _GlyphBook())
        book.solve(guess=True)

        def fix(m: re.Match) -> str:
            code = int(m[2], 16)
            text = book.letters.get(code, chr(code)) or "\u200b"
            return f"<{m[1]}> <{text.encode('utf-16-be').hex().upper()}>"
        return re.sub(r"(?m)^<([0-9A-Fa-f]{2})> <([0-9A-Fa-f]{4,6})>$", fix, original(fontname, *rest))
    make.fixed = True
    ttfonts.makeToUnicodeCMap = make


@lru_cache(maxsize=20000)
def _is_western(ch: str) -> bool:
    try:
        ch.encode("cp1252")
        return True
    except UnicodeEncodeError:
        return False


def _is_asian(text: str) -> bool:
    """Mostly Chinese or Japanese: written without spaces, so lines may break between any two characters."""
    return len(_HAN.findall(text)) + len(_KANA.findall(text)) > 0.3 * len(text)


def _break_endless(m: re.Match) -> str:
    """ReportLab needs minutes for a word that fills pages (encoded data, for example), and stumbles over
    Hindi ones longer than a line, so these get spaces. Long web addresses stay whole."""
    word = m[0]
    if _is_asian(word) or (len(word) < 400 and not _DEVANAGARI.search(word)):
        return word
    return " ".join(word[i:i + 60] for i in range(0, len(word), 60))


class _Text:
    """Splits text into runs that one font can draw, and remembers what none could."""

    def __init__(self, md: str):
        self.glyphs = _fonts()["glyphs"]
        self.missing: set[str] = set()
        self.hindi = bool(_DEVANAGARI.search(md)) and "NotoDevanagari" in self.glyphs
        self.shaping = self.hindi and _fonts()["shaping"]
        self.rtl = bool(_RTL.search(md))
        self.shaping_failed = False
        self.asian = "HeiseiKakuGo-W5" if _KANA.search(md) else "STSong-Light"

    def font_for(self, ch: str, mono: bool) -> str | None:
        """Font name, "" for the built-in one, or None if no font has the character."""
        if _is_western(ch) or ch.isspace():
            return ""
        cp = ord(ch)
        if _DEVANAGARI.match(ch) and cp in self.glyphs.get("NotoDevanagari", ()):
            return "NotoDevanagari"
        if _HANGUL.match(ch):
            return "HYGothic-Medium"
        if _HAN.match(ch) or _KANA.match(ch):
            return self.asian
        for name in (("DejaVuSansMono", "DejaVuSans") if mono else ("DejaVuSans",)):
            if cp in self.glyphs.get(name, ()):
                return name
        return None

    def split(self, text: str, mono: bool = False) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        text = _ENDLESS.sub(_break_endless, text)
        noto = self.glyphs.get("NotoDevanagari", ())
        whole = ""
        for i, ch in enumerate(text):
            if self.hindi and (i == 0 or text[i - 1].isspace()):
                # a Hindi word keeps its brackets, digits and punctuation in the same font
                word = _WORD.match(text, i)
                whole = "NotoDevanagari" if word and _DEVANAGARI.search(word[0]) \
                    and all(ord(c) in noto or c in _INVISIBLE for c in word[0]) else ""
            font = whole if whole and not ch.isspace() and ch not in _INVISIBLE else self.font_for(ch, mono)
            if font is None:
                if ch not in _INVISIBLE:
                    self.missing.add(ch)
                    ch = "\u25a1" if "DejaVuSans" in self.glyphs else "?"
                    font = "DejaVuSans" if ch != "?" else ""
                elif out:                              # joiners belong to the letters around them
                    font = out[-1][0]
                else:
                    continue
            if out and (font == out[-1][0] or ch.isspace()):
                out[-1] = (out[-1][0], out[-1][1] + ch)
            else:
                out.append((font, ch))
        return out

    def markup(self, text: str, bold: bool = False, italic: bool = False, mono: bool = False) -> str:
        parts = []
        for font, seg in self.split(text, mono):
            t = htmllib.escape(seg).replace("\n", "<br/>")
            t = f"<i>{t}</i>" if italic else t
            t = f"<b>{t}</b>" if bold else t
            face = font or ("Courier" if mono else "Helvetica" if self.shaping else "")
            parts.append(f'<font face="{face}">{t}</font>' if face else t)      # bold goes inside: <font> resets it
        return "".join(parts)

    def runs(self, runs: list[dict], anchors: set[str], bold: bool = False) -> str:
        out = []
        for r in runs:
            if "image" in r:
                continue
            t = self.markup(r["text"], r["bold"] or bold, r["italic"], r["code"])
            href = r["link"] or ""
            if href.startswith(("http://", "https://")) or (href.startswith("#") and href[1:] in anchors):
                t = f'<a href="{htmllib.escape(href)}" color="#4f46e5">{t}</a>'
            out.append(t)
        return "".join(out)

    def warnings(self) -> list[str]:
        out = []
        if self.missing:
            sample = " ".join(sorted(self.missing)[:12])
            out.append(f"The basic PDF renderer has no font for some characters ({sample}), shown as □. "
                       "DOCX and HTML outputs keep them.")
        if self.hindi and not self.shaping:
            out.append("Hindi letters aren't joined correctly in this PDF" + (
                "" if self.shaping_failed else ", because the uharfbuzz package isn't installed (pip install uharfbuzz)")
                + ". DOCX and HTML outputs are fine.")
        if self.rtl:
            out.append("The basic PDF renderer can't write Arabic or Hebrew correctly (from right to left, with joined letters). "
                       "DOCX and HTML outputs are fine.")
        return out


def _in_parts(runs: list[dict], size: int = 15_000):  # noqa: ANN202
    """A very long paragraph as several: ReportLab lays out all of the rest again on every page it spans,
    and is slow with many changes of style, so each one counts as 30 characters."""
    part, room = [], size
    for r in runs:
        if part and room < 30:
            yield part
            part, room = [], size
        room -= 30
        rest = r.get("text", "")
        while len(rest) > room:
            cut = rest.rfind(" ", 0, room) + 1 or room
            yield [*part, {**r, "text": rest[:cut]}]
            part, room, rest = [], size, rest[cut:]
        part.append({**r, "text": rest} if "text" in r else r)
        room -= len(rest)
    yield part


def split_wide(headers: list[str], rows: list[list[str]], max_cols: int) -> list[tuple[str, list[str], list[list[str]]]]:
    """Break a table that is too wide for a page into parts that each repeat the first column.
    Returns [(note, headers, rows)]."""
    ncol = max([len(headers)] + [len(r) for r in rows] + [1])
    headers = headers + [""] * (ncol - len(headers)) if headers else []
    rows = [r + [""] * (ncol - len(r)) for r in rows]
    if ncol <= max_cols:
        return [("", headers, rows)]
    out, step = [], max_cols - 1
    for start in range(1, ncol, step):
        idx = [0, *range(start, min(start + step, ncol))]
        out.append((f"Columns {start + 1}–{idx[-1] + 1} of {ncol}", [headers[i] for i in idx] if headers else [],
                    [[r[i] for i in idx] for r in rows]))
    return out


def render_pdf_basic(md: str, opts: dict, images: dict[str, bytes]) -> tuple[bytes, list[str]]:
    from reportlab.platypus.doctemplate import LayoutError

    text = _Text(md)
    blocks = [b for b in parse(md) if b["type"] != "image" or opts.get("include_images", True)]

    def draw(plain_tables: bool) -> bytes:
        try:
            return _build(blocks, text, images, plain_tables)
        except (LayoutError, ValueError, OverflowError):
            raise
        except Exception:  # noqa: BLE001  (a document with loose letters is better than none)
            if not text.shaping:
                raise
            log.warning("drawing joined Hindi letters failed", exc_info=True)
            text.shaping, text.shaping_failed = False, True
            return _build(blocks, text, images, plain_tables)
    try:
        pdf = draw(plain_tables=False)
    except (LayoutError, ValueError, OverflowError):      # a table no page can hold: write it as text instead
        try:
            pdf = draw(plain_tables=True)
        except (LayoutError, ValueError, OverflowError):
            if not text.shaping:
                raise
            text.shaping, text.shaping_failed = False, True
            pdf = draw(plain_tables=True)
    return pdf, text.warnings()


def _build(blocks: list[dict], text: _Text, images: dict[str, bytes], plain_tables: bool) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Image, Preformatted, SimpleDocTemplate, Spacer, Table, TableStyle, XPreformatted
    from reportlab.platypus import Paragraph as PlainParagraph

    def Paragraph(markup: str, style: ParagraphStyle, **kw):  # noqa: ANN003, ANN202, N802
        if text.shaping and _DEVANAGARI.search(markup):    # ReportLab only shapes when the base font can be shaped
            style = ParagraphStyle(style.name + "-hindi", parent=style, fontName="NotoDevanagari", shaping=1)
        elif _HAN.search(markup) and _is_asian(re.sub(r"<[^>]*>", "", markup)):
            style = ParagraphStyle(style.name + "-asian", parent=style, wordWrap="CJK")
        return PlainParagraph(markup, style, **kw)

    ss = getSampleStyleSheet()
    body = ParagraphStyle("b", parent=ss["BodyText"], fontSize=10.5, leading=15)
    cell = ParagraphStyle("c", parent=body, fontSize=8.5, leading=11)
    quote = ParagraphStyle("q", parent=body, leftIndent=12, textColor=colors.HexColor("#374151"))
    note = ParagraphStyle("n", parent=body, fontSize=8.5, leading=11, textColor=colors.HexColor("#6b7280"))
    hs = {i: ParagraphStyle(f"h{i}", parent=ss["Title" if i == 1 else f"Heading{i}"]) for i in range(1, 7)}
    width = A4[0] - 36 * mm - 12                           # page minus margins and frame padding
    max_height = A4[1] - 36 * mm - 40
    seen: dict[str, int] = {}
    anchors = [slugify(runs_text(b["runs"]), seen) for b in blocks if b["type"] == "heading"]
    anchor_set, next_anchor = set(anchors), iter(anchors)
    story: list = []
    title = "Document"
    for b in blocks:
        t = b["type"]
        if t == "heading":
            if b["level"] == 1 and title == "Document":
                title = runs_text(b["runs"])
            name = next(next_anchor)
            story.append(Paragraph(f'<a name="{htmllib.escape(name)}"/>' + text.runs(b["runs"], anchor_set, bold=True), hs[b["level"]]))
        elif t in ("paragraph", "quote"):
            story += [Paragraph(text.runs(part, anchor_set), quote if t == "quote" else body) for part in _in_parts(b["runs"])]
        elif t == "list" and b["items"]:
            for it in b["items"]:
                mark = f"{it['number']}." if it["number"] is not None else "•"
                pad = 16 + 14 * it["level"]
                st = ParagraphStyle(f"li{it['level']}", parent=body, leftIndent=pad, bulletIndent=pad - 14)
                for part in _in_parts(it["runs"]):
                    story.append(Paragraph(text.runs(part, anchor_set), st, bulletText=mark))
                    mark = None
        elif t == "code":
            code = ParagraphStyle("code", parent=ss["Code"], fontSize=8, leading=10, leftIndent=6, fontName="Courier",
                                  backColor=colors.HexColor("#f3f4f6"))
            lines = [ln[i:i + 98] for ln in b["text"].expandtabs(4).splitlines() for i in range(0, max(1, len(ln)), 98)]
            for i in range(0, len(lines), 60):             # long listings continue on the next page
                part = lines[i:i + 60]
                if all(_is_western(c) for ln in part for c in ln):
                    story.append(Preformatted("\n".join(part), code))
                else:                                      # several fonts
                    story.append(XPreformatted("\n".join(text.markup(ln, mono=True) or " " for ln in part), code))
        elif t == "table":
            for label, headers, rows in split_wide(b["headers"], b["rows"], MAX_COLS):
                if label:
                    story.append(Paragraph(text.markup(label), note))
                if plain_tables or any(len(c) > 4000 for r in rows for c in r):       # cells longer than a page
                    for r in rows:
                        runs = [{"text": s, "bold": strong, "italic": False, "code": False, "link": None}
                                for h, c in zip(headers or [""] * len(r), r) if c for s, strong in ((f"{h}: " if h else "", True), (c + "   ", False))]
                        story += [Paragraph(text.runs(part, anchor_set) or "–", cell) for part in _in_parts(runs)]
                        story.append(Spacer(1, 3))
                    continue
                data = ([[Paragraph(text.markup(h, bold=True), cell) for h in headers]] if headers else []) + \
                       [[Paragraph(text.markup(c), cell) for c in r] for r in rows]
                if not data:
                    continue
                tbl = Table(data, colWidths=[width / len(data[0])] * len(data[0]), repeatRows=1 if headers else 0, splitInRow=1)
                style = [("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#e5e7eb")), ("VALIGN", (0, 0), (-1, -1), "TOP")]
                if headers:
                    style.append(("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f9fafb")))
                tbl.setStyle(TableStyle(style))
                story.append(tbl)
        elif t == "image" and b["src"] in images:
            try:
                from PIL import Image as PILImage
                im = PILImage.open(io.BytesIO(images[b["src"]]))
                scale = min(1, width / im.width, max_height / im.height)
                story.append(Image(io.BytesIO(images[b["src"]]), width=im.width * scale, height=im.height * scale))
            except Exception:  # noqa: BLE001
                pass
        elif t == "hr":
            story.append(Spacer(1, 8))
        story.append(Spacer(1, 4))
    buf = io.BytesIO()

    def page_number(canvas, doc) -> None:  # noqa: ANN001
        canvas.setFont("Helvetica", 8)
        canvas.setFillGray(0.6)
        canvas.drawCentredString(A4[0] / 2, 10 * mm, str(doc.page))
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=18 * mm, bottomMargin=18 * mm,
                      title=title[:250], author="Distill").build(story or [Paragraph("(empty)", body)],
                                                                 onFirstPage=page_number, onLaterPages=page_number)
    return buf.getvalue()
