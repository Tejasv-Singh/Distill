"""The scrape job: connect -> fetch -> extract -> structure -> prepare, with persistence."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from ..config import settings
from ..db import Project, ScrapedPage, ScrapingJob, session, update_row
from ..schemas import ScrapeRequest
from ..security import UnsafeURL, resolve_public, same_site
from ..storage import get_storage
from .discovery import Robots, discover_sitemap_urls, find_next_link, is_crawlable, url_passes
from .extractor import extract_document, page_links
from .fetcher import FetchError, Fetcher, Page
from .selectors import extract_rows

log = logging.getLogger("distill")

STAGES = ["connecting", "fetching", "extracting", "structuring", "preparing"]
STAGE_LABEL = {
    "queued": "Waiting to start",
    "connecting": "Connecting to website",
    "fetching": "Fetching webpage",
    "extracting": "Extracting content",
    "structuring": "Structuring information",
    "preparing": "Preparing output",
    "done": "Done",
    "failed": "Failed",
}
MAX_ROBOTS_DELAY = 60          # seconds; a site asking for more gets one page per job
MAX_EXTRACT_SECONDS = 120


class JobControl:
    """Cancel flags. The set is instant within this process; the job's row in the database carries
    the request between serverless instances, where the "Cancel" click may land on another one."""
    cancelled: set[str] = set()

    @classmethod
    def is_cancelled(cls, job_id: str) -> bool:
        if job_id in cls.cancelled:
            return True
        with session() as s:
            status = s.query(ScrapingJob.status).filter_by(id=job_id).scalar()
        return status is None or status == "cancelled"       # None: the project was deleted


async def _pause(job_id: str, seconds: float) -> bool:
    """Wait between pages, but notice a cancel within a second. False if cancelled."""
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        if job_id in JobControl.cancelled or (left > 1 and await asyncio.to_thread(JobControl.is_cancelled, job_id)):
            return False
        await asyncio.sleep(min(1.0, left))
    return True


def _update_job(job_id: str, **kw) -> None:
    update_row(ScrapingJob, job_id, **kw)


def _set_project(project_id: str, **kw) -> bool:
    return update_row(Project, project_id, **kw)


def _start_job(project_id: str, job_id: str) -> bool:
    """queued -> running. False when it was cancelled (or its project deleted) while waiting."""
    with session() as s:
        if not s.query(ScrapingJob).filter_by(id=job_id, status="queued").update({"status": "running"}, synchronize_session=False):
            return False
        s.query(Project).filter_by(id=project_id).update({"scraping_status": "running"}, synchronize_session=False)
        return True


def page_summary(doc: dict) -> dict:
    """What lists and the project screen show, stored apart from the content so that they don't
    have to load every page's full text."""
    return {k: doc.get(k) for k in ("site_type", "stats", "author", "published_date", "description", "extractor", "warnings")} | {
        "rendered": doc.get("rendered_with_browser"), "rows": len(doc.get("rows") or []),
        "records": len((doc.get("records") or {}).get("rows") or [])}


def _of_job(page: ScrapedPage, job_id: str) -> bool:
    return (page.page_metadata or {}).get("job") == job_id


def published_pages(project: Project) -> list[ScrapedPage]:
    """The pages to work with. During a re-scrape that is still the previous version: the new pages
    replace it only once the job has finished."""
    pages = list(project.pages)
    if project.scraping_status in ("queued", "running") and project.jobs:
        old = [pg for pg in pages if not _of_job(pg, project.jobs[0].id)]
        return old or pages
    return pages


def _publish(project_id: str, job_id: str, keep_old: bool) -> int:
    """End of a job. Its pages replace those of earlier scrapes, or, when it failed or was cancelled
    and an earlier version exists (keep_old), that version stays and the partial one goes.
    A page scraped again keeps its id, so outputs made from chosen pages can be regenerated.
    Returns the number of pages the project now has."""
    try:
        return _swap_pages(project_id, job_id, keep_old)
    except (StaleDataError, IntegrityError):               # the project was deleted at this very moment
        return 0


def _swap_pages(project_id: str, job_id: str, keep_old: bool) -> int:
    with session() as s:
        p = s.get(Project, project_id)
        if not p:
            return 0
        new = [pg for pg in p.pages if _of_job(pg, job_id)]
        old = [pg for pg in p.pages if not _of_job(pg, job_id)]
        if old and (keep_old or not new):
            for pg in new:
                s.delete(pg)
            return len(old)
        by_url = {pg.url: pg for pg in old}
        for pg in new:
            prev = by_url.pop(pg.url, None)
            if prev:
                for col in ("position", "title", "extracted_content", "page_metadata"):
                    setattr(prev, col, getattr(pg, col))
                s.delete(pg)
        for pg in by_url.values():
            s.delete(pg)
        return len(new)


def _extract(page: Page, req: ScrapeRequest) -> tuple[dict, str | None]:
    """Page -> document (with precise-mode rows). Runs in a worker thread."""
    doc = extract_document(page.html, page.url, page.rendered)
    js_err = page.headers.get("x-distill-js-error")
    if js_err:
        doc["warnings"] = [*(doc.get("warnings") or []), js_err]
    doc["rows"], problem = [], None
    if req.data_extraction and req.data_extraction.fields:
        try:
            doc["rows"] = extract_rows(page.html, page.url, req.data_extraction.item_selector,
                                       req.data_extraction.fields)
        except ValueError as e:
            problem = str(e)
    return doc, problem


def _links(page: Page, req: ScrapeRequest, depth: int, max_depth: int) -> tuple[list[tuple[str, int, bool]], str | None]:
    """Links to follow from a page: [(url, depth, is_next_page)]. A selector with a typo is
    reported and skipped. Runs in a worker thread."""
    crawl, out, problem = req.crawl, [], None
    try:
        if crawl.next_page_selector == "auto":
            nxt = find_next_link(page.html, page.url)
            out += [(nxt, depth, True)] if nxt else []
        elif crawl.next_page_selector:
            # pagination doesn't add depth
            out += [(u, depth, True) for u in page_links(page.html, page.url, crawl.next_page_selector)[:1]]
    except Exception as e:  # noqa: BLE001  (soupsieve raises several types)
        problem = f"The “next page” selector isn't valid CSS: {str(e).splitlines()[0][:150]}"
    if depth < max_depth:
        try:
            out += [(u, depth + 1, False) for u in page_links(page.html, page.url, crawl.link_selector)]
        except Exception as e:  # noqa: BLE001
            problem = f"The link selector isn't valid CSS: {str(e).splitlines()[0][:150]}"
    return out, problem


async def run_scrape_job(project_id: str, job_id: str, req: ScrapeRequest) -> None:
    if not await asyncio.to_thread(_start_job, project_id, job_id):
        JobControl.cancelled.discard(job_id)
        return
    fetcher = Fetcher()
    robots = Robots(fetcher)
    errors: list[dict] = []
    notes: list[str] = []            # why the job stopped early, if it did
    saved = 0
    start = time.monotonic()
    first_page: Page | None = None
    crawl = req.crawl
    crawling = req.mode == "crawl"
    max_pages = min(crawl.max_pages, settings.max_pages_cap) if crawling else len(req.urls)
    max_depth = min(crawl.max_depth, settings.max_depth_cap) if crawling else 0

    next_write = 0.0

    async def progress(stage: str, frac: float, detail: str = "") -> None:
        """Report progress, but spend at most a fifth of the time on it: a database on another
        continent needs a quarter of a second per write."""
        nonlocal next_write
        t = time.monotonic()
        if t < next_write and stage not in ("connecting", "preparing"):
            return
        await asyncio.to_thread(_update_job, job_id, stage=stage, progress=round(min(max(frac, 0), 0.99), 3),
                                detail=detail[:500], page_errors=errors[-50:])
        next_write = time.monotonic() + 4 * (time.monotonic() - t)

    def fail(url: str, kind: str, message: str) -> None:
        if not any(e["error"] == message and e["kind"] == "selector" for e in errors):   # once, not per page
            errors.append({"url": url, "error": message, "kind": kind})

    async def finish(status: str, message: str | None) -> None:
        pages = await asyncio.to_thread(_publish, project_id, job_id, status != "done")
        await asyncio.to_thread(
            _update_job, job_id, status=status, stage="done" if saved and status != "failed" else "failed", progress=1.0,
            detail=" ".join([f"{saved} page(s) in {time.monotonic() - start:.1f}s", *notes])[:500],
            page_errors=errors[-50:], error_message=message, completed_at=datetime.now(timezone.utc))
        await asyncio.to_thread(_set_project, project_id, scraping_status="done" if pages else status)

    try:
        # ---- 1. connecting: validate hosts, read robots.txt, discover sitemap
        await progress("connecting", 0.02, req.urls[0])
        queue: deque[tuple[str, int]] = deque()
        seen: set[str] = set()
        for u in req.urls:
            try:
                await resolve_public(u)
            except UnsafeURL as e:
                fail(u, "blocked_url", str(e))
                continue
            queue.append((u, 0))
            seen.add(u)
        if not queue:
            raise FetchError("blocked_url", errors[0]["error"] if errors else "")

        # Hosts the crawl may visit. The host a start URL redirects to is added below:
        # example.com often moves to www.example.com or shop.example.com.
        home = list(req.urls)

        def on_site(u: str) -> bool:
            return not crawl.same_domain or any(same_site(u, h) for h in home)

        if crawling and crawl.use_sitemap:
            await progress("connecting", 0.04, "Reading sitemap")
            for u in await discover_sitemap_urls(fetcher, robots, req.urls[0], limit=max_pages * 5):
                if u not in seen and on_site(u) and url_passes(u, crawl.include_patterns, crawl.exclude_patterns):
                    seen.add(u)
                    queue.append((u, 1))
        robots_delay = (await robots.crawl_delay(req.urls[0]) if crawl.respect_robots else None) or 0
        delay = max(crawl.delay_seconds, settings.min_delay if crawling else 0, robots_delay)

        # ---- 2-4. per page
        attempted = position = 0
        last_fetch = 0.0
        final_urls: set[str] = set()
        cancelled = False
        while queue and attempted < max_pages:
            if await asyncio.to_thread(JobControl.is_cancelled, job_id):
                cancelled = True
                break
            if settings.job_time_limit and time.monotonic() - start > settings.job_time_limit and attempted:
                notes.append(f"Stopped at the {settings.job_time_limit:.0f} s time limit with {len(queue)} page(s) left to visit.")
                break
            if attempted and robots_delay > MAX_ROBOTS_DELAY:
                notes.append(f"Stopped after one page: robots.txt asks crawlers to wait {robots_delay:.0f} s between pages.")
                break
            url, depth = queue.popleft()
            attempted += 1
            base = (attempted - 1) / max_pages
            step = 1 / max_pages * 0.9
            await progress("fetching", 0.05 + base * 0.9, url)
            try:
                if crawl.respect_robots and not await robots.allowed(url):
                    raise FetchError("robots")
                wait = delay - (time.monotonic() - last_fetch)
                if wait > 0 and last_fetch and not await _pause(job_id, wait):
                    cancelled = True
                    break
                last_fetch = time.monotonic()
                page = await fetcher.fetch(url, req.render, req.wait_for_selector, req.scroll_steps)
                if page.url in final_urls:       # /a and /a/ often redirect to one page
                    continue
                if depth == 0 and url in req.urls:
                    home.append(page.url)
                elif crawling and not on_site(page.url):
                    raise FetchError("off_site")
                final_urls.add(page.url)
                seen.add(page.url)
            except FetchError as e:
                fail(url, e.kind, str(e))
                continue
            except Exception as e:  # noqa: BLE001  (one odd page must not end the job)
                log.exception("fetching %s failed", url)
                fail(url, "unexpected", f"Unexpected error: {type(e).__name__}: {str(e)[:200]}")
                continue

            await progress("extracting", 0.05 + (base + step * 0.5) * 0.9, page.url)
            try:
                doc, problem = await asyncio.wait_for(asyncio.to_thread(_extract, page, req), MAX_EXTRACT_SECONDS)
            except asyncio.TimeoutError:
                fail(url, "extraction", "The page is too complex: extracting its content took too long.")
                continue
            except Exception as e:  # noqa: BLE001
                log.exception("extracting %s failed", url)
                fail(url, "extraction", f"Extraction failed: {type(e).__name__}: {str(e)[:200]}")
                continue
            if problem:
                fail(url, "selector", problem)

            empty = doc["stats"]["word_count"] < 5 and not doc["tables"] and not doc["rows"]
            if empty and page.headers.get("x-distill-js-error"):   # an empty JS shell we couldn't render: say why
                fail(page.url, "js_failed",
                     "This page builds its content with JavaScript and the headless browser isn't available. " +
                     ("Run `python -m playwright install chromium`, then re-scrape." if settings.js_rendering else
                      "This deployment runs without a browser; scrape it with Distill running on your computer."))
            elif empty:
                fail(page.url, "empty", FetchError("empty").args[0])
            else:
                await progress("structuring", 0.05 + (base + step * 0.8) * 0.9, page.url)
                try:
                    await asyncio.to_thread(_save_page, project_id, job_id, position, page, doc, depth)
                except IntegrityError:           # the project was deleted a moment ago
                    cancelled = True
                    break
                position += 1
                saved += 1
                if first_page is None:
                    first_page = page
                    extra = {"name": doc["title"][:200]} if not req.name and len(req.urls) == 1 and not crawling else {}
                    await asyncio.to_thread(_set_project, project_id, site_type=doc["site_type"], source_url=page.url, **extra)

            # queue more pages (also from a page without content of its own, such as a menu)
            if crawling:
                candidates, problem = await asyncio.to_thread(_links, page, req, depth, max_depth)
                if problem:
                    fail(url, "selector", problem)
                for u, d, is_next in candidates:
                    # include patterns filter discovered links, not "next page" hops; exclude always applies
                    if u in seen or not is_crawlable(u) or not on_site(u) or not url_passes(
                            u, [] if is_next else crawl.include_patterns, crawl.exclude_patterns):
                        continue
                    seen.add(u)
                    queue.append((u, d))

        # ---- 5. preparing: screenshot + final status
        if first_page and not cancelled and settings.take_screenshots and settings.js_rendering:
            await progress("preparing", 0.97, "Capturing preview")
            try:
                png = await asyncio.wait_for(fetcher.screenshot_html(first_page.html, first_page.url), 25)
                if not await asyncio.to_thread(JobControl.is_cancelled, job_id):
                    key = await asyncio.to_thread(get_storage().put, preview_key(project_id), png, "image/png")
                    if not await asyncio.to_thread(_set_project, project_id, screenshot_path=key):
                        await asyncio.to_thread(get_storage().delete, key)
            except Exception:  # noqa: BLE001  (preview is optional)
                pass

        if cancelled or await asyncio.to_thread(JobControl.is_cancelled, job_id):
            await finish("cancelled", None if saved else "You cancelled this scrape before any page was finished.")
        elif saved:
            await finish("done", None)
        else:
            await finish("failed", errors[0]["error"] if errors else "No pages could be scraped.")
    except asyncio.CancelledError:       # the assistant was stopped, or the server is shutting down
        pages = _publish(project_id, job_id, keep_old=True)
        _update_job(job_id, status="cancelled", stage="failed", progress=1.0, page_errors=errors[-50:],
                    error_message="Stopped before it finished.", completed_at=datetime.now(timezone.utc))
        _set_project(project_id, scraping_status="done" if pages else "cancelled")
        raise
    except FetchError as e:
        await finish("failed", str(e))
    except Exception as e:  # noqa: BLE001
        log.exception("scrape job %s failed", job_id)
        await finish("failed", f"Unexpected error: {type(e).__name__}: {str(e)[:300]}")
    finally:
        JobControl.cancelled.discard(job_id)
        await fetcher.close()


def _save_page(project_id: str, job_id: str, position: int, page: Page, doc: dict, depth: int) -> None:
    with session() as s:
        s.add(ScrapedPage(project_id=project_id, position=position, url=page.url, title=doc["title"][:1000],
                          extracted_content=doc,
                          page_metadata={"status": page.status, "rendered": page.rendered, "site_type": doc["site_type"],
                                         "depth": depth, "word_count": doc["stats"]["word_count"], "job": job_id,
                                         "summary": page_summary(doc)}))


async def discover_pages(url: str, use_sitemap: bool, limit: int) -> dict:
    """For page selection: list candidate pages from the sitemap and the page's own links."""
    fetcher = Fetcher()
    robots = Robots(fetcher)
    try:
        sitemap = await discover_sitemap_urls(fetcher, robots, url, limit) if use_sitemap else []
        page = await fetcher.fetch_static(url)
        links = [u for u in await asyncio.to_thread(page_links, page.html, page.url)
                 if same_site(u, page.url) and is_crawlable(u)][:limit]
        from_sitemap = set(sitemap)
        out = []
        for u in list(dict.fromkeys(sitemap + links))[:limit]:
            out.append({"url": u, "source": "sitemap" if u in from_sitemap else "link",
                        "allowed": await robots.allowed(u)})
        return {"start_url": page.url, "pages": out, "sitemap_found": bool(sitemap)}
    finally:
        await fetcher.close()


def preview_key(project_id: str) -> str:
    return f"{project_id}/preview.png"
