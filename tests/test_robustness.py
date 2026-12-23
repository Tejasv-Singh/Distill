"""Fetching, crawling and security against a website that does everything wrong."""
import asyncio
import time

import pytest

from app.config import settings
from app.db import Project, ScrapingJob, ensure_db, local_user_id, session
from app.schemas import ScrapeRequest
from app.scraping import fetcher as fetcher_mod
from app.scraping.discovery import Robots, RobotsRules, discover_sitemap_urls, find_next_link, robots_token
from app.scraping.fetcher import Fetcher, FetchError, decode_html
from app.scraping.pipeline import JobControl, run_scrape_job
from app.security import UnsafeURL, count_words, join_url, normalize_url, resolve_public, safe_filename, same_site


def run(coro, seconds=60):
    return asyncio.run(asyncio.wait_for(coro, seconds))


def fetch(url, mode="static"):
    """("ok", page) or (kind of error, message)."""
    async def go():
        f = Fetcher()
        try:
            return "ok", await f.fetch(url, mode)
        except FetchError as e:
            return e.kind, str(e)
        finally:
            await f.close()
    return run(go())


def scrape(**req):
    """Run a real job and return what a user would see."""
    ensure_db()
    r = ScrapeRequest(**req)
    with session() as s:
        p = Project(user_id=local_user_id(), name="t", source_url=r.urls[0], config={})
        s.add(p)
        s.flush()
        j = ScrapingJob(project_id=p.id)
        s.add(j)
        s.flush()
        pid, jid = p.id, j.id
    run(run_scrape_job(pid, jid, r))
    with session() as s:
        j, p = s.get(ScrapingJob, jid), s.get(Project, pid)
        return {"status": j.status, "error": j.error_message, "detail": j.detail, "urls": [x.url for x in p.pages],
                "errors": [e["kind"] for e in j.page_errors or []]}


# ----------------------------------------------------------------- encodings
@pytest.mark.parametrize("path,expected", [
    ("/bad-charset", "ordinary words"), ("/bad-meta", "ordinary words"), ("/meta-utf16", "ordinary words"),
    ("/bom-utf16", "ordinary words"), ("/cp1252", "\u201cSmart quotes\u201d \u2013 it\u2019s 5\u20ac"),
    ("/sjis", "\u2460\u9ad9"), ("/gb2312", "\u9555")])
def test_encodings_are_read_like_a_browser(hostile, path, expected):
    kind, page = fetch(hostile.url + path)
    assert kind == "ok" and expected in page.html and "\ufffd" not in page.html


def test_utf8_wrongly_labelled_latin1_is_detected():
    assert decode_html("caf\u00e9 \u20ac".encode(), {"content-type": "text/html; charset=iso-8859-1"}) == "caf\u00e9 \u20ac"


# ------------------------------------------------------------ broken answers
@pytest.mark.parametrize("path,kinds", [
    ("/redirect-broken", {"connection"}), ("/redirect-loop", {"connection"}), ("/bad-gzip", {"connection"}),
    ("/cut-off", {"connection"}), ("/huge", {"too_large"}), ("/pdf", {"not_html"})])
def test_broken_answers_become_friendly_errors(hostile, path, kinds):
    kind, message = fetch(hostile.url + path)
    assert kind in kinds and message


def test_impossible_host_names_are_friendly_errors():
    for url in ("http://" + "a" * 70 + ".example/", "http://a..example/", "http://[broken/"):
        assert fetch(url)[0] in ("dns", "blocked_url")


def test_slow_drip_cannot_hold_a_job(hostile, monkeypatch):
    monkeypatch.setattr(settings, "request_timeout", 1.0)
    t = time.time()
    assert fetch(hostile.url + "/drip")[0] == "timeout" and time.time() - t < 10


def test_next_address_is_tried_when_the_first_is_dead(hostile, monkeypatch):
    async def fake(url):
        return ["2001:db8::1", "127.0.0.1"]          # an IPv6 address that goes nowhere, then the real one
    monkeypatch.setattr(fetcher_mod, "resolve_public", fake)
    monkeypatch.setattr(fetcher_mod, "_USING_PROXY", False)
    assert fetch(hostile.url + "/ok")[0] == "ok"


def test_bot_walls_and_ordinary_captcha_forms(hostile):
    assert fetch(hostile.url + "/contact")[0] == "ok"
    assert fetch(hostile.url + "/challenge")[0] == "bot_protection"


def test_international_domain_names():
    assert normalize_url("https://m\u00fcnchen.de/stra\u00dfe").startswith("https://xn--mnchen-3ya.de/")
    with pytest.raises(UnsafeURL):
        normalize_url("https://" + "x" * 64 + ".com/")


# ------------------------------------------------------------------ crawling
CRAWL = {"max_pages": 10, "max_depth": 1, "delay_seconds": 0}


def test_crawl_follows_a_site_that_redirects_to_its_real_host(hostile):
    """example.com -> www.example.com: every link is on the second host."""
    r = scrape(urls=[hostile.url + "/leave"], mode="crawl", crawl=CRAWL)
    assert r["status"] == "done" and len(r["urls"]) > 3 and all("127.0.0.1" in u for u in r["urls"])
    assert same_site("https://example.com/a", "https://www.example.com/b")
    assert not same_site("https://example.com/", "https://shop.example.com/") and not same_site("http://a.com:80/", "http://a.com:81/")


def test_crawl_saves_a_page_once_and_stays_on_the_site(hostile):
    r = scrape(urls=[hostile.url + "/dup"], mode="crawl", crawl=CRAWL)
    assert sorted(u.split("/", 3)[3] for u in r["urls"]) == ["canon/", "dup"]
    assert "off_site" in r["errors"]


def test_one_bad_page_or_selector_never_ends_the_job(hostile):
    r = scrape(urls=[hostile.url + p for p in ("/redirect-broken", "/pdf", "/ok")])
    assert r["status"] == "done" and len(r["urls"]) == 1 and len(r["errors"]) == 2
    r = scrape(urls=[hostile.url + "/many"], mode="crawl", crawl={**CRAWL, "max_pages": 4, "next_page_selector": "li..next[["})
    assert r["status"] == "done" and len(r["urls"]) == 4 and r["errors"] == ["selector"]        # reported once


def test_absurd_crawl_delay_stops_after_one_page(hostile):
    hostile.robots = b"User-agent: *\nCrawl-delay: 86400\n"
    r = scrape(urls=[hostile.url + "/many"], mode="crawl", crawl=CRAWL)
    assert len(r["urls"]) == 1 and "robots.txt asks crawlers to wait" in r["detail"]


def test_time_limit_keeps_what_was_scraped(hostile, monkeypatch):
    monkeypatch.setattr(settings, "job_time_limit", 1.5)
    r = scrape(urls=[hostile.url + "/many"], mode="crawl", crawl={**CRAWL, "delay_seconds": 0.5})
    assert r["status"] == "done" and 1 <= len(r["urls"]) < 10 and "time limit" in r["detail"]


def test_cancel_interrupts_the_wait_between_pages(hostile):
    async def go():
        r = ScrapeRequest(urls=[hostile.url + "/many"], mode="crawl", crawl={**CRAWL, "delay_seconds": 25})
        ensure_db()
        with session() as s:
            p = Project(user_id=local_user_id(), name="t", source_url=r.urls[0], config={})
            s.add(p)
            s.flush()
            j = ScrapingJob(project_id=p.id)
            s.add(j)
            s.flush()
            pid, jid = p.id, j.id
        task = asyncio.create_task(run_scrape_job(pid, jid, r))
        await asyncio.sleep(1)
        with session() as s:                       # as another server instance would do it
            s.get(ScrapingJob, jid).status = "cancelled"
        assert jid not in JobControl.cancelled
        await asyncio.wait_for(task, 8)
        with session() as s:
            assert s.get(ScrapingJob, jid).status == "cancelled" and s.get(Project, pid).scraping_status == "done"
    asyncio.run(go())


# --------------------------------------------------------- robots + sitemaps
def test_robots_rules_follow_the_standard():
    r = RobotsRules("User-agent: *\nDisallow: /*?sort=\nDisallow: /*.php$\nDisallow: /shop/\nAllow: /shop/public/\n", "distill")
    ok = lambda p: r.allowed("https://a.example" + p)  # noqa: E731
    assert [ok(p) for p in ("/x?sort=1", "/a.php", "/a.php5", "/shop/x", "/shop/public/x", "/ok")] == [False, False, True, False, True, True]
    mine = RobotsRules("User-agent: Distill\nDisallow: /\n\nUser-agent: *\nDisallow:\nCrawl-delay: 3", "distill")
    assert not mine.allowed("https://a.example/") and mine.delay is None
    assert robots_token("Mozilla/5.0 (compatible; Distill/2.0; +https://x)") == "distill" == robots_token("Distill/2.0")
    assert RobotsRules("Disallow: /\nnonsense\n\x00:\nUser-agent", "distill").allowed("https://a.example/x")


def test_damaged_and_hostile_sitemaps(hostile):
    async def go():
        f = Fetcher()
        try:
            return await discover_sitemap_urls(f, Robots(f), hostile.url + "/")
        finally:
            await f.close()
    hostile.robots = f"Sitemap: {hostile.url}/cut.xml.gz\nSitemap: http://[broken\nSitemap: {hostile.url}/bomb.xml.gz".encode()
    from tests.hostile_site import gzip_bomb
    hostile.bomb = gzip_bomb(300)
    t = time.time()
    assert isinstance(run(go()), list) and time.time() - t < 20


@pytest.mark.parametrize("body,expected", [
    ("<link rel=next href=/p2>", "/p2"), ("<ul><li class=next><a href='?page=2'>x</a></li></ul>", "/list?page=2"),
    ("<a class='carousel-control-next' href='#c'>Next</a><a href='/2'>Next \u203a</a>", "/2"),
    ("<ul class='pagination'><li class='active'><a href='?page=1'>1</a></li><li><a href='?page=2'>2</a></li></ul>", "/list?page=2"),
    ("<ul class='pagination'><li><a href='?page=1'>1</a></li><li class='active'><a href='?page=2'>2</a></li></ul>", None)])
def test_next_page_detection(body, expected):
    got = find_next_link(f"<html><body>{body}</body></html>", "https://a.example/list")
    assert got == (join_url("https://a.example/list", expected) if expected else None)


# ------------------------------------------------------------------ security
def test_private_addresses_in_every_disguise():
    for url in ("http://[64:ff9b::a9fe:a9fe]/", "http://[2002:7f00:1::]/", "http://[::ffff:10.0.0.1]/", "http://[fd00::1]/", "http://0x7f.1/"):
        with pytest.raises(UnsafeURL):
            run(resolve_public(url))
    assert run(resolve_public("http://[64:ff9b::808:808]/"))       # a public IPv4 address behind NAT64


@pytest.mark.parametrize("path", ["/fetch", "/iframe", "/socket", "/to-internal"])
def test_browser_cannot_be_sent_to_a_private_address(hostile, path):
    """Through a script's request, a frame, a WebSocket and a redirect of the page itself."""
    kind, page = fetch(hostile.url + path, "js")
    if kind == "js_failed" and "browser" in str(page):
        pytest.skip("no headless browser available")
    assert not hostile.hits[("127.0.0.1", "/secret")] and not hostile.hits[("127.0.0.1", "/ws")]
    assert "TOP-SECRET" not in getattr(page, "html", "")


def test_browser_renders_and_survives_an_endless_script(hostile):
    kind, page = fetch(hostile.url + "/js", "auto")
    if not getattr(page, "rendered", False):
        pytest.skip("no headless browser available")
    assert "Rendered by script" in page.html
    t = time.time()
    kind, message = fetch(hostile.url + "/busy-loop", "js")
    assert kind == "js_failed" and "never finishes" in message and time.time() - t < 30


def test_text_helpers():
    assert count_words("one two three") == 3 and count_words("\u8fd9\u662f\u4e00\u7bc7\u4e2d\u6587\u6587\u7ae0") >= 4
    assert safe_filename("con") == "_con" and safe_filename("\u0936\u093f\u092e\u0932\u093e report") != "output"
    assert join_url("https://a.example/", "http://[broken") is None
    assert join_url("https://a.example/x/", " my file.pdf\n") == "https://a.example/x/my%20file.pdf"
