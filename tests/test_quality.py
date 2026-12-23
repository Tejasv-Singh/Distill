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


SENTENCE = "This part explains one idea with ordinary words and links to a <a href='/wiki/Topic'>related topic</a> on the way. "


def _items(card, n=9, url="https://shop.example/lamps"):
    d = doc(f"<main><h1>All lamps</h1><div class='grid'>{''.join(card(i) for i in range(n))}</div></main>", url=url)
    return d.get("records") or {"rows": [], "columns": [], "main": None}


@pytest.mark.parametrize("card, expected", [
    (lambda i: f"<div class='card'><a href='/p/{i}'><img src='/{i}.jpg'><h3>Lamp {i}</h3><p>Good light for desk {i}</p></a></div>",
     {"title": "Lamp 3", "link": "https://shop.example/p/3", "image": "https://shop.example/3.jpg"}),
    (lambda i: f"<a class='card' href='/p/{i}'><h3>Lamp model {i}</h3><p>Good light for desk {i}</p></a>",
     {"title": "Lamp model 3", "link": "https://shop.example/p/3"}),
    (lambda i: f"<article class='card'><a class='cover' href='/p/{i}' aria-label='Lamp {i}'></a><h3>Lamp {i}</h3><p>Good light for desk {i}</p></article>",
     {"title": "Lamp 3", "link": "https://shop.example/p/3"}),
    (lambda i: f"<div class='card'><a class='wish' href='/wishlist/{i}'>Save</a><h3><a href='/p/{i}'>Lamp {i}</a></h3><b class='price'>${i}.50</b></div>",
     {"title": "Lamp 3", "link": "https://shop.example/p/3", "price": "$3.50"}),
    (lambda i: f"<div class='card'><h3>Lamp {i}</h3><p>Good light for desk {i}</p><a class='btn' href='/p/{i}'>View details</a></div>",
     {"title": "Lamp 3", "link": "https://shop.example/p/3"}),
    (lambda i: f"<li class='product'><a href='/p/{i}'><h2>Lamp {i}</h2><span class='price'>"        # WooCommerce, some on sale
               + (f"<del><span class='amount'><bdi>₹{i}999</bdi></span></del> <ins><span class='amount'><bdi>₹{i}499</bdi></span></ins>" if i % 2 else
                  f"<span class='amount'><bdi>₹{i}999</bdi></span>") + "</span></a></li>",
     {"title": "Lamp 3", "link": "https://shop.example/p/3", "price": "₹3499", "old_price": "₹3999"}),
    (lambda i: f"<div class='card'><h3><a href='/p/{i}'>Lamp {i}</a></h3>" + (f"<b class='sale-price'>${i}.10</b>" if i in (3, 7) else f"<b class='price'>${i}.50</b>") + "</div>",
     {"title": "Lamp 3", "price": "$3.10"}),
    (lambda i: f"<div class='card'><h3><a href='/p/{i}'>Lamp {i}</a></h3><b class='price'>${i}.50</b>" + ("<i class='stock'>Sold out</i>" if i == 3 else "") + "</div>",
     {"title": "Lamp 3", "price": "$3.50", "availability": "Sold out"}),
    (lambda i: f"<div class='row'><div class='cell'><a href='/p/{i}'>Lamp {i}</a></div><div class='cell'>{i}0 cm</div><div class='cell'>{i} kg</div></div>",
     {"title": "Lamp 3", "link": "https://shop.example/p/3", "cell": "30 cm", "cell_2": "3 kg"}),
    (lambda i: f"<div class='film'><h3>Film {i}</h3><p>{'A long summary of what happens in the film and to whom. ' * 5}</p><span class='year'>200{i}</span><span class='country'>{'India' if i % 2 else 'Iran'}</span></div>",
     {"title": "Film 3", "year": "2003", "country": "India"}),
], ids=["whole card is a link", "card is the link", "link stretched over the card", "wishlist link first", "link on a button", "old and new price",
        "sale price has another class", "label on one item only", "table made of divs", "films without links"])
def test_card_layouts(card, expected):
    r = _items(card)
    assert len(r["rows"]) == 9 and r["main"], r
    assert {k: r["rows"][3].get(k) for k in expected} == expected
    assert all(row["title"] and (row["link"] if "link" in expected else True) and (row["price"] if "price" in expected else True) for row in r["rows"])


def _hashed(i):
    """An Indian shop whose build tool scrambles the class names."""
    return (f"<div class='cPHDOP'><div class='_75nlfW'><div data-id='M{i}'><a class='CGtC98' href='/phone-{i}/p/itm{i}'><div class='DByuf4'><img src='/{i}.jpeg?q=70'></div>"
            f"<div class='yKfJKb'><div class='KzDlHZ'>Phone {i} (Midnight Black, 64 GB)</div><div class='G4BRas'><ul><li class='J+igdf'>{i} GB RAM</li><li class='J+igdf'>1{i} cm display</li></ul></div>"
            f"<div class='hl05eU'><div class='Nx9bqj'>₹{i + 9},499</div><div class='yRaY8j'>₹<!-- -->{i + 12},999</div><div class='UkUFwK'><span>1{i}% off</span></div></div></div></a></div></div></div>")


def _woo(i):
    now = f"<span class='amount'><bdi><span class='symbol'>₹</span>{i}499.00</bdi></span>"
    was = f"<del aria-hidden='true'><span class='amount'><bdi><span class='symbol'>₹</span>{i}999.00</bdi></span></del><span class='screen-reader-text'>Original price was: ₹{i}999.00.</span>"
    return (f"<li class='product type-product post-{i}'><a href='/product/lamp-{i}/'>{'<span class=onsale>Sale!</span>' if i % 2 else ''}<img src='/l{i}.jpg'><h2 class='loop-product__title'>Lamp {i}</h2>"
            f"<span class='price'>{was if i % 2 else ''}<ins>{now}</ins><span class='screen-reader-text'>Current price is: ₹{i}499.00.</span></span></a><a href='?add-to-cart={i}' class='button'>Add to cart</a></li>")


def _shopify(i):
    label = "<span class='visually-hidden'>{}</span>".format
    was = f"<s class='price-item price-item--regular'>{f'Rs. {i},999.00' if i % 3 == 0 else ''}</s>"
    return (f"<li class='grid__item'><div class='card-wrapper'><div class='card__content'><h3 class='card__heading'><a href='/products/lamp-{i}'>Desk lamp {i}</a></h3><div class='price'><div class='price__regular'>{label('Regular price')}"
            f"<span class='price-item price-item--regular'>Rs. {i},299.00</span></div><div class='price__sale'>{label('Regular price')}<span>{was}</span>{label('Sale price')}<span class='price-item price-item--sale'>Rs. {i},299.00</span></div></div></div></div></li>")


def _job(i):
    return (f"<li><div class='base-card job-search-card'><a class='base-card__full-link' href='/jobs/view/{i}'><span class='sr-only'>Python Developer {i}</span></a><div class='base-search-card__info'><h3 class='base-search-card__title'>Python Developer {i}</h3>"
            f"<h4 class='base-search-card__subtitle'><a href='/company/{i}'>Company {i}</a></h4><span class='job-search-card__location'>Pune, India</span><time datetime='2026-12-1{i}'>{i} days ago</time></div></div></li>")


def _question(i):
    stat = "<div class='s-post-summary--stats-item'><span class='s-post-summary--stats-item-number'>{}</span> <span class='s-post-summary--stats-item-unit'>{}</span></div>".format
    return (f"<div class='s-post-summary'><div class='s-post-summary--stats'>{stat(i, 'votes')}{stat(i % 4, 'answers')}</div><div class='s-post-summary--content'><h3 class='s-post-summary--content-title'><a href='/questions/{i}'>How do I read file {i}?</a></h3>"
            f"<div class='s-post-summary--content-excerpt'>I have a large file and want to read part {i} of it without loading all of it ...</div></div></div>")


def _repository(i):
    return (f"<li class='col-12 d-flex public source' itemprop='owns' itemscope><div class='col-10'><h3><a href='/ann/repo{i}' itemprop='name codeRepository'>repo{i}</a> <span class='Label'>Public</span></h3>"
            f"<p class='col-9 color-fg-muted' itemprop='description'>Tools for maps, part {i}</p><div class='f6 color-fg-muted'><span class='ml-0 mr-3'><span class='repo-language-color'></span><span itemprop='programmingLanguage'>{'Python' if i % 2 else 'Rust'}</span></span></div></div></li>")


@pytest.mark.parametrize("card, expected", [
    (_hashed, {"title": "Phone 3 (Midnight Black, 64 GB)", "link": "https://shop.example/phone-3/p/itm3", "price": "₹12,499", "old_price": "₹15,999", "text": "3 GB RAM", "text_2": "13 cm display"}),
    (_woo, {"title": "Lamp 3", "link": "https://shop.example/product/lamp-3/", "price": "₹3499.00", "old_price": "₹3999.00"}),
    (_shopify, {"title": "Desk lamp 3", "link": "https://shop.example/products/lamp-3", "price": "Rs. 3,299.00", "old_price": "Rs. 3,999.00"}),
    (_job, {"title": "Python Developer 3", "link": "https://shop.example/jobs/view/3", "subtitle": "Company 3", "location": "Pune, India", "date": "2026-12-13"}),
    (_question, {"title": "How do I read file 3?", "link": "https://shop.example/questions/3", "stats_item_number": "3", "stats_item_number_2": "3"}),
    (_repository, {"title": "repo3", "link": "https://shop.example/ann/repo3", "description": "Tools for maps, part 3", "programming_language": "Python"}),
], ids=["scrambled class names", "WooCommerce", "Shopify", "job board", "questions", "repositories"])
def test_lists_of_well_known_sites(card, expected):
    r = _items(card)
    row = r["rows"][3]
    assert len(r["rows"]) == 9 and r["main"] and {k: row.get(k) for k in expected} == expected
    assert set(row) - set(expected) <= {"image", "tags", "description", "availability", "text", "text_3"}     # no columns of labels or copies
    assert all(x["title"] and x["link"] and (x["price"] if "price" in expected else True) for x in r["rows"])


def test_prices_that_are_not_an_old_price():
    r = _items(lambda i: f"<div class='card'><h3><a href='/p/{i}'>Lamp {i}</a></h3><b class='price'>₹{i + 1},499</b><span class='price-note'>₹40 delivery</span><span class='unit-price'>₹{i + 1}9/kg</span></div>")
    assert r["rows"][3]["price"] == "₹4,499" and "old_price" not in r["columns"]
    r = _items(lambda i: f"<div class='card'><h3><a href='/p/{i}'>Lamp {i}</a></h3><s class='price'>₹{i + 1},499</s></div>")
    assert r["rows"][3]["price"] == "₹4,499"                    # the only one there is


def test_front_page_whose_stories_are_promos():
    """The BBC's: headlines in class="promo-text". They used to be thrown away as advertising."""
    story = "<li><div class='promo-image'><img src='/{0}.jpg' alt='Photo {0}'></div><div class='promo-text'><h3><a href='/hindi/articles/c{0}'>हिमाचल में बारिश की ख़बर {0}</a></h3><p>राज्य के कई ज़िलों में भारी बारिश के बाद सड़कें बंद हैं, ख़बर {0}</p></div></li>".format
    d = doc("<main><h2>प्रमुख समाचार</h2><ul>" + "".join(story(i) for i in range(12)) + "</ul></main><div class='promo'><a href='/app'>Get our app</a></div>")
    assert document_text(d).count("हिमाचल में बारिश") == 12 and len(d["images"]) == 12
    assert d["records"]["main"] and d["records"]["rows"][3]["link"] == "https://site.example/hindi/articles/c3"
    ad = doc(f"<article><h1>Story</h1>{FILL * 3}<div class='promo'><h3><a href='/buy'>Buy our umbrella today</a></h3></div></article>")
    assert "umbrella" not in document_text(ad)


def test_an_error_in_item_detection_does_not_lose_the_page(monkeypatch):
    from app.scraping import extractor
    monkeypatch.setattr(extractor, "detect_records", lambda *a: 1 / 0)
    d = doc(f"<article><h1>Story</h1>{FILL * 3}</article>")
    assert "normal sentence" in document_text(d) and "records" not in d


def test_quotes_keep_the_author_link_and_lose_the_label():
    r = _items(lambda i: f"<div class='quote'><span class='text'>“Saying number {i} is short but means a great deal.”</span><span>by <small class='author'>Author {i}</small>"
                         f"<a href='/author/{i}'>(about)</a></span><div class='tags'>Tags: <a class='tag' href='/tag/a{i}'>life{i}</a><a class='tag' href='/tag/b{i}'>love{i}</a></div></div>")
    assert r["rows"][2]["link"] == "https://shop.example/author/2" and r["rows"][2]["tags"] == "life2; love2"
    assert not any("Tags:" in str(v) for row in r["rows"] for v in row.values())


@pytest.mark.parametrize("section", [
    lambda i: f"<section><h2 id='s{i}'>Part {i}</h2>{'<p>' + SENTENCE * 4 + '</p>'}</section>",
    lambda i: f"<div class='css-story'><p>{SENTENCE * 3} The deal of May {i + 1}, 2024 was worth $20 billion to the farmers of the country.</p><p>{SENTENCE}</p></div>",
    lambda i: f"<dl class='py function'><dt class='sig' id='m.f{i}'><span class='pre'>m.</span><span class='name'>f{i}</span>(<em>x</em>)<a class='headerlink' href='#m.f{i}'>¶</a></dt><dd><p>{SENTENCE * 3}</p></dd></dl>",
    lambda i: f"<div class='markdown-heading'><h2>Part {i} of it</h2><a class='anchor' href='#part-{i}'></a></div><p>{SENTENCE * 2}</p>",
], ids=["sections", "paragraphs with prices and dates", "functions in documentation", "headings with an anchor"])
def test_parts_of_an_article_are_not_items(section):
    r = _items(section, 8)
    assert not r["rows"], r["rows"][:2]


def test_related_stories_beside_an_article_are_not_the_main_list():
    story = "".join(f"<p>Sentence {i} of the story tells what happened on that day in the town by the river.</p>" for i in range(12))
    more = "".join(f"<li class='teaser'><a href='/s/{i}'><h4>Another story {i} from the same week</h4></a><p>Teaser {i} that says what the other story is about, in one line.</p></li>" for i in range(30))
    d = doc(f"<article><h1>The flood</h1>{story}</article><div class='more'><ul>{more}</ul></div>", "<meta property='og:type' content='article'>")
    assert "Another story 7" not in document_text(d) and not (d.get("records") or {}).get("main")
    assert "Sentence 3 of the story" in data_x.to_csv([d], {})[0].decode("utf-8-sig")


def test_old_government_page_keeps_its_links():
    """India Meteorological Department, Shimla: titles in <u>, links on lines of their own. Trafilatura makes one paragraph of it."""
    def box(title, links):
        return f"<div style='border-style: solid'><u class='redfont'>{title}</u><!-- <a href='old.pdf'>Old</a> --><br>" + "<br>".join(f"<a href='{h}'>{t}</a>" for t, h in links) + "</div>"
    d = doc("<div class='row'><font size=6>Meteorological Centre, Shimla</font><br><font size=6>MONSOON IN HP - 2024</font></div><div class='row'><div class='col-md-2 leftmenu'>"
            + box("Monsoon Statistics", [("Report on SouthWest Monsoon 2024", "m24.pdf"), ("Advance Of SouthWest Monsoon 2024", "onset.JPG"), ("Withdrawal Of SouthWest Monsoon 2024", "wd.png")])
            + box("Seasonal Rainfall", [("Monthwise Seasonal Rainfall Table", "mm.pdf"), ("Cummulative Rainfall Table", "ym.pdf")])
            + box("Summary of 6 Years", [(f"Monsoon in {y}", f"main{y}.html") for y in range(2018, 2024)])
            + box("Weekly Activity", [("Weekly Rainfall", "wr.pdf"), ("Time Series of Weekly Rainfall", "wr.JPG")])
            + "</div><center><iframe src='m24.pdf'></iframe></center></div>", url="https://met.example/shimla/monsoon/main2024.html")
    assert len(d["links"]) == 13 and any(lk["url"] == "https://met.example/shimla/monsoon/main2019.html" for lk in d["links"])
    lists = [b["items"] for b in d["content"] if b["type"] == "list"]
    assert ["Report on SouthWest Monsoon 2024", "Advance Of SouthWest Monsoon 2024", "Withdrawal Of SouthWest Monsoon 2024"] in lists
    assert [r["title"] for r in d["records"]["rows"]] == ["Monsoon Statistics", "Seasonal Rainfall", "Summary of 6 Years", "Weekly Activity"]


def test_lines_of_text_stay_text():
    d = doc(f"<main><h1>Office</h1>{FILL}<p>12 Mall Road<br>Shimla<br><a href='/map'>Map</a></p><div>See <a href='/a'>this</a><br>or <a href='/b'>that</a> page</div></main>")
    assert not [b for b in d["content"] if b["type"] == "list"] and "12 Mall Road Shimla" in document_text(d)


def test_editing_links_are_not_content():
    d = doc("<main><h1>Topic</h1>" + "".join(
        f"<section><div class='mw-heading'><h2>History {i}</h2><span class='mw-editsection'><span>[</span><a href='/w/index.php?action=edit&section={i}'>edit</a><span>]</span></span></div>"
        f"<table class='ambox'><tr><td>This section contains instructions or advice.</td></tr></table>{FILL}</section>" for i in range(4))
        + f"<h2>Notes<a class='headerlink' href='#notes'>¶</a></h2>{FILL}</main>")
    t = document_text(d)
    assert "edit" not in t and "advice" not in t and "¶" not in t and t.count("History") == 4


@pytest.mark.parametrize("attrs, src", [
    ("src='data:image/gif;base64,R0' srcset='/small.jpg 300w, /big.jpg 900w, '", "/big.jpg"),
    ("srcset='https://cdn.example/w_900,h_600/a.jpg 900w, https://cdn.example/w_300,h_200/a.jpg 300w'", "https://cdn.example/w_900,h_600/a.jpg"),
    ("src='/placeholder.gif' data-src='/real.jpg'", "/real.jpg"), ("srcset='/only.jpg'", "/only.jpg"), ("src='' srcset=' , '", None),
])
def test_addresses_of_lazy_images(attrs, src):
    assert_images(attrs, src)


@pytest.mark.parametrize("attrs, src", [
    ("src='https://images.cdn.example/photo-15?w=900&fm=webp'", "https://images.cdn.example/photo-15?w=900&fm=webp"),
    ("src='https://count.example/na/bf34' width='1' height='1'", None),
    ("src='/fallback.svg' data-src='/real.jpg' width='0' height='0'", "/real.jpg"),
    ("data-src='data:image/gif;base64,R0' data-srcset='/s.jpg 300w, /real.jpg 980w' width='3' height='2'", "/real.jpg"),
    ("src='/missing-image.svg' data-srcset='/s.jpg 320w, /real.jpg 1200w, /huge.jpg 4000w'", "/real.jpg"),
    ("src='//:0'", None),
], ids=["address without .jpg", "invisible counter", "size not known yet", "ratio as size", "stand-in picture", "no address yet"])
def test_pictures_and_counters(attrs, src):
    assert_images(attrs, src)


def test_page_that_uses_our_own_stand_in_address():
    d = doc(f"<main><h1>Photo</h1>{FILL}<p><img src='https://image.invalid/99999.jpg'></p><graphic src='https://image.invalid/77777.jpg'></graphic>{FILL}</main>")
    assert d["images"][0]["src"] == "https://image.invalid/99999.jpg"


def assert_images(attrs, src):
    want = src and (src if src.startswith("http") else "https://shop.example" + src)
    d = doc(f"<main><h1>Photo</h1>{FILL}<p><img {attrs}></p>{FILL}</main>", url="https://shop.example/x")
    assert [i["src"] for i in d["images"]] == ([want] if want else [])
    r = _items(lambda i: f"<div class='card'><a href='/p/{i}'><img {attrs}></a><h3><a href='/p/{i}'>Lamp {i}</a></h3></div>", 3)
    assert {row.get("image") for row in r["rows"]} == {want}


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
