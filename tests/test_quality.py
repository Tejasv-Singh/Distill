"""Nothing on a page may be lost, garbled or made dangerous on its way into a file."""
import csv
import html
import io
import json
import re
import time
from types import SimpleNamespace

import pytest

from app.exporters import data as data_x
from app.exporters.document_md import docs_to_markdown
from app.exporters.mdparse import image_srcs, parse, runs_text
from app.exporters.render import render_docx, render_html, render_pdf_reportlab, render_txt
from app.exporters.slides import render_pptx
from app.scraping.extractor import document_text, extract_document, page_links

FILL = "<p>" + "This is a normal sentence with enough words to count as article content for the extractor. " * 6 + "</p>"


def doc(body, head="", url="https://site.example/a"):
    return extract_document(f"<html><head><title>T</title>{head}</head><body>{body}</body></html>", url)


def text(body, **kw):
    return document_text(doc(body, **kw))


def made(tables=(), title="T", content=None):
    """A scraped page made by hand."""
    tables = [{"caption": t.get("caption"), **t} for t in tables]
    content = content if content is not None else [{"type": "table", "table": i} for i in range(len(tables))]
    return {"source_url": "https://s.example/", "title": title, "description": None, "author": None, "published_date": None,
            "language": "en", "site_name": "s", "site_type": "other", "headings": [], "content": content, "tables": tables,
            "images": [], "links": [], "metadata": {}, "rows": [],
            "stats": {"word_count": 1, "tables": len(tables), "images": 0, "links": 0}}


# ------------------------------------------------------- nothing on the page is lost
@pytest.mark.parametrize("body", [
    f"<form id='aspnetForm' method='post'><div><h1>Notice board</h1>{FILL}{FILL}</div></form>",
    f"<div class='content-sidebar-wrap'><main><h1>Guide</h1>{FILL}{FILL}</main><aside>links</aside></div>",
    f"<body class='has-ads banner-top'><div class='newsletter-template popup'><h1>Guide</h1>{FILL}{FILL}</div></body>",
    "<div>" * 3000 + FILL + "</div>" * 3000,
    f"<article><h1>Hi</h1>{FILL}<p>See <a href='http://[broken'>x</a> now</p></article>",
], ids=["whole page in a form", "wrapper named sidebar", "wrapper named ads", "3000 nested divs", "malformed link"])
def test_page_layouts_that_used_to_lose_the_article(body):
    assert "normal sentence" in text(body)


def test_short_page_keeps_text_in_inline_tags():
    t = text("<div>The quick <b>brown</b> fox <span>jumps</span> over <a href='/x'>the dog</a> today</div>")
    assert all(w in t for w in ("quick", "brown", "jumps", "the dog", "today"))


def test_malformed_addresses_in_the_head():
    assert "normal sentence" in text(f"<article>{FILL}</article>", head="<link rel=canonical href='http://[x'><meta property='og:image' content='//[bad'>")
    assert page_links("<a href='http://[broken'>x</a><a href='/ok'>ok</a>", "https://site.example/") == ["https://site.example/ok"]


def test_merged_cells_stay_in_their_column():
    d = doc(f"<article><h1>Data</h1>{FILL}{FILL}<table><tr><th>Region</th><th>City</th><th>Pop</th></tr><tr><td rowspan=2>North</td><td>Una</td>"
            "<td>10</td></tr><tr><td>Solan</td><td>20</td></tr><tr><td colspan=2>Total</td><td>30</td></tr></table></article>")
    rows = d["tables"][0]["rows"]
    assert rows[1][-2:] == ["Solan", "20"] and rows[2][-1] == "30"


def test_lazy_images_and_commented_out_html():
    d = doc(f"<article><h1>Hi</h1>{FILL}{FILL}<p><img src='data:image/gif;base64,R0lGOD' data-src='/real.jpg' alt='Real'></p>"
            f"<!-- <section class='old'><p>removed on purpose</p></section> -->{FILL}</article>")
    assert any(i["src"].endswith("/real.jpg") for i in d["images"])
    assert "removed on purpose" not in document_text(d) and "<section" not in document_text(d)


def test_same_page_gives_the_same_text_every_time():
    body = "<article><h1>Repeat me</h1>" + "".join(
        f"<p>Paragraph number {i} has its own unique and fairly long sentence so the duplicate filter looks at it closely.</p>" for i in range(12)) + "</article>"
    assert len({text(body) for _ in range(6)}) == 1


def test_index_page_keeps_every_article_card():
    t = text("".join(f"<article><h2>Post {i}</h2><p>Teaser number {i}: " + "some words here " * 18 + "</p></article>" for i in range(8)))
    assert all(f"Post {i}" in t for i in range(8))


def test_words_of_neighbouring_blocks_are_not_glued():
    around = "<p>" + "This is a normal sentence with enough words to count as article content. " * 3 + "</p>"
    for body, expected in (("<div>Price<div>\u00a320</div></div>", "Price \u00a320"), ("<div>Total cost<div>was high</div>and rose</div>", "Total cost was high and rose"),
                           ("<div>By <a href='/a'>Asha Rana</a> in Shimla</div>", "By Asha Rana in Shimla")):
        assert expected in " ".join(text(f"<article><h1>Shop</h1>{around}{body}{around}</article>").split())


@pytest.mark.parametrize("n", [10, 1500])
def test_unclosed_tags_of_old_pages(n):
    """<b> and <font> are never closed: a browser ends them at the next cell, the parser puts the rest of the table inside."""
    d = doc("<h1>Rainfall</h1><table><tr><th>District<th>Rain" + "".join(f"<tr><td><b>District {i}<td><font size=2>{i} mm" for i in range(n)) + "</table>")
    assert d["tables"][0]["headers"] == ["District", "Rain"] and d["tables"][0]["rows"] == [[f"District {i}", f"{i} mm"] for i in range(n)]
    d = doc("<h1>Notices</h1>" + "".join(f"<p><font color=red>Notice number {i} was <a href=/n{i}>issued</a> today" for i in range(n)))
    assert [b["text"] for b in d["content"] if b["type"] == "paragraph"][-1] == f"Notice number {n - 1} was issued today"


@pytest.mark.parametrize("tag", ["div", "span", "b", "ul><li", "blockquote", "table><tr><td"])
def test_absurdly_deep_pages(tag):
    t = text("<h1>Deep</h1>" + "".join(f"<{tag}>Block {i} here " for i in range(3000)))
    assert "Block 0 here" in t and "Block 1500 here" in t and "Block 2999 here" in t


def test_metadata_names_in_any_case():
    d = doc(FILL, head="<META NAME='Description' CONTENT='Weather of the hills'><meta name='AUTHOR' content='Met Centre'><meta name='Keywords' content='rain, snow'>")
    assert (d["description"], d["author"], d["metadata"]["keywords"]) == ("Weather of the hills", "Met Centre", ["rain", "snow"])


CODE = ("def area(w, h):\n    if w < 0:\n        raise ValueError('neg')\n    # a comment\n    return w * h\n\n"
        "for i in range(3):\n    print(i, area(i, 2))")


def _hl(c):
    """The way highlighters colour code."""
    return re.sub(r"\b(def|if|raise|return|for|in)\b", r'<span class="k">\1</span>', html.escape(c))


@pytest.mark.parametrize("block", [
    f"<pre><code>{html.escape(CODE)}</code></pre>",
    f"<div class='highlight-python notranslate'><div class='highlight'><pre><span></span>{_hl(CODE)}\n</pre></div></div>",
    "<table class='highlighttable'><tr><td class='linenos'><pre>" + "\n".join(map(str, range(1, 9)))
    + f"</pre></td><td class='code'><div><pre>{_hl(CODE)}</pre></div></td></tr></table>",
    "<pre class='prism'><code>" + "".join(f"<div class='token-line'>{_hl(line) or '<br>'}</div>" for line in CODE.split("\n")) + "</code></pre>",
    "<pre>" + _hl(CODE).replace("\n", "<br>") + "</pre>",
    "<pre><code>" + "\n".join(f"<span class='line-number'>{i}</span>{_hl(line)}" for i, line in enumerate(CODE.split("\n"), 1)) + "</code></pre>",
], ids=["plain", "Sphinx", "line-number table", "one div per line", "br line ends", "line-number spans"])
def test_code_is_copied_exactly(block):
    d = doc(f"<article><h1>Docs</h1>{FILL}{FILL}<h2>Example</h2>{block}{FILL}</article>")
    assert [b["text"] for b in d["content"] if b["type"] == "code"] == [CODE]


# ------------------------------------------------------------------- repeated items
def _shop(n=12):
    return "<main><h1>Lamps</h1>" + "".join(
        f"<div class='card'><h3><a href='/p{i}'>Lamp model {i}</a></h3><div class='price'><span>£{i}9.99</span></div>"
        f"<div class='stock'><em>In stock</em></div></div>" for i in range(1, n + 1)) + "</main>"


def test_items_are_found_without_selectors():
    d = doc(_shop())
    r = d["records"]
    assert r["main"] and len(r["rows"]) == 12 and r["columns"][:2] == ["title", "link"]
    assert r["rows"][2] == {"title": "Lamp model 3", "link": "https://site.example/p3", "price": "£39.99", "availability": "In stock"}
    sheet = list(csv.reader(io.StringIO(data_x.to_csv([d], {})[0].decode("utf-8-sig"))))
    assert len(sheet) == 13 and "price" in sheet[0]


def test_dataset_portal_listing():
    """A CKAN data portal, such as India's water resources one: every dataset becomes a row."""
    d = doc("<div class='primary'><article class='module'><h1>19 Datasets Found</h1><ul class='dataset-list'>" + "".join(
        f"<li class='dataset-item'><div class='dataset-content'><h2 class='dataset-heading'><a href='/dataset/ds-{i}'>Rainfall set {i}, Himachal Pradesh</a></h2>"
        f"<div>Dataset {i} contains hourly rainfall measurements collected at stations across district {i}.</div></div>"
        f"<ul class='dataset-resources'><li><a href='/dataset/ds-{i}' class='badge'>CSV</a></li><li><a href='/x' class='badge'>API</a></li></ul></li>"
        for i in range(1, 20)) + "</ul></article></div>")
    r = d["records"]
    assert len(r["rows"]) == 19 and {"title", "link", "description"} <= set(r["columns"])
    assert r["rows"][4]["title"] == "Rainfall set 5, Himachal Pradesh" and r["rows"][4]["link"].endswith("/dataset/ds-5")
    assert "CSV; API" in r["rows"][4].values()


def test_very_long_listing_says_what_was_left_out():
    d = doc(_shop(5300))
    assert len(d["records"]["rows"]) == 5000 and any("5,300 items" in w for w in d["warnings"])


def test_an_article_is_not_mistaken_for_a_listing():
    d = doc(f"<nav><ul><li><a href='/1'>One</a></li><li><a href='/2'>Two</a></li><li><a href='/3'>Three</a></li></ul></nav><article><h1>Story</h1>{FILL * 5}</article>")
    assert not (d.get("records") or {}).get("main")


# ------------------------------------------------------- text survives Markdown and HTML
def test_special_characters_are_not_read_as_markdown():
    d = doc(f"<article><h1>Docs</h1>{FILL}<p>Edit the __init__ file and copy *.txt and *.md files, then run a_b_c.</p>"
            f"<p># not a heading at all here</p><p>2026. That was a good year for rain in the hills.</p>{FILL}</article>")
    md = docs_to_markdown([d], {})
    page = render_html(md, {})
    assert "__init__" in page and "*.txt and *.md" in page and "a_b_c" in page
    paragraphs = [runs_text(b["runs"]) for b in parse(md) if b["type"] == "paragraph"]
    assert any("# not a heading" in p for p in paragraphs) and any(p.startswith("2026.") for p in paragraphs)


def test_fences_inside_code_and_brackets_in_addresses():
    d = doc(f"<article><h1>Docs</h1>{FILL}{FILL}<pre><code>```js\nlet a = 1\n```\nafter</code></pre>"
            f"<p><img src='https://img.example/Foo_(bar).jpg' alt='pic'></p>{FILL}</article>")
    md = docs_to_markdown([d], {})
    code = [b for b in parse(md) if b["type"] == "code"]
    assert len(code) == 1 and "after" in code[0]["text"] and image_srcs(md) == ["https://img.example/Foo_(bar).jpg"]


def test_contents_links_lead_somewhere():
    pages = [doc(f"<article><h1>{n} page</h1>{FILL}<h2>Setup & use</h2>{FILL}</article>", url=f"https://s.example/{n}") for n in ("Alpha", "Beta")]
    page = render_html(docs_to_markdown(pages, {"include_toc": True}), {})
    links = re.findall(r'href="#([^"]+)"', page)
    assert len(links) >= 4 and not set(links) - set(re.findall(r'id="([^"]+)"', page))


# ---------------------------------------------------------------------- spreadsheets
def test_scraped_text_never_becomes_a_formula():
    from openpyxl import load_workbook
    d = made([{"headers": ["a", "=1+1"], "rows": [['=HYPERLINK("http://evil.example","click")', "@SUM(1)"], ["+cmd|' /C calc'!A0", "-2+3"]]}])
    wb = load_workbook(io.BytesIO(data_x.to_xlsx([d], {})))
    assert not [c.coordinate for ws in wb for r in ws.iter_rows() for c in r if c.data_type == "f"]
    sheet = list(csv.reader(io.StringIO(data_x.to_csv([d], {})[0].decode("utf-8-sig"))))
    assert not [c for r in sheet for c in r if c[:1] in ("=", "@") or c.startswith("+cmd")]


def test_codes_keep_their_digits_and_numbers_become_numbers():
    from openpyxl import load_workbook
    d = made([{"headers": ["zip", "id", "list", "price", "lakh"], "rows": [["01234", "12345678901234567890", "1,2,3", "£1,234.50", "₹12,34,567"]]}])
    wb = load_workbook(io.BytesIO(data_x.to_xlsx([d], {})))
    assert [c.value for c in wb[wb.sheetnames[1]][2]] == ["01234", "12345678901234567890", "1,2,3", 1234.5, 1234567]


def test_repeated_and_empty_column_names_lose_nothing():
    d = made([{"headers": ["%", "#", "", "x", "x"], "rows": [["1", "2", "3", "4", "5"]]}, {"headers": ["y"], "rows": [["9"]]}])
    sheet = list(csv.reader(io.StringIO(data_x.to_csv([d], {})[0].decode("utf-8-sig"))))
    assert set("12345") <= set(sheet[1]) and "9" in sheet[2] and len(set(sheet[0])) == len(sheet[0])


# ---------------------------------------------------------------- documents and slides
def test_long_tables_are_not_cut_silently():
    d = made([{"headers": ["n", "v"], "rows": [[str(i), f"row{i}"] for i in range(500)]}])
    assert "row499" in docs_to_markdown([d], {})
    d = made([{"headers": ["n", "v"], "rows": [[str(i), f"row{i}"] for i in range(1500)]}])
    md = docs_to_markdown([d], {})
    assert "row999 " in md and "row1000 " not in md and "First 1,000 of 1,500 rows" in md
    wide = made([{"headers": ["k", "v"], "rows": [["a", "This cell has rather more than forty characters in it, ending with ENDMARK"]]}])
    assert b"ENDMARK" in render_txt(docs_to_markdown([wide], {}), {})


def test_word_file_details():
    from docx import Document
    md = docs_to_markdown([made(title="Long title " * 40, content=[{"type": "paragraph", "text": "x", "md": "x"}])], {})
    render_docx(md, {}, {})                                  # Word allows 255 characters in the title property
    d = Document(io.BytesIO(render_docx("# T\n\n1. a\n2. b\n\ntext\n\n1. c\n2. d\n", {}, {})))
    ids = [p._p.pPr.numPr.numId.val for p in d.paragraphs if p.style.name.startswith("List Number")]
    assert len(ids) == 4 and len(set(ids)) == 2              # the second list starts again at 1


@pytest.mark.parametrize("table", [
    {"headers": [f"c{i}" for i in range(8)], "rows": [["word " * 400] + ["x"] * 7]},
    {"headers": [f"col{i}" for i in range(40)], "rows": [[f"value {i}" for i in range(40)]] * 3},
    {"headers": ["", "2024", "2025"], "rows": [["A", "1", "2"], ["B", "3", "4"], ["C", "5", "6"]]},
    {"headers": [], "rows": []}, {"headers": ["only"], "rows": []}, {"headers": ["a"], "rows": [["x" * 9000]]},
], ids=["tall cell", "40 columns", "empty header", "empty", "no rows", "one endless word"])
def test_awkward_tables_in_every_format(table):
    md = docs_to_markdown([made([table])], {})
    assert render_pdf_reportlab(md, {}, {}).startswith(b"%PDF")
    assert render_docx(md, {}, {}) and render_txt(md, {}) and render_html(md, {})
    assert render_pptx(md, {"include_charts": True}, {})[0]
    assert data_x.to_xlsx([made([table])], {}) and data_x.to_csv([made([table])], {})[0]


def test_pdf_without_a_browser_draws_every_script():
    pypdf = pytest.importorskip("pypdf")
    pdf = render_pdf_reportlab("# \u0936\u093f\u092e\u0932\u093e\n\nPrice \u20b9500 \u2192 \u041f\u0440\u0438\u0432\u0435\u0442 \u4f60\u597d na\u00efve\n", {}, {})
    got = pypdf.PdfReader(io.BytesIO(pdf)).pages[0].extract_text()
    assert "\u20b9500" in got and "\u041f\u0440\u0438\u0432\u0435\u0442" in got and "\u4f60\u597d" in got and "\u25a0" not in got


def test_pdf_with_an_image_taller_than_the_page():
    from PIL import Image
    b = io.BytesIO()
    Image.new("RGB", (300, 4000), "red").save(b, "PNG")
    assert render_pdf_reportlab("# T\n\n![x](https://a.example/i.png)\n", {}, {"https://a.example/i.png": b.getvalue()}).startswith(b"%PDF")


def test_emoji_and_broken_characters():
    assert "\U0001f327" in data_x.to_xml([made(content=[{"type": "paragraph", "text": "rain \U0001f327 ok", "md": "x"}])], {"id": "1"}).decode()
    d = doc(f"<article><h1>Hi</h1>{FILL}{FILL}</article>",
            '<script type="application/ld+json">{"@type":"Article","author":"A\\ud800B","headline":"x\\u0000y"}</script>')
    json.loads(data_x.to_json([d], {}))
    data_x.to_xml([d], {})
    md = docs_to_markdown([d], {})
    assert md.encode() and render_docx(md, {}, {})


def test_hindi_letters_are_joined():
    """In the PDFs made without a browser: \u0939 followed by the sign \u093f is drawn with the sign first."""
    pytest.importorskip("uharfbuzz")
    from app.exporters import pdf_basic
    from reportlab.platypus import paragraph
    assert pdf_basic._fonts()["shaping"]
    hindi, latin = SimpleNamespace(fontName="NotoDevanagari", fontSize=10), SimpleNamespace(fontName="Helvetica", fontSize=10)
    himachal, kisan = "\u0939\u093f\u092e\u093e\u091a\u0932", "\u0915\u093f\u0938\u093e\u0928"
    word = paragraph.shapeFragWord([0, (hindi, himachal)])
    assert word[1][1][1] == "\u0939" and word[1][1][0] != "\u0939"
    mixed = paragraph.shapeFragWord([0, (latin, "PM-"), (hindi, kisan), (latin, "(x)")])
    assert [str(t) for _, t in mixed[1:]][::2] == ["PM-", "(x)"] and mixed[2][1][1] == "\u0915"
    pdf, warnings = pdf_basic.render_pdf_basic(f"# {himachal}\n\nPM-{kisan} **{kisan}**(x) \u2192 {himachal}\u2192x\n\n```\n# {himachal}\n```\n", {}, {})
    assert pdf.startswith(b"%PDF") and not warnings


def test_odd_hindi_never_stops_the_pdf(monkeypatch):
    pytest.importorskip("uharfbuzz")
    from app.exporters import pdf_basic
    pdf, warnings = pdf_basic.render_pdf_basic("# T\n\n\u090b\u0924\u0941[\u094d \\[l](u)\n\n\u094d\u0947 **\u0947x** \u0941\n", {}, {})     # signs without a letter
    assert pdf.startswith(b"%PDF") and not warnings
    from reportlab.pdfgen.textobject import PDFTextObject
    original = PDFTextObject._formatText

    def broken(self, text):  # noqa: ANN001
        if hasattr(text, "__shapeData__"):
            raise IndexError("a bug in the library")
        return original(self, text)
    monkeypatch.setattr(PDFTextObject, "_formatText", broken)
    pdf, warnings = pdf_basic.render_pdf_basic("# T\n\n\u0939\u093f\u092e\u093e\u091a\u0932\n", {}, {})
    assert pdf.startswith(b"%PDF") and "aren't joined" in warnings[0]


def test_hindi_can_be_copied_from_the_pdf():
    """Joined letters are glyphs without a character of their own; copied, they must not turn into blanks."""
    pytest.importorskip("uharfbuzz")
    pypdf = pytest.importorskip("pypdf")
    from app.exporters.pdf_basic import render_pdf_basic
    words = ("\u0939\u093f\u092e\u093e\u091a\u0932 \u092a\u094d\u0930\u0926\u0947\u0936 \u0935\u0930\u094d\u0937\u093e \u0930\u093f\u092a\u094b\u0930\u094d\u091f "
             "\u0915\u094d\u0937\u0947\u0924\u094d\u0930\u0940\u092f \u0935\u093f\u0926\u094d\u092f\u093e\u0930\u094d\u0925\u0940")
    pdf, _ = render_pdf_basic(f"# T\n\n{words} **{words}** \U0001f600\n", {}, {})
    got = pypdf.PdfReader(io.BytesIO(pdf)).pages[0].extract_text()
    assert not re.search("[\ue000-\uf8ff]", got) and "\U0001f600" in got
    letters = lambda t: sorted(c for c in t.replace("\u094b", "\u093e\u0947") if "\u0900" <= c <= "\u097f")  # noqa: E731
    assert letters(got) == letters(words * 2)                      # the order is the drawn one, as in most PDFs


def test_basic_pdf_says_what_it_cannot_write():
    from app.exporters.pdf_basic import render_pdf_basic
    assert "Arabic" in render_pdf_basic("# T\n\n\u0645\u0631\u062d\u0628\u0627\n", {}, {})[1][0]
    assert "no font" in render_pdf_basic("# T\n\n\u0ba4\u0bae\u0bbf\u0bb4\u0bcd\n", {}, {})[1][0]          # Tamil


# ------------------------------------------------------------------------- no page may take for ever
def quick(fn, seconds):
    t = time.perf_counter()
    out = fn()
    assert time.perf_counter() - t < seconds, f"took {time.perf_counter() - t:.1f}s"
    return out


@pytest.mark.parametrize("body", [
    "<p>a" + " " * 2_000_000 + "b</p>", "<p>" + "1," * 100_000 + "</p>", "<p>" + "[" * 20_000 + "</p>", "<p>" + "*_[`&lt;" * 5_000 + "</p>",
    "<p>" + "x" * 1_000_000 + "</p>", "<table>" + "<tr>" + "<td rowspan=65000 colspan=1000>x</td>" * 50 + "</tr>" * 100 + "</table>",
], ids=["spaces", "number list", "brackets", "markdown signs", "endless word", "merged cells"])
def test_pathological_pages_finish(body):
    """Each of these once needed minutes somewhere (limits are generous for slow machines)."""
    d = quick(lambda: doc("<h1>Page</h1>" + body), 25)
    md = quick(lambda: docs_to_markdown([d], {"include_toc": True}), 5)
    for make in (render_pdf_reportlab, render_docx, render_pptx):
        quick(lambda: make(md, {}, {}), 25)
    quick(lambda: (render_html(md, {}), render_txt(md, {}), data_x.to_xlsx([d], {}), data_x.to_csv([d], {})), 25)


def test_big_files_are_written_in_reasonable_time():
    rows = made([{"headers": ["n", "v", "w"], "rows": [[str(i), f"row {i}", "=x"] for i in range(5000)]}] * 4)
    quick(lambda: data_x.to_xlsx([rows], {}), 25)
    md = "# T\n\n" + "\n\n".join(f"## Heading {i}\n\nsee [link {i}](https://a.example/{i})\n\n1. one\n2. two" for i in range(4000))
    quick(lambda: render_docx(md, {}, {}), 40)
