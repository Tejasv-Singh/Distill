"""Distill: FastAPI application."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import weakref
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, or_
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm.exc import StaleDataError

from . import access, generation
from .access import client_key, new_workspace, workspace
from .ai.providers import AIError, ai_status
from .config import BASE_DIR, settings
from .db import (VISITOR_PREFIX, ChatSession, GeneratedOutput, Project, ScrapedPage, ScrapingJob, User, ensure_db, session)
from .exporters.render import render_html
from .schemas import (AI_TYPES, CONVERT_FORMATS, ChatMessageIn, DiscoverRequest, GenerateRequest, LoginRequest, OutputEdit,
                      ProjectPatch, RegenerateRequest, RenderRequest, ScrapeRequest)
from .scraping.extractor import document_text
from .scraping.fetcher import FetchError
from .scraping.pipeline import (STAGE_LABEL, JobControl, _of_job, _publish, discover_pages, page_summary, published_pages,
                                run_scrape_job)
from .security import rate_limiter, safe_filename
from .storage import get_storage

log = logging.getLogger("distill")

STATIC = Path(__file__).parent / "static"
_tasks: set[asyncio.Task] = set()
_chat_tasks: dict[str, asyncio.Task] = {}
_scrape_sems: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()      # one per event loop, see generation._slot


def _get_scrape_sem() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    if loop not in _scrape_sems:
        _scrape_sems[loop] = asyncio.Semaphore(max(1, settings.max_concurrent_jobs))
    return _scrape_sems[loop]


def _task_done(t: asyncio.Task) -> None:
    _tasks.discard(t)
    if not t.cancelled() and t.exception():
        log.error("background job failed", exc_info=t.exception())


async def _dispatch(coro, chat_id: str | None = None) -> None:  # noqa: ANN001
    """Run a job. JOB_MODE=background: after the response (long-lived servers).
    JOB_MODE=inline: before the response, because a serverless instance can be frozen as soon
    as the response is sent and an orphaned task would never finish."""
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_task_done)
    if chat_id:
        _chat_tasks[chat_id] = t
        t.add_done_callback(lambda _: _chat_tasks.pop(chat_id, None))
    if settings.job_mode == "inline":
        await asyncio.wait([t])


def reap_interrupted(only_stale: bool) -> int:
    """Mark jobs that can no longer finish as failed so the UI never spins forever.
    only_stale=False (process start on a long-lived server): everything still "running" died with
    the old process. only_stale=True (serverless, any instance): only work older than
    STALE_JOB_MINUTES, because other instances may be running the rest right now."""
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=settings.stale_job_minutes)
    msg = ("Interrupted by a server restart." if not only_stale else
           "Interrupted: it ran longer than the time limit or the server stopped.")
    n = 0
    jobs: list[tuple[str, str]] = []
    with session() as s:
        q = s.query(ScrapingJob).filter(ScrapingJob.status.in_(["queued", "running"]))
        if only_stale:
            q = q.filter(ScrapingJob.started_at < cutoff)
        for j in q:
            j.status, j.stage, j.error_message, j.completed_at = "failed", "failed", msg + " Retry the scrape.", now
            jobs.append((j.project_id, j.id))
            n += 1
        # a cancelled job whose process died never got to update its project
        for p in s.query(Project).filter(Project.scraping_status.in_(["queued", "running"])):
            latest = p.jobs[0] if p.jobs else None
            if latest and latest.status not in ("queued", "running") and (p.id, latest.id) not in jobs \
                    and (not only_stale or _utc(latest.started_at) < cutoff):
                jobs.append((p.id, latest.id))
        q = s.query(GeneratedOutput).filter(GeneratedOutput.status.in_(["queued", "running"]))
        if only_stale:
            q = q.filter(GeneratedOutput.updated_at < cutoff)
        for o in q:
            o.status, o.stage, o.error_message = "failed", "Failed", msg + " Regenerate it."
            n += 1
        q = s.query(ChatSession).filter(ChatSession.status != "idle")
        if only_stale:
            q = q.filter(ChatSession.updated_at < cutoff)
        for c in q:
            c.status, c.status_detail = "idle", ""
            c.messages = list(c.messages or []) + [{"role": "assistant", "content": "", "tool_calls": [],
                                                    "error": msg + " Send your message again."}]
            n += 1
    for pid, jid in jobs:
        # an interrupted re-scrape leaves the previous version in place
        pages = _publish(pid, jid, keep_old=True)
        with session() as s:
            p = s.get(Project, pid)
            if p:
                p.scraping_status = "done" if pages else "failed"
    return n


def tidy_visitors() -> int:
    """Public deployments only: delete visitors' projects after VISITOR_RETENTION_DAYS, and the oldest
    ones beyond VISITOR_MAX_PROJECTS. The owner's workspace is never touched."""
    now = datetime.now(timezone.utc)
    with session() as s:
        mine = s.query(Project.id).join(User, Project.user_id == User.id).filter(User.email.startswith(VISITOR_PREFIX))
        old: set[str] = set()
        if settings.visitor_retention_days > 0:
            cutoff = now - timedelta(days=settings.visitor_retention_days)
            old |= {pid for pid, in mine.filter(Project.updated_at < cutoff).limit(100)}
            for c in s.query(ChatSession).join(User, ChatSession.user_id == User.id).filter(
                    User.email.startswith(VISITOR_PREFIX), ChatSession.updated_at < cutoff).limit(100):
                s.delete(c)
        if settings.visitor_max_projects > 0:
            old |= {pid for pid, in mine.order_by(Project.created_at.desc()).offset(settings.visitor_max_projects).limit(100)}
    for pid in old:
        _remove_project(pid)
    return len(old)


_last_reap = _last_tidy = float("-inf")


def _maybe_reap() -> None:
    global _last_reap, _last_tidy
    now = time.monotonic()
    try:
        if settings.serverless and now - _last_reap > 30:
            _last_reap = now
            reap_interrupted(only_stale=True)
        if access.mode() == "private" and now - _last_tidy > 3600:
            _last_tidy = now
            tidy_visitors()
    except Exception:  # noqa: BLE001  (housekeeping must never break a request)
        log.exception("housekeeping failed")


@asynccontextmanager
async def lifespan(_: FastAPI):
    problems = settings.deployment_problems()
    for p in problems:
        log.error("Deployment configuration problem: %s", p)
    for n in settings.ai_notes():
        log.warning("%s", n)
    if not problems:
        try:
            await asyncio.to_thread(ensure_db)
            await asyncio.to_thread(reap_interrupted, settings.serverless)
        except Exception:  # noqa: BLE001  (reported per request by the readiness guard)
            log.exception("Database initialisation failed")
    yield
    for t in list(_tasks):
        t.cancel()
    await asyncio.gather(*_tasks, return_exceptions=True)      # lets jobs close their browsers


app = FastAPI(title="Distill API", version="2.1.0", lifespan=lifespan,
              description="Scrape websites into a structured document, then turn it into any format.")


_OPEN_PATHS = {"/api/health", "/api/config", "/api/login", "/api/logout"}


@app.middleware("http")
async def readiness(request: Request, call_next):  # noqa: ANN001, ANN201
    """Refuse API work with a clear message when the deployment can't store data, and make
    sure the database is initialised even if the platform skipped the lifespan hook."""
    path = request.url.path
    if "\x00" in path or "%00" in str(request.url.query):
        return JSONResponse({"detail": "The address contains a character that isn't allowed."}, status_code=400)
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("sec-fetch-site") == "cross-site":
        return JSONResponse({"detail": "Requests from other websites aren't allowed."}, status_code=403)
    if path.startswith("/api/") and path not in _OPEN_PATHS:
        problems = settings.deployment_problems()
        if problems:
            return JSONResponse({"detail": " ".join(problems), "kind": "deployment"}, status_code=503)
        try:
            await asyncio.to_thread(ensure_db)
        except Exception as e:  # noqa: BLE001
            log.exception("database unavailable")
            return JSONResponse({"detail": f"The database is unavailable: {type(e).__name__}. Check DATABASE_URL.",
                                 "kind": "database"}, status_code=503)
        if request.method == "GET":
            await asyncio.to_thread(_maybe_reap)
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):  # noqa: ANN001, ANN201
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    if request.url.path.startswith("/api/"):
        # personal data: never kept by a proxy or CDN, or shown to the next visitor
        resp.headers.setdefault("Cache-Control", "private, no-store")
    else:
        # always revalidate the UI so an updated app.js / index.html is picked up immediately
        resp.headers.setdefault("Cache-Control", "no-cache")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    if not request.url.path.endswith("/preview.html"):
        resp.headers.setdefault("X-Frame-Options", "DENY")
        # FastAPI's API explorer loads its scripts from a CDN and has one inline script
        explorer = " https://cdn.jsdelivr.net 'unsafe-inline'" if request.url.path == "/docs" else ""
        resp.headers.setdefault(
            "Content-Security-Policy",
            f"default-src 'self'; script-src 'self'{explorer}; style-src 'self' 'unsafe-inline'{explorer}; "
            "img-src 'self' https: http: data:; frame-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'")
    return resp


@app.exception_handler(AIError)
async def _ai_err(_: Request, e: AIError):  # noqa: ANN202
    return JSONResponse({"detail": str(e), "kind": e.kind}, status_code=503 if e.kind == "not_configured" else 502)


@app.exception_handler(OperationalError)
async def _db_err(_: Request, e: OperationalError):  # noqa: ANN202
    log.error("database error: %s", _redact_secrets(str(e.orig or e)[:500]))
    return JSONResponse({"detail": "The database didn't respond. Try again in a moment.", "kind": "database"}, status_code=503)


@app.exception_handler(StaleDataError)
async def _gone(_: Request, __: StaleDataError):  # noqa: ANN202
    return JSONResponse({"detail": "It was deleted in the meantime."}, status_code=404)


@app.exception_handler(Exception)
async def _unexpected(_: Request, e: Exception):  # noqa: ANN202
    return JSONResponse({"detail": f"Something went wrong on the server ({type(e).__name__}). Its log has the details."},
                        status_code=500)


def rate_limit(request: Request) -> None:
    wait = rate_limiter.check(client_key(request))
    if wait is not None:
        raise HTTPException(429, f"Too many requests. Try again in {wait:.0f}s.", headers={"Retry-After": str(int(wait) + 1)})


def _require_ai(user: str) -> None:
    """AI is set up, and visitors of a public demo haven't used up today's allowance."""
    if not ai_status()["configured"]:
        raise AIError("not_configured")
    limit = settings.visitor_ai_daily_limit
    if access.mode() != "private" or limit <= 0:
        return
    since = datetime.now(timezone.utc) - timedelta(days=1)
    with session() as s:
        if not s.query(User.id).filter(User.id == user, User.email.startswith(VISITOR_PREFIX)).first():
            return
        used = s.query(func.count(GeneratedOutput.id)).join(Project).join(User, Project.user_id == User.id).filter(
            User.email.startswith(VISITOR_PREFIX), GeneratedOutput.kind.in_(["ai", "extract"]),
            GeneratedOutput.updated_at > since).scalar()
        for messages, in s.query(ChatSession.messages).join(User, ChatSession.user_id == User.id).filter(
                User.email.startswith(VISITOR_PREFIX), ChatSession.updated_at > since).limit(500):
            used += sum(m.get("role") == "user" for m in messages or [])
    if used >= limit:
        raise HTTPException(429, "This public demo has used up its AI allowance for today. Try again tomorrow, or run Distill "
                                 "yourself with your own API key. File conversions still work.")


# ----------------------------------------------------------------------- helpers
def _utc(d: datetime) -> datetime:
    return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d       # SQLite drops the time zone


def _iso(d: datetime | None) -> str | None:
    return _utc(d).isoformat() if d else None


def _job_json(j: ScrapingJob | None) -> dict | None:
    if not j:
        return None
    return {"id": j.id, "status": j.status, "stage": j.stage, "stage_label": STAGE_LABEL.get(j.stage, j.stage),
            "progress": j.progress, "detail": j.detail, "errors": j.page_errors or [],
            "error_message": j.error_message, "started_at": _iso(j.started_at), "completed_at": _iso(j.completed_at)}


def _output_json(o: GeneratedOutput, content: bool = False) -> dict:
    d = {"id": o.id, "project_id": o.project_id, "kind": o.kind, "format": o.format,
         "file_format": generation.file_format(o), "title": o.title, "status": o.status, "stage": o.stage,
         "warnings": o.warnings or [], "error_message": o.error_message, "configuration": o.configuration,
         "editable": o.kind != "extract" and generation.file_format(o) in generation.DOC_FORMATS,
         "has_file": bool(o.file_path) and o.status == "done",
         "created_at": _iso(o.created_at), "updated_at": _iso(o.updated_at)}
    if content:
        d["content"] = o.generated_content
    return d


def _summary(pg: ScrapedPage) -> dict:
    """The page's key facts without loading its content (pages stored by earlier versions have none)."""
    return (pg.page_metadata or {}).get("summary") or page_summary(pg.extracted_content)


def _page_json(p: ScrapedPage) -> dict:
    d = _summary(p)
    return {"id": p.id, "url": p.url, "title": p.title, **d, "stats": d.get("stats") or {}, "warnings": d.get("warnings") or []}


def _project_base(p: Project, page_count: int, words: int, outputs: int, job: ScrapingJob | None) -> dict:
    return {"id": p.id, "name": p.name, "source_url": p.source_url, "status": p.scraping_status,
            "site_type": p.site_type, "page_count": page_count, "word_count": words, "output_count": outputs,
            "has_preview": bool(p.screenshot_path), "created_at": _iso(p.created_at), "updated_at": _iso(p.updated_at),
            "job": _job_json(job)}


def _project_detail(p: Project) -> dict:
    job = p.jobs[0] if p.jobs else None
    # while a job runs, show its own progress; the previous version stays available to exports
    pages = [pg for pg in p.pages if _of_job(pg, job.id)] if job and job.status == "running" else published_pages(p)
    stats = [_summary(pg).get("stats") or {} for pg in pages]
    d = _project_base(p, len(pages), sum(st.get("word_count", 0) for st in stats), len(p.outputs), job)
    d["config"] = p.config
    d["pages"] = [_page_json(pg) for pg in pages]
    d["outputs"] = [_output_json(o) for o in p.outputs]
    d["totals"] = {k: sum(st.get(k, 0) for st in stats) for k in ("word_count", "headings", "paragraphs", "tables", "images", "links")}
    return d


def _get_project(s, pid: str, user: str) -> Project:  # noqa: ANN001
    p = s.get(Project, pid)
    if not p or p.user_id != user:         # someone else's project doesn't exist, as far as they can tell
        raise HTTPException(404, "Project not found.")
    return p


def _get_output(s, oid: str, user: str) -> GeneratedOutput:  # noqa: ANN001
    o = s.get(GeneratedOutput, oid)
    if not o or o.project.user_id != user:
        raise HTTPException(404, "Output not found.")
    return o


def _get_chat(s, cid: str, user: str) -> ChatSession:  # noqa: ANN001
    c = s.get(ChatSession, cid)
    if not c or c.user_id != user:
        raise HTTPException(404, "Chat not found.")
    return c


def _remove_project(pid: str) -> None:
    with session() as s:
        p = s.get(Project, pid)
        if p:
            for j in p.jobs:
                if j.status in ("queued", "running"):
                    JobControl.cancelled.add(j.id)
            s.delete(p)
    get_storage().delete_prefix(pid)


async def _run_scrape(pid: str, jid: str, req: ScrapeRequest) -> None:
    async with _get_scrape_sem():
        await run_scrape_job(pid, jid, req)


def _new_job(s, project: Project) -> ScrapingJob:  # noqa: ANN001
    """Create the job row; the caller commits, then dispatches _run_scrape."""
    job = ScrapingJob(project_id=project.id, status="queued", stage="queued")
    s.add(job)
    project.scraping_status = "queued"
    s.flush()
    return job


# ---------------------------------------------------------------------- meta
def _deployment_info() -> dict:
    return {"platform": "vercel" if settings.on_vercel else ("serverless" if settings.serverless else "server"),
            "job_mode": settings.job_mode, "storage_backend": settings.storage_backend,
            "database": "sqlite" if settings.database_is_sqlite else "postgresql",
            "persistent": settings.database_persistent, "access": access.mode(),
            "problems": settings.deployment_problems(), "warnings": settings.deployment_warnings()}


def _redact_secrets(text: str) -> str:
    """Hide passwords in connection strings (scheme://user:PASSWORD@host) and key=value pairs."""
    text = re.sub(r"(://[^:/@\s]*:)[^@\s]*@", r"\1***@", text)
    return re.sub(r"(?i)\b(password|passwd|pwd)\s*=\s*\S+", r"\1=***", text)


@app.get("/api/health")
def health() -> JSONResponse:
    info = _deployment_info()
    db_ok, db_error = True, None
    if not info["problems"]:
        try:
            ensure_db()
            with session() as s:
                s.query(Project.id).limit(1).all()
        except Exception as e:  # noqa: BLE001
            # The public response names only the error class; the server log (private: Vercel
            # Logs, the terminal) gets the driver's message so a bad connection string is
            # diagnosable. Credentials are redacted in case the message echoes the URL.
            db_ok, db_error = False, type(e).__name__
            log.warning("health: database check failed: %s: %s", db_error,
                        _redact_secrets(str(getattr(e, "orig", None) or e).strip().splitlines()[0][:500]))
    ok = db_ok and not info["problems"]
    return JSONResponse({"ok": ok, "time": _iso(datetime.now(timezone.utc)), "database_ok": db_ok,
                         "database_error": db_error, **info}, status_code=200 if ok else 503)


@app.get("/api/config")
def config(request: Request) -> dict:
    return {"ai": {**ai_status(), "notes": settings.ai_notes() if access.signed_in(request) and access.mode() != "private" else []},
            "access": {"mode": access.mode(), "signed_in": access.signed_in(request), "retention_days": settings.visitor_retention_days},
            "convert_formats": CONVERT_FORMATS, "ai_types": AI_TYPES,
            "limits": {"max_pages": settings.max_pages_cap, "max_depth": settings.max_depth_cap,
                       "rate_limit_per_minute": settings.rate_limit_per_minute},
            "js_rendering": settings.js_rendering, "deployment": _deployment_info()}


@app.post("/api/login")
def login(body: LoginRequest, request: Request) -> JSONResponse:
    resp = JSONResponse({"ok": True})
    access.sign_in(request, resp, body.password)
    return resp


@app.post("/api/logout")
def logout() -> JSONResponse:
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(access.LOGIN_COOKIE, path="/")
    return resp


# ------------------------------------------------------------------ projects
@app.post("/api/projects", status_code=201, dependencies=[Depends(rate_limit)])
async def create_project(req: ScrapeRequest, user: str = Depends(new_workspace)) -> dict:
    name = req.name or req.urls[0].split("://", 1)[1].rstrip("/")[:120]
    if len(req.urls) > 1 and not req.name:
        name += f" +{len(req.urls) - 1}"
    with session() as s:
        p = Project(user_id=user, name=name[:200], source_url=req.urls[0],
                    config=json.loads(req.model_dump_json()), scraping_status="queued")
        s.add(p)
        s.flush()
        job = _new_job(s, p)
        pid, jid = p.id, job.id
    await _dispatch(_run_scrape(pid, jid, req))
    return {"project_id": pid, "job_id": jid}


@app.post("/api/discover", dependencies=[Depends(rate_limit)])
async def discover(req: DiscoverRequest, _: str = Depends(workspace)) -> dict:
    try:
        return await discover_pages(req.url, req.use_sitemap, req.limit)
    except FetchError as e:
        raise HTTPException(422, str(e)) from e


@app.get("/api/projects")
def list_projects(q: str | None = Query(None, max_length=200), limit: int = Query(100, ge=1, le=500),
                  user: str = Depends(workspace)) -> list[dict]:
    """History. Four queries however many projects there are; none of them reads page contents."""
    with session() as s:
        query = s.query(Project).filter(Project.user_id == user).order_by(Project.created_at.desc())
        if q:
            like = "%" + re.sub(r"([\\%_])", r"\\\1", q) + "%"        # search for the characters themselves
            query = query.filter(or_(Project.name.ilike(like, escape="\\"), Project.source_url.ilike(like, escape="\\")))
        projects = query.limit(limit).all()
        ids = [p.id for p in projects]
        latest: dict[str, ScrapingJob] = {}
        for j in s.query(ScrapingJob).filter(ScrapingJob.project_id.in_(ids)).order_by(ScrapingJob.started_at.desc()):
            latest.setdefault(j.project_id, j)
        counts: dict[str, list[int]] = {}
        for pid, meta in s.query(ScrapedPage.project_id, ScrapedPage.page_metadata).filter(ScrapedPage.project_id.in_(ids)):
            c = counts.setdefault(pid, [0, 0])
            c[0] += 1
            c[1] += (meta or {}).get("word_count") or 0
        outputs = dict(s.query(GeneratedOutput.project_id, func.count(GeneratedOutput.id)).filter(
            GeneratedOutput.project_id.in_(ids)).group_by(GeneratedOutput.project_id).all())
        return [_project_base(p, *counts.get(p.id, (0, 0)), outputs.get(p.id, 0), latest.get(p.id)) for p in projects]


@app.get("/api/projects/{pid}")
def get_project(pid: str, user: str = Depends(workspace)) -> dict:
    with session() as s:
        return _project_detail(_get_project(s, pid, user))


@app.patch("/api/projects/{pid}")
def rename_project(pid: str, body: ProjectPatch, user: str = Depends(workspace)) -> dict:
    with session() as s:
        p = _get_project(s, pid, user)
        p.name = body.name
        return {"id": p.id, "name": p.name}


@app.delete("/api/projects/{pid}", status_code=204)
def delete_project(pid: str, user: str = Depends(workspace)) -> Response:
    with session() as s:
        _get_project(s, pid, user)
    _remove_project(pid)
    return Response(status_code=204)


@app.post("/api/projects/{pid}/rescrape", dependencies=[Depends(rate_limit)])
async def rescrape(pid: str, user: str = Depends(workspace)) -> dict:
    """Scrape again with the same settings. The existing pages stay until the new ones are complete."""
    with session() as s:
        p = _get_project(s, pid, user)
        if p.scraping_status in ("queued", "running"):
            raise HTTPException(409, "A scrape is already running for this project.")
        req = ScrapeRequest(**p.config)
        jid = _new_job(s, p).id
    await _dispatch(_run_scrape(pid, jid, req))
    return {"project_id": pid, "job_id": jid}


@app.post("/api/projects/{pid}/cancel")
def cancel(pid: str, user: str = Depends(workspace)) -> dict:
    with session() as s:
        p = _get_project(s, pid, user)
        for j in p.jobs:
            if j.status == "queued":                # not started: finished on the spot
                j.status, j.stage, j.progress, j.completed_at = "cancelled", "failed", 1.0, datetime.now(timezone.utc)
                p.scraping_status = "done" if p.pages else "cancelled"
            elif j.status == "running":              # stops before its next page, on whichever instance it runs
                j.status = "cancelled"
                JobControl.cancelled.add(j.id)
    return {"ok": True}


@app.get("/api/projects/{pid}/pages/{page_id}")
def get_page(pid: str, page_id: str, user: str = Depends(workspace)) -> dict:
    with session() as s:
        _get_project(s, pid, user)
        pg = s.get(ScrapedPage, page_id)
        if not pg or pg.project_id != pid:
            raise HTTPException(404, "Page not found.")
        return {"id": pg.id, "url": pg.url, "document": pg.extracted_content}


@app.get("/api/projects/{pid}/text", response_class=PlainTextResponse)
def project_text(pid: str, user: str = Depends(workspace)) -> str:
    with session() as s:
        p = _get_project(s, pid, user)
        parts = [f"{pg.title}\n{pg.url}\n\n{document_text(pg.extracted_content)}" for pg in published_pages(p)]
    return ("\n\n" + "=" * 60 + "\n\n").join(parts)


@app.get("/api/projects/{pid}/preview.png")
def project_preview(pid: str, user: str = Depends(workspace)) -> Response:
    with session() as s:
        key = _get_project(s, pid, user).screenshot_path
    data = get_storage().get(key) if key else None
    if not data:
        raise HTTPException(404, "No preview available.")
    return Response(data, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})


# ------------------------------------------------------------------- outputs
@app.post("/api/projects/{pid}/outputs", status_code=201, dependencies=[Depends(rate_limit)])
async def create_outputs(pid: str, req: GenerateRequest, user: str = Depends(workspace)) -> list[dict]:
    with session() as s:
        if not _get_project(s, pid, user).pages:
            raise HTTPException(409, "Nothing has been scraped yet.")
    if any(it.kind == "ai" for it in req.items):
        _require_ai(user)
    with session() as s:
        if any(it.kind == "ai" and it.format == "custom" for it in req.items) and not (req.options.instructions or "").strip():
            raise HTTPException(422, "Describe what you want for the custom output.")
        created = []
        for it in req.items:
            cfg = json.loads(req.options.model_dump_json())
            if it.kind == "ai":
                cfg["download_format"] = it.download_format or "markdown"
            o = GeneratedOutput(project_id=pid, kind=it.kind, format=it.format, configuration=cfg,
                                status="queued", stage="Queued")
            s.add(o)
            s.flush()
            created.append(o)
        ids = [o.id for o in created]
    await asyncio.gather(*(_dispatch(generation.run_output(i)) for i in ids))
    with session() as s:
        return [_output_json(_get_output(s, i, user)) for i in ids]


@app.get("/api/outputs")
def list_outputs(limit: int = Query(200, ge=1, le=1000), user: str = Depends(workspace)) -> list[dict]:
    with session() as s:
        rows = s.query(GeneratedOutput, Project.name).join(Project).filter(Project.user_id == user).order_by(
            GeneratedOutput.created_at.desc()).limit(limit)
        return [{**_output_json(o), "project_name": name} for o, name in rows]


@app.get("/api/outputs/{oid}")
def get_output(oid: str, user: str = Depends(workspace)) -> dict:
    with session() as s:
        return _output_json(_get_output(s, oid, user), content=True)


@app.put("/api/outputs/{oid}")
async def edit_output(oid: str, body: OutputEdit, user: str = Depends(workspace)) -> dict:
    with session() as s:
        o = _get_output(s, oid, user)
        if o.kind == "extract" or generation.file_format(o) not in generation.DOC_FORMATS:
            raise HTTPException(400, "Data exports (CSV, XLSX, JSON, XML) can't be edited. Regenerate them with new options instead.")
        if o.status != "done":
            raise HTTPException(409, "Wait until generation finishes.")
        o.generated_content = body.content
        if body.title:
            o.title = body.title
    try:
        await generation.rerender(oid)
    except Exception as e:  # noqa: BLE001
        log.exception("rebuilding %s failed", oid)
        raise HTTPException(500, f"Your text is saved, but the file couldn't be rebuilt: {generation._friendly(e)}") from e
    with session() as s:
        return _output_json(_get_output(s, oid, user), content=True)


@app.post("/api/outputs/{oid}/render", status_code=201)
async def render_as(oid: str, body: RenderRequest, user: str = Depends(workspace)) -> dict:
    """Same content, another document format (a new output, so the original is kept)."""
    with session() as s:
        o = _get_output(s, oid, user)
        if o.kind == "extract" or generation.file_format(o) not in generation.DOC_FORMATS or o.status != "done":
            raise HTTPException(400, "Only finished document outputs can be converted to another format.")
        cfg = dict(o.configuration)
        if o.kind == "ai":
            cfg["download_format"] = body.format
            new = GeneratedOutput(project_id=o.project_id, kind="ai", format=o.format, configuration=cfg,
                                  generated_content=o.generated_content, title=o.title, warnings=o.warnings,
                                  status="running", stage="Rendering")
        else:
            new = GeneratedOutput(project_id=o.project_id, kind="convert", format=body.format, configuration=cfg,
                                  generated_content=o.generated_content, title=o.title, status="running", stage="Rendering")
        s.add(new)
        s.flush()
        nid = new.id

    async def _do() -> None:
        try:
            await generation.rerender(nid)
        except Exception as e:  # noqa: BLE001
            log.exception("rendering %s failed", nid)
            generation._set(nid, status="failed", stage="Failed", error_message=f"Rendering failed. {generation._friendly(e)}")
    await _dispatch(_do())
    with session() as s:
        return _output_json(_get_output(s, nid, user))


@app.post("/api/outputs/{oid}/regenerate", dependencies=[Depends(rate_limit)])
async def regenerate(oid: str, body: RegenerateRequest, user: str = Depends(workspace)) -> dict:
    with session() as s:
        o = _get_output(s, oid, user)
        if o.status in ("queued", "running"):
            raise HTTPException(409, "This output is still being generated.")
        if body.section and o.kind != "ai":
            raise HTTPException(400, "Section rewrites are only available for AI outputs.")
        kind = o.kind
    if kind in ("ai", "extract"):
        _require_ai(user)
    generation._set(oid, status="queued", stage="Queued")
    await _dispatch(generation.regenerate(oid, body.section, body.instructions))
    with session() as s:
        return _output_json(_get_output(s, oid, user))


@app.get("/api/outputs/{oid}/download")
def download(oid: str, format: str | None = None, user: str = Depends(workspace)) -> Response:
    with session() as s:
        o = _get_output(s, oid, user)
        if o.kind == "extract" and format and format != o.format:
            from .ai.extract import TABLE_FORMATS_EXT, table_to_file
            if format not in TABLE_FORMATS_EXT:
                raise HTTPException(400, f"Tables download as {', '.join(TABLE_FORMATS_EXT)}.")
            table = json.loads(o.generated_content or '{"columns": [], "rows": []}')
            table.setdefault("columns", [])
            name = safe_filename(o.title or "extraction") + "." + generation.EXT[format]
            return Response(table_to_file(table, format, o.title), media_type=generation.MIME[format],
                            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})
        key = o.file_path
        fmt = generation.file_format(o)
        name = safe_filename(o.title or o.format) + "." + generation.EXT[fmt]
    data = get_storage().get(key) if key else None
    if data is None:
        raise HTTPException(404, "The file isn't ready (or it is no longer stored). Regenerate it.")
    return Response(data, media_type=generation.MIME[fmt],
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


@app.get("/api/outputs/{oid}/preview.html")
def preview_html(oid: str, user: str = Depends(workspace)) -> Response:
    """Rendered preview for a sandboxed iframe; no scripts, no forms."""
    with session() as s:
        o = _get_output(s, oid, user)
        md, opts = o.generated_content or "", o.configuration or {}
        if o.kind == "extract" or generation.file_format(o) not in generation.DOC_FORMATS:
            raise HTTPException(400, "No document preview for data exports.")
    html = render_html(md, opts)
    return Response(html, media_type="text/html; charset=utf-8", headers={
        "Content-Security-Policy": "default-src 'none'; img-src https: http: data:; style-src 'unsafe-inline'; "
                                   "frame-ancestors 'self'; base-uri 'none'; form-action 'none'",
        "X-Frame-Options": "SAMEORIGIN"})


@app.delete("/api/outputs/{oid}", status_code=204)
def delete_output(oid: str, user: str = Depends(workspace)) -> Response:
    with session() as s:
        o = _get_output(s, oid, user)
        key = o.file_path
        s.delete(o)
    if key:
        get_storage().delete(key)
    return Response(status_code=204)


# ---------------------------------------------------------------------- chat
def _chat_json(c: ChatSession, full: bool = True) -> dict:
    d = {"id": c.id, "title": c.title, "status": c.status, "status_detail": c.status_detail,
         "created_at": _iso(c.created_at), "updated_at": _iso(c.updated_at)}
    if full:
        out = []
        for m in c.messages or []:
            if m["role"] == "user":
                out.append({"role": "user", "content": m["content"]})
            elif m["role"] == "assistant":
                if m.get("error"):
                    out.append({"role": "error", "content": m["error"]})
                elif m.get("content"):
                    out.append({"role": "assistant", "content": m["content"]})
                for tc in m.get("tool_calls") or []:
                    out.append({"role": "step", "tool": tc["name"], "id": tc["id"], "display": None})
            elif m["role"] == "tool":
                for item in reversed(out):
                    if item["role"] == "step" and item["id"] == m["tool_call_id"]:
                        item["display"] = m.get("display")
                        break
        d["messages"] = out
    return d


def _chat_response(cid: str, user: str) -> dict:
    with session() as s:
        return _chat_json(_get_chat(s, cid, user))


async def _run_agent(chat_id: str) -> None:
    from .ai.agent import Agent
    await Agent(chat_id).run()


@app.get("/api/chats")
def list_chats(user: str = Depends(workspace)) -> list[dict]:
    with session() as s:
        return [_chat_json(c, full=False) for c in s.query(ChatSession).filter(ChatSession.user_id == user).order_by(
            ChatSession.updated_at.desc()).limit(100)]


@app.get("/api/chats/{cid}")
def get_chat(cid: str, user: str = Depends(workspace)) -> dict:
    return _chat_response(cid, user)


@app.post("/api/chats", status_code=201, dependencies=[Depends(rate_limit)])
async def create_chat(body: ChatMessageIn, user: str = Depends(new_workspace)) -> dict:
    from .ai.agent import chat_title
    _require_ai(user)
    with session() as s:
        c = ChatSession(user_id=user, title=chat_title(body.message),
                        messages=[{"role": "user", "content": body.message}], status="running",
                        status_detail="Thinking…")
        s.add(c)
        s.flush()
        cid = c.id
    await _dispatch(_run_agent(cid), cid)
    return _chat_response(cid, user)


@app.post("/api/chats/{cid}/messages", dependencies=[Depends(rate_limit)])
async def send_message(cid: str, body: ChatMessageIn, user: str = Depends(workspace)) -> dict:
    _chat_response(cid, user)
    _require_ai(user)
    with session() as s:
        c = _get_chat(s, cid, user)
        if c.status != "idle":
            raise HTTPException(409, "The assistant is still working on your last message.")
        c.messages = list(c.messages or []) + [{"role": "user", "content": body.message}]
        c.status, c.status_detail = "running", "Thinking…"
    await _dispatch(_run_agent(cid), cid)
    return _chat_response(cid, user)


@app.post("/api/chats/{cid}/stop")
async def stop_chat(cid: str, user: str = Depends(workspace)) -> dict:
    """Stop the assistant: at once if it runs in this process, else before its next step."""
    with session() as s:
        c = _get_chat(s, cid, user)
        if c.status == "running":
            c.status, c.status_detail = "stopping", "Stopping…"
    task = _chat_tasks.get(cid)
    if task and settings.job_mode != "inline":
        task.cancel()
        await asyncio.wait([task], timeout=10)
    return _chat_response(cid, user)


@app.delete("/api/chats/{cid}", status_code=204)
async def delete_chat(cid: str, user: str = Depends(workspace)) -> Response:
    with session() as s:
        s.delete(_get_chat(s, cid, user))
    if task := _chat_tasks.get(cid):
        task.cancel()
    return Response(status_code=204)


# ------------------------------------------------------------------- frontend
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/{path:path}", include_in_schema=False)
def spa(path: str) -> FileResponse:
    if path.startswith("api/"):
        raise HTTPException(404, "Not found.")
    return FileResponse(STATIC / "index.html")


_ = BASE_DIR  # (kept for tooling that imports it from here)
