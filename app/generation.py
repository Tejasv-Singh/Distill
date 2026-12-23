"""Turn stored documents into generated outputs + files (no re-scraping needed)."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
import weakref

from .ai import engine
from .ai.prompts import TITLES
from .ai.providers import AIError
from .config import settings
from .db import GeneratedOutput, Project, session, update_row
from .exporters import data as data_x
from .exporters.document_md import docs_to_markdown, long_table_warnings
from .exporters.render import first_title, load_images, render_docx, render_html, render_pdf, render_txt
from .exporters.slides import render_pptx
from .scraping.pipeline import published_pages
from .security import clean_text
from .storage import StorageError, get_storage

log = logging.getLogger("distill")

EXT = {"pdf": "pdf", "docx": "docx", "markdown": "md", "txt": "txt", "html": "html", "csv": "csv",
       "xlsx": "xlsx", "json": "json", "xml": "xml", "pptx": "pptx"}
MIME = {"pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "markdown": "text/markdown; charset=utf-8", "txt": "text/plain; charset=utf-8",
        "html": "text/html; charset=utf-8", "csv": "text/csv; charset=utf-8",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "json": "application/json", "xml": "application/xml",
        "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation"}
DOC_FORMATS = {"pdf", "docx", "markdown", "txt", "html", "pptx"}
DATA_FORMATS = {"csv", "xlsx", "json", "xml"}

_sems: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _slot() -> asyncio.Semaphore:
    """Limits parallel generations. One semaphore per event loop: some serverless runtimes use a new
    loop for each request, and a semaphore can't be shared between loops."""
    loop = asyncio.get_running_loop()
    if loop not in _sems:
        _sems[loop] = asyncio.Semaphore(max(1, settings.max_concurrent_jobs))
    return _sems[loop]


def file_format(o: GeneratedOutput) -> str:
    if o.kind in ("convert", "extract"):
        return o.format
    return o.configuration.get("download_format") or "markdown"


def output_key(project_id: str, oid: str, fmt: str) -> str:
    return f"{project_id}/outputs/{oid}.{EXT[fmt]}"


def store_output_file(project_id: str, oid: str, fmt: str, body: bytes) -> str:
    """Write an output's file to storage and return its key. Call this *outside* any open
    database session: the database storage backend uses its own short transaction, and
    nesting it inside another open transaction would hold two connections at once."""
    return get_storage().put(output_key(project_id, oid, fmt), body, MIME[fmt].split(";")[0])


def load_docs(project_id: str, page_ids: list[str] | None = None, warnings: list[str] | None = None) -> tuple[dict, list[dict]]:
    with session() as s:
        p = s.get(Project, project_id)
        if not p:
            raise ValueError("The project was deleted.")
        pages = published_pages(p)
        chosen = [pg for pg in pages if not page_ids or pg.id in page_ids]
        if page_ids and pages and len(chosen) < len(set(page_ids)):
            # re-scraping keeps the ids of pages that still exist; these are gone from the site
            if warnings is not None:
                warnings.append("Some of the pages chosen for this output no longer exist after a re-scrape"
                                + ("; the remaining ones were used." if chosen else ", so all pages were used."))
            chosen = chosen or pages
        info = {"id": p.id, "name": p.name, "source_url": p.source_url, "site_type": p.site_type,
                "created_at": p.created_at.isoformat()}
        return info, [pg.extracted_content for pg in chosen]


def _set(oid: str, **kw) -> bool:
    """Update an output's row. False when it was deleted in the meantime."""
    return update_row(GeneratedOutput, oid, **kw)


def _friendly(e: Exception) -> str:
    if isinstance(e, (AIError, ValueError, StorageError)) and not isinstance(e, UnicodeError):
        return str(e)[:500]
    return f"{type(e).__name__}: {str(e)[:300]}"


async def render_document(md: str, fmt: str, opts: dict) -> tuple[bytes, list[str]]:
    """Markdown -> file bytes for a document format."""
    if fmt == "markdown":
        return md.encode("utf-8"), []
    if fmt == "txt":
        return render_txt(md, opts), []
    if fmt == "html":
        return render_html(md, opts).encode("utf-8"), []
    if fmt == "pdf":
        return await render_pdf(md, opts)
    imgs, missing = await load_images(md, opts)
    if fmt == "docx":
        return await asyncio.to_thread(render_docx, md, opts, imgs), missing
    if fmt == "pptx":
        clean = re.sub(r"\s?\[S\d+\]", "", md)  # citations clutter slides; sources slide remains
        body, warnings = await asyncio.to_thread(render_pptx, clean, opts, imgs)
        return body, missing + warnings
    raise ValueError(f"unsupported document format {fmt}")


def _data_preview(fmt: str, docs: list[dict], opts: dict, body: bytes) -> str:
    if fmt in ("json", "xml"):
        text = body.decode("utf-8", "replace")
        return text[:300_000] + ("\n…(truncated in preview; the download is complete)" if len(text) > 300_000 else "")
    if fmt == "csv":
        text = body.decode("utf-8-sig", "replace")
        return text if len(text) <= 300_000 else text[:text.rfind("\n", 0, 300_000) + 1]
    # xlsx: CSV-style preview of each sheet
    out = io.StringIO()
    for t in data_x.workbook_tables(docs, opts)[:8]:
        out.write(f"## {t['name']}\n")
        w = csv.writer(out)
        w.writerow(t["headers"])
        w.writerows(t["rows"][:200])
        out.write("\n")
    return out.getvalue()


def _convert(fmt: str, project: dict, docs: list[dict], opts: dict) -> tuple[bytes, str, list[str]]:
    """Data formats: (file, preview, warnings). CPU work, runs in a worker thread."""
    warnings: list[str] = []
    if fmt == "csv":
        body, warnings = data_x.to_csv(docs, opts)
    elif fmt == "xlsx":
        body = data_x.to_xlsx(docs, opts)
    elif fmt == "json":
        body = data_x.to_json(docs, project)
    else:
        body = data_x.to_xml(docs, project)
    return body, _data_preview(fmt, docs, opts, body), warnings


async def run_output(oid: str) -> None:
    async with _slot():
        with session() as s:
            o = s.get(GeneratedOutput, oid)
            if not o:                    # deleted while it waited
                return
            kind, fmt, opts, project_id = o.kind, o.format, dict(o.configuration), o.project_id
        try:
            _set(oid, status="running", stage="Loading scraped content")
            warnings: list[str] = []
            project, docs = await asyncio.to_thread(load_docs, project_id, opts.get("page_ids") or None, warnings)
            if not docs:
                raise ValueError("This project has no scraped pages yet.")
            opts["language"] = docs[0].get("language")
            if kind == "convert" and fmt in DOC_FORMATS:
                _set(oid, stage="Structuring document")
                md = await asyncio.to_thread(docs_to_markdown, docs, opts)
                if opts.get("include_tables", True):
                    warnings += long_table_warnings(docs)
                _set(oid, stage=f"Rendering {fmt.upper()}")
                body, w = await render_document(md, fmt, opts)
                content, title = md, first_title(md)
                warnings += w
            elif kind == "convert":
                _set(oid, stage=f"Building {fmt.upper()}")
                body, content, w = await asyncio.to_thread(_convert, fmt, project, docs, opts)
                warnings += w
                title = opts.get("title") or (docs[0]["title"] if len(docs) == 1 else project["name"])
            else:
                result = await engine.generate(fmt, docs, opts, progress=lambda m: _set(oid, stage=m[:80]))
                content, title = clean_text(result.markdown), first_title(result.markdown, TITLES[fmt])
                warnings += result.warnings
                dl = opts.get("download_format") or "markdown"
                _set(oid, stage=f"Rendering {dl.upper()}")
                body, w = await render_document(content, dl, opts)
                warnings += w
                opts["ai_stats"] = result.stats
            out_fmt = fmt if kind in ("convert", "extract") else (opts.get("download_format") or "markdown")
            await _finish(oid, project_id, out_fmt, body, generated_content=content, title=title[:500], warnings=warnings,
                          configuration=opts)
        except AIError as e:
            _set(oid, status="failed", stage="Failed", error_message=str(e))
        except Exception as e:  # noqa: BLE001
            log.exception("generating output %s failed", oid)
            _set(oid, status="failed", stage="Failed", error_message=f"Couldn't generate this output. {_friendly(e)}")


async def _finish(oid: str, project_id: str, fmt: str, body: bytes, **fields) -> None:
    """Store the file, then mark the output done. If it was deleted meanwhile, take the file away again."""
    key = await asyncio.to_thread(store_output_file, project_id, oid, fmt, body)
    if not _set(oid, file_path=key, status="done", stage="Done", error_message=None, **fields):
        await asyncio.to_thread(get_storage().delete, key)


async def rerender(oid: str) -> None:
    """After an edit (or a format change), rebuild the file from the stored Markdown."""
    with session() as s:
        o = s.get(GeneratedOutput, oid)
        if not o:
            raise ValueError("This output was deleted.")
        fmt, md, opts, project_id = file_format(o), o.generated_content or "", dict(o.configuration), o.project_id
        old_title, old_warnings = o.title, o.warnings or []
    if fmt not in DOC_FORMATS:
        raise ValueError("Only document outputs can be edited.")
    body, warnings = await render_document(md, fmt, opts)
    keep = [w for w in old_warnings if any(k in w for k in ("figures", "instructions", "cut short", "rows, so this document"))]
    await _finish(oid, project_id, fmt, body, title=first_title(md, old_title)[:500], warnings=keep + warnings)


async def rerun_extraction(oid: str, extra: str | None) -> None:
    from .ai.extract import extract_table, table_to_file
    with session() as s:
        o = s.get(GeneratedOutput, oid)
        cfg, project_id, table_fmt, title = dict(o.configuration), o.project_id, o.format, o.title
    instruction = cfg["instruction"] + (f"\n{extra}" if extra else "")
    try:
        _set(oid, status="running", stage="Extracting")
        warnings: list[str] = []
        _, docs = await asyncio.to_thread(load_docs, project_id, cfg.get("page_ids") or None, warnings)
        cols = [c for c in cfg.get("columns", []) if c != "source_url"] if not extra else None
        table = await extract_table(docs, instruction, cols, progress=lambda m: _set(oid, stage=m[:80]))
        body = await asyncio.to_thread(table_to_file, table, table_fmt, title)
        await _finish(oid, project_id, table_fmt, body, warnings=warnings + table["warnings"],
                      generated_content=json.dumps({"columns": table["columns"], "rows": table["rows"]}, ensure_ascii=False, default=str),
                      configuration={**cfg, "instruction": instruction, "columns": table["columns"], "stats": table["stats"]})
    except Exception as e:  # noqa: BLE001
        log.exception("re-extracting %s failed", oid)
        _set(oid, status="failed", stage="Failed", error_message=f"Extraction failed. {_friendly(e)}")


async def regenerate(oid: str, section: str | None, extra: str | None) -> None:
    with session() as s:
        o = s.get(GeneratedOutput, oid)
        if not o:
            return
        kind, project_id, opts, md = o.kind, o.project_id, dict(o.configuration), o.generated_content or ""
    if kind == "extract":
        await rerun_extraction(oid, extra)
        return
    if section and kind == "ai":
        _set(oid, status="running", stage=f"Rewriting “{section}”")
        try:
            _, docs = await asyncio.to_thread(load_docs, project_id, opts.get("page_ids") or None)
            new_md, warnings = await engine.regenerate_section(md, section, docs, opts, extra)
            _set(oid, generated_content=clean_text(new_md), warnings=warnings)
            await rerender(oid)
        except Exception as e:  # noqa: BLE001
            log.exception("rewriting a section of %s failed", oid)
            _set(oid, status="done", stage="Done", error_message=f"Section rewrite failed. {_friendly(e)}")
        return
    if extra:
        opts["instructions"] = ((opts.get("instructions") or "") + "\n" + extra).strip()
        _set(oid, configuration=opts)
    _set(oid, status="queued", stage="Queued", error_message=None)
    await run_output(oid)
