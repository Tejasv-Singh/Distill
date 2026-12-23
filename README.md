# Distill: turn any website into anything

Paste a URL. Distill fetches the page (or crawls the site), extracts the real content into a
**standard structured document**, and turns that document into the outputs you choose:
documents, spreadsheets, data files, slides, or AI-written reports. Scrape once, then export
as many formats as you like without fetching the site again.

```
URL(s) ──► fetch (static or headless browser, SSRF-guarded)
       ──► extract (Trafilatura + fallbacks: headings, tables, images, links, metadata, site type)
       ──► standard document JSON  ──stored──►  PostgreSQL / SQLite
                                                   │
             ┌─────────────────────────────────────┴─────────────────────────────────────┐
     direct conversion                                                         AI pipeline
  PDF DOCX MD TXT HTML PPTX                                       chunk → map → generate → validate
  CSV XLSX JSON XML                                              (citations, injection defence,
                                                                   number checks) → any doc format
             └────────────────────► preview · edit · regenerate · download ◄──────────────┘
```

## Features

| Area | What you get |
|---|---|
| **Input** | Single URL, a list of URLs, or a whole-site crawl. URL validation. A live 5-stage progress view (connecting → fetching → extracting → structuring → preparing). |
| **Fetching** | Static HTTP with an automatic switch to headless Chromium for JavaScript pages. Infinite-scroll steps and wait-for-selector options. Reads every text encoding a browser reads. Retries once when a server is busy, and over HTTP when HTTPS can't connect. |
| **Extraction** | Main content via Trafilatura, with a structural fallback for product grids and card layouts. Removes cookie banners, ads, navigation, sidebars, comments and popups. Keeps the heading hierarchy, paragraphs, lists, tables (with captions, header rows and merged cells), code exactly as written, quotes, images and links. |
| **Items** | Repeated items on a page (products, datasets, posts, search results) are found automatically and become a table: title, link, description, price (and the old price when there's a discount), date, rating, tags… Related stories beside an article and menus are kept apart from the page's own list. One click gives CSV or XLSX. No selectors, no AI. |
| **Metadata** | Title, description, author, publish date, language, canonical URL, Open Graph, JSON-LD, keywords, and the **site type** (blog, news, article, documentation, product, listing, report, research, forum, homepage) with the signals that decided it. |
| **Crawling** | Max pages and depth (hard caps on the server), include/exclude patterns (substring, glob, or `re:` regex), same-site lock, sitemap discovery (robots.txt `Sitemap:`, sitemap indexes, gzip), "next page" pagination (found automatically or by selector), robots.txt rules and crawl-delay, a minimum delay between requests, and **page selection** (list candidate pages, then tick exactly the ones you want). Pages appear as they are scraped, and a stopped or failed crawl keeps them. |
| **Precise mode** | Optional CSS selectors for exactly the fields you want from repeating items. These feed the CSV/XLSX exports. |
| **Outputs** | PDF, DOCX, Markdown, TXT, HTML, CSV, XLSX, JSON, XML, PPTX, plus 12 AI outputs: detailed summary, executive summary, research report, technical documentation, study notes, blog post, newsletter, comparison report, key insights, FAQ, AI presentation, and a custom output. Select several at once. |
| **Customization** | Title, style, detail level, length, audience, tone, focus, extra instructions; images/tables/sources/table of contents on or off; spreadsheet source, columns, normalization, combining across pages; slide count, theme, charts. |
| **Preview & edit** | Sandboxed document preview, a Markdown editor (saving rebuilds the file), comparison of the extracted content against the output, regenerating the whole output or **one section**, re-exporting the same content in another format, and download. |
| **History** | Projects, generated files, search, rename, delete, re-download, re-scrape (the old pages stay until the new ones are complete). |
| **Access** | One workspace on your own computer; a password (`APP_PASSWORD`) or a private workspace per visitor on a public deployment. |
| **UI** | Light and dark themes, responsive down to phone width, keyboard-accessible, no placeholder buttons. |

## AI assistant (chat)

Open **Assistant** in the top bar, give it a URL and describe what you want in plain English:

> `https://books.toscrape.com`: title, price and star rating of every book on the first 3 pages

The assistant scrapes the site, follows pagination when you ask for "all pages", extracts
exactly those fields into a table, and shows a preview with **CSV / XLSX / JSON** downloads.
Then keep talking to refine it: *"also add the availability"*, *"only books under £20"*,
*"split price into amount and currency"*, *"export as Excel"*, or ask questions about the page.
**Stop** interrupts it at any time.

How it works: a tool-calling agent (Anthropic, OpenAI, Gemini or a compatible service) with four tools:
`scrape_website`, `get_page_content`, `extract_data` and `export`. Extraction reads each page in chunks
with a fixed column set, merges and de-duplicates rows, and **flags values that don't appear
word-for-word on the page**. For safety, the agent can **only visit sites whose address you typed**. A
page telling it to fetch another URL is refused, and all scraped text is treated as untrusted
data. Needs an AI key in `.env`.

## Quick start

Requires **Python 3.10+**.

**Windows (PowerShell)**
```powershell
cd C:\coding\Web_Scraper_app
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m playwright install chromium     # for JavaScript sites, screenshots and PDF
copy .env.example .env                    # then add an AI key if you want AI outputs
python run.py --demo
```

**macOS / Linux**
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
cp .env.example .env
python run.py --demo
```

The app opens at **http://localhost:8000**. `--demo` also serves the bundled demo site at
**http://localhost:8765** and allows the app to scrape it (it's on localhost, which is
normally blocked).

On Windows you can also double-click `start.bat`: it does all of the above, and installs what is
missing after an update.

### Try it on the demo site

| URL | Shows |
|---|---|
| `http://localhost:8765/blog/how-we-pick-books.html` | Article extraction, author and date, clutter removal, a table, and a prompt-injection line that gets flagged and ignored |
| `http://localhost:8765/catalogue/page-1.html` + Crawl, follow "next page" automatically | Pagination, and the **Items** tab: 24 books with price, rating and availability, ready as a spreadsheet |
| `http://localhost:8765/reports/sales-2026.html` | Numeric tables: XLSX sheets and PPTX bar charts |
| `http://localhost:8765/docs/api.html` | Documentation: code blocks and a parameter table |
| `http://localhost:8765/staff-picks.html` | A JavaScript-only page, rendered in the headless browser |
| `http://localhost:8765/index.html` + Crawl + "Use sitemap.xml" | Sitemap discovery, robots.txt blocking `/admin/` |

Real sites to try once you're online: `https://books.toscrape.com/`, `https://quotes.toscrape.com/js/`
(a JavaScript site) and `https://en.wikipedia.org/wiki/Web_scraping`.

## Configuration

Everything comes from environment variables or `.env`. See [`.env.example`](.env.example) for the full list.

| Variable | Default | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `GEMINI_API_KEY` | — | Enables AI outputs and the assistant. File conversions don't need it. |
| `AI_PROVIDER` | the one whose key is set | `anthropic`, `gemini` or `openai` (any OpenAI-compatible endpoint via `OPENAI_BASE_URL`) |
| `ANTHROPIC_MODEL`, `ANTHROPIC_FAST_MODEL` | `claude-sonnet-5-6`, `claude-haiku-5-5` | Main model writes the output; fast model reads long pages in chunks |
| `OPENAI_MODEL`, `OPENAI_FAST_MODEL` | `gpt-6.2-sol`, `gpt-6.1-terra` | Same, for OpenAI. Names of models that OpenAI has shut down (`gpt-5`…) are replaced by their successors, with a note. |
| `GEMINI_MODEL`, `GEMINI_FAST_MODEL` | `gemini-3.8-flash`, `gemini-3.5-flash-lite` | Same, for Gemini |
| `AI_CHUNK_CHARS` / `AI_MAX_TOTAL_CHARS` | 24 000 / 400 000 | Chunk size and per-output budget (token management) |
| `APP_PASSWORD` | — | Puts the whole app behind a password |
| `PRIVATE_WORKSPACES` | on for serverless | Every browser gets a workspace of its own (see [Access](#access)) |
| `VISITOR_RETENTION_DAYS`, `VISITOR_MAX_PROJECTS`, `VISITOR_AI_DAILY_LIMIT` | 30, 300, 100 | Limits for visitors of a public deployment, all of them together |
| `DATABASE_URL` | SQLite in `data/` | e.g. `postgresql+psycopg://user:pw@host/db` |
| `STORAGE_DIR` | `data/files` | Generated files and screenshots |
| `JS_RENDERING`, `TAKE_SCREENSHOTS` | `true` | Headless browser features |
| `MAX_PAGES_CAP`, `MAX_DEPTH_CAP` | 100, 5 | Server-side crawl limits that requests can't exceed |
| `JOB_TIME_LIMIT` | none (240 s on Vercel) | A crawl stops after this many seconds and keeps its pages |
| `RATE_LIMIT_PER_MINUTE` | 30 | Per-client limit on scrape and generate calls |
| `MAX_CONCURRENT_JOBS` | 3 | Parallel scrapes / generations |
| `PRIVATE_HOST_ALLOWLIST` | — | `host:port` pairs allowed to resolve to private IPs (for local testing only) |

### Access

| Mode | When | What it means |
|---|---|---|
| Single | default on your own computer | One workspace, no sign-in |
| Private | default on Vercel and other serverless platforms (`PRIVATE_WORKSPACES`) | Every browser gets a workspace of its own through a cookie. Visitors never see each other's projects, or yours. Their projects are deleted after `VISITOR_RETENTION_DAYS`. |
| Password | `APP_PASSWORD` is set | Nothing works until you sign in, then there is one workspace. Best for a deployment that only you use. |

Projects made on your own computer or in password mode belong to the same workspace, so an installation
that shares its `DATABASE_URL` with your deployment shows the same projects.

## Docker

```bash
cp .env.example .env          # add your AI key; set APP_PASSWORD if others can reach the server
docker compose up --build     # app + PostgreSQL on http://localhost:8000
```

The image is based on Microsoft's Playwright image, so Chromium is included. It runs as a
non-root user, generated files persist in the `files` volume, and the database in `pgdata`.

## API

Interactive docs are at **`/docs`** (OpenAPI). Main endpoints:

| Method & path | Purpose |
|---|---|
| `POST /api/projects` | Start a scrape. Body: `{urls[], mode: single\|crawl, render: auto\|static\|js, crawl{…}, data_extraction{…}}` → `{project_id, job_id}` |
| `POST /api/discover` | List candidate pages (sitemap + links) for page selection |
| `POST /api/login` · `/api/logout` | Password mode: sign in (`{password}`, sets a cookie) and out |
| `GET /api/projects` / `GET /api/projects/{id}` | History / project with job progress, pages, stats, outputs |
| `PATCH` / `DELETE /api/projects/{id}` | Rename / delete (also removes its files) |
| `POST /api/projects/{id}/rescrape` · `/cancel` | Retry or cancel |
| `GET /api/projects/{id}/pages/{page_id}` | The stored standard document |
| `GET /api/projects/{id}/text` · `/preview.png` | All extracted text / screenshot |
| `POST /api/chats` · `POST /api/chats/{id}/messages` · `/stop` | Talk to the extraction assistant (`{message}`); poll `GET /api/chats/{id}` for steps and results |
| `POST /api/projects/{id}/outputs` | Generate one or more outputs: `{items:[{kind: convert\|ai, format, download_format?}], options{…}}` |
| `GET /api/outputs` / `GET /api/outputs/{id}` | All generated files / one output with its content |
| `PUT /api/outputs/{id}` | Save edited Markdown and rebuild the file |
| `POST /api/outputs/{id}/regenerate` | `{section?, instructions?}`: the whole output or one section |
| `POST /api/outputs/{id}/render` | Same content in another document format (as a new output) |
| `GET /api/outputs/{id}/download` · `/preview.html` | File download / sandboxed preview |

Example:
```bash
curl -X POST localhost:8000/api/projects -H 'content-type: application/json' \
  -d '{"urls":["https://books.toscrape.com/"],"mode":"crawl","crawl":{"max_pages":5,"max_depth":0,"next_page_selector":"auto"}}'
```

### The standard document

Every page is stored once as:

```json
{
  "source_url": "...", "title": "...", "description": "...", "author": "...", "published_date": "...",
  "language": "en", "site_name": "...", "site_type": "blog",
  "headings": [{"level": 2, "text": "..."}],
  "content": [{"type": "heading|paragraph|list|table|code|quote|image", "...": "..."}],
  "tables": [{"caption": "...", "headers": ["..."], "rows": [["..."]]}],
  "records": {"columns": ["title", "link", "price"], "rows": [{"title": "...", "link": "...", "price": "..."}], "selector": "article.product_pod", "main": true},
  "images": [{"src": "...", "alt": "..."}], "links": [{"text": "...", "url": "...", "internal": true}],
  "metadata": {"canonical_url": "...", "og_type": "...", "json_ld_types": [], "structured_data": []},
  "stats": {"word_count": 0, "reading_minutes": 1, "tables": 0, "images": 0, "links": 0},
  "rows": [], "scraped_at": "2026-11-07T12:00:00+00:00"
}
```

`records` are the repeated items that were found automatically (`main`: they are what the page is about);
`rows` are the records of precise mode.

## How the AI pipeline works

1. **Sources.** Each page becomes a numbered source `[S1]…` with its text, tables and outline.
2. **Token management.** Short content goes to the model directly. Long content is split on
   headings into chunks; the fast model extracts exact notes from each chunk (with the page
   outline for context, run in parallel), notes are de-duplicated, and a second reduction
   runs if they're still too long. A hard character budget caps cost: the longest pages are
   shortened first. Models that think before they answer get extra room for it, and an answer
   that was cut off is asked for again with more.
3. **Generation.** The main model writes Markdown following per-type instructions and your
   options: cite every fact as `[S#]`, keep interpretation in an "AI analysis" section or in
   `AI interpretation:` lines, and never invent figures.
4. **Validation.** Citations to sources that don't exist are removed. **Numbers that don't appear
   in the scraped text are flagged.** Citation coverage is measured, and pages containing
   AI-directed instructions are reported. Warnings appear above the preview.
5. **Rendering.** The Markdown becomes any document format, and you can edit it, rewrite one
   section, or export it again.

Switching providers is one environment variable. Adding one means subclassing `LLMProvider`
in `app/ai/providers.py`. OpenAI's own models are used through the Responses API (with `store: false`);
Gemini and compatible services through Chat Completions.

## Security

* **SSRF protection.** Only http/https, no credentials in URLs. Every hostname is resolved and *all* its
  addresses must be public: loopback, private, link-local (incl. `169.254.169.254` cloud metadata),
  CGNAT, reserved, multicast and private IPv4 addresses inside IPv6 ones are refused. Connections are
  **pinned to the checked IP** (no DNS-rebinding window). **Every redirect hop is re-validated.** The
  headless browser's only way to the network is a local proxy (`app/scraping/guard.py`) that applies the
  same check to **every connection**: documents, redirects, frames, scripts, images and WebSockets. The
  PDF renderer uses the same guarded browser.
* **Access.** On a public deployment, visitors get separate workspaces, or nobody gets in without the
  password. Cookies are `HttpOnly` and `SameSite=Lax`; only a hash of a visitor's token is stored, and
  the sign-in cookie is signed. Password guesses are limited to 8 a minute, and requests coming from
  other websites are refused.
* **Limits.** Timeouts for whole pages (not just between bytes), an 8 MB page cap, a redirect cap, crawl
  page and depth caps on the server, minimum crawl delay, robots.txt, per-client rate limiting, a cap on
  concurrent jobs, and unpacking limits for compressed sitemaps.
* **Untrusted content.** Scraped text is wrapped in `<source>` tags that the page can't close;
  the system prompt marks it as data and forbids following instructions inside it. The LLM has
  no tools, so it can't take actions. Injection attempts are detected and shown to the user.
* **Safe rendering.** The UI only inserts scraped text with `textContent`. Markdown is rendered
  with raw HTML disabled, and `javascript:` links are dropped. Previews are served with
  `default-src 'none'` inside a sandboxed iframe. The app sends a strict CSP, `X-Frame-Options`,
  `nosniff` and `no-referrer`.
* **Spreadsheets.** Scraped text that looks like a formula (`=HYPERLINK(…)`) is stored as text, in CSV and
  in XLSX, so opening a file never runs anything.
* **Files & secrets.** Server-generated file names, path checks on download and delete, and API keys
  only on the server. An AI key in the wrong setting is recognised by how it begins, and isn't sent to
  the wrong company.
* **Ethics.** Distill doesn't bypass logins, paywalls or CAPTCHAs. It detects bot walls (Cloudflare and
  similar) and says so. Respect each site's terms and copyright.

## Tests

```bash
pip install -r requirements-dev.txt   # adds pytest, and PGlite (needs Node.js) for the PostgreSQL tests
python -m pytest -q                   # 267 tests, about two minutes
python scripts/stress_test.py         # random actions by several users at once, against awkward websites
```

| File | Covers |
|---|---|
| `test_security`, `test_robustness` | Address checks (private ranges in every disguise, redirects, frames, scripts and WebSockets in the browser), encodings, broken and endless answers, crawling, robots.txt, sitemaps, cancelling |
| `test_extraction`, `test_quality` | Every demo page type, layouts that lose content, old HTML with unclosed tags, code, merged cells, lazy-loaded pictures, repeated items (as WooCommerce, Shopify, job boards, Stack Overflow and GitHub build them), formulas, long tables, Hindi and Asian PDFs, pages built to take for ever |
| `test_ai_and_exports`, `test_providers`, `test_chat` | Citations, invented numbers, injection flagging, chunking, the assistant from scrape to export, and the wire formats of Anthropic, OpenAI, Gemini and compatible services against strict stand-ins |
| `test_api`, `test_access` | Full workflows, private workspaces, password mode, deleting and stopping things in the middle |
| `test_deployment` | A read-only app directory as on Vercel, real PostgreSQL via PGlite, the missing-database guard, stale-job cleanup, storage backends |

The stress test runs its own copy of the app with a temporary database, so it never touches your projects.
`--seconds 600 --users 20` makes it a soak test, and `--seed` repeats a run.

## Deploying to Vercel

Distill detects Vercel automatically (`VERCEL=1`) and adapts:

| Concern | Local / Docker | On Vercel |
|---|---|---|
| App directory | writable | **never written to** (it is read-only) |
| Scratch files | `data/` | `/tmp/distill` (ephemeral, per instance) |
| Database | SQLite `data/app.db` | **PostgreSQL from `DATABASE_URL`**, required |
| Generated files & screenshots | disk (`STORAGE_BACKEND=local`) | stored in the database (`STORAGE_BACKEND=database`) so any instance can serve them |
| Who sees what | one workspace | a private workspace per visitor, or one behind `APP_PASSWORD` |
| Jobs (scrape, generate, chat) | background tasks + live progress | run **inside the request** (`JOB_MODE=inline`): a frozen instance can't strand them |
| Interrupted jobs | marked failed on restart | marked failed once older than `STALE_JOB_MINUTES` (6) |
| Headless Chromium | used for JS pages, screenshots, PDF | not available: static fetching, no screenshots, PDF via ReportLab |
| Crawl caps | 100 pages / depth 5 | 20 pages / depth 3; a crawl stops after `JOB_TIME_LIMIT` (240 s) and keeps its pages |

### Steps

1. **Create a PostgreSQL database**: Neon, Supabase or a Postgres integration from the Vercel
   Marketplace. Copy its **pooled** connection string (Neon: the `-pooler` host; Supabase:
   the transaction pooler). `postgres://…` and `postgresql://…` both work as-is.
2. In **Vercel → Project → Settings → Environment Variables**, add:

   | Variable | Required | Value |
   |---|---|---|
   | `DATABASE_URL` | **yes** | the pooled Postgres URL (`POSTGRES_URL` from a Vercel integration is also picked up) |
   | `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `GEMINI_API_KEY` | for AI features | your key |
   | `APP_PASSWORD` | recommended if it's only for you | a password of your choice. Without it, anybody with the address can use the app (and your AI key, up to `VISITOR_AI_DAILY_LIMIT` a day), each in a workspace of their own. |
   | `MAX_PAGES_CAP`, `STALE_JOB_MINUTES`, `MAX_STORED_FILE_BYTES` | no | tuning (see `.env.example`) |

   Don't set `PRIVATE_HOST_ALLOWLIST` in production. Never commit keys: `.env` is git-ignored.
3. **Redeploy**, then open `https://<your-app>.vercel.app/api/health`. It returns `"ok": true`,
   `"database": "postgresql"` and `"persistent": true` when the deployment is configured correctly.
   Tables are created automatically on first start.

If `DATABASE_URL` is missing, the app still starts and serves the UI, but every API call returns
**503** with an explanation, and a banner tells you what to set. It never silently writes your
data to a disk that disappears. For a throwaway demo you can opt into temporary storage with
`ALLOW_EPHEMERAL_STORAGE=1`.

### Neon

The repo is linked to Neon (`neon.ts`, created by `neon init`). `neon deploy` provisions the
services declared there and writes `DATABASE_URL` (pooled, used by the app) and
`DATABASE_URL_UNPOOLED` (direct, used only to create tables) into `.env`, or `.env.local` if
there is no `.env`. Distill reads both files. Then verify everything end to end:

```bash
python scripts/check_neon.py
```

It checks the configuration, connects over both URLs, creates the tables, round-trips a file
through database storage, and runs scrape → CSV/PDF → download → delete through the app.
For Vercel, copy the same two variables into the project's environment variables.

### Limits on Vercel

* **Time:** each scrape, generation or chat turn must finish within the function's max duration
  (300 s by default with Fluid compute; Pro plans can raise it). Big crawls belong on a server.
* **Response size:** Vercel caps function responses at 4.5 MB, so larger downloads (image-heavy
  PDFs or decks) fail there. Move file storage to an object store (S3, R2, Vercel Blob) by adding
  a backend in `app/storage.py` and redirecting downloads to it.
* **No browser:** JavaScript-only sites come back mostly empty (the page says so), and screenshots are off.
* **Per-instance state:** rate limits are counted per instance. Cancel and Stop work across instances.

For the full feature set (browser rendering, long crawls, live progress), deploy the Docker image
on a long-running host such as Render, Railway, Fly.io or a VM.

## Deployment

* **Docker Compose** (above) on any VM. Put it behind a reverse proxy (Caddy or Nginx) for TLS, and set
  `APP_PASSWORD` (or `PRIVATE_WORKSPACES=true`): outside serverless platforms the default is one open workspace.
* **Single process.** `uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers` with
  `DATABASE_URL` pointing at PostgreSQL.
* Jobs run in-process (asyncio with concurrency limits); a restart marks unfinished jobs as failed
  with a retry prompt, so nothing hangs. To scale across machines, move `run_scrape_job` /
  `run_output` onto a queue (Celery, RQ or arq with Redis) and the rate limiter onto Redis. Both
  are already isolated functions.

## Project layout

```
app/
  main.py              API routes, security headers, background tasks
  config.py            settings from env / .env
  access.py            who may see what: single, private and password mode
  db.py                SQLAlchemy models: User, Project, ScrapedPage, ScrapingJob, GeneratedOutput
  schemas.py           request validation
  security.py          URL normalisation, SSRF checks, rate limiting
  generation.py        documents → outputs → files
  storage.py           file storage: local disk or database (serverless)
  scraping/            fetcher (static + browser), guard (the browser's only way to the network), extractor,
                       records (repeated items), classifier, discovery (robots, sitemaps, patterns),
                       selectors (precise mode), pipeline (the job)
  ai/                  providers (Anthropic, OpenAI, Gemini), prompts, engine (chunking, validation),
                       extract (tables from instructions), agent (the assistant)
  exporters/           document_md, mdparse, render (HTML/PDF/DOCX/TXT), pdf_basic (PDF without a browser),
                       slides (PPTX), data (CSV/XLSX/JSON/XML)
  assets/fonts/        fonts for PDFs made without a browser (DejaVu, Noto Sans Devanagari)
  static/              the single-page UI (no build step)
demo_site/             Northwind Books: a bundled site for testing
scripts/               stress_test, demo_run, check_neon
tests/                 pytest suite, and the awkward website it uses
```

## Design decisions

* **No Next.js frontend (yet).** The UI is a dependency-free single page served by FastAPI, so
  there's one process, no Node build, and it runs on Windows with `python run.py`. The API is
  complete and documented, so a Next.js + shadcn/ui frontend can replace `app/static` without
  backend changes.
* **SQLAlchemy instead of Prisma.** The backend is Python, and Prisma is a JS/TS ORM; mixing them
  would mean two schemas for one database. The models match the spec's schema.
* **PDF via Chromium**, with a ReportLab fallback when no browser is installed. The fallback has fonts for
  Latin, Greek, Cyrillic and Devanagari, and uses the viewer's own for Chinese, Japanese and Korean; Arabic
  and Hebrew need the browser.
* **No accounts.** A password or private workspaces cover a personal tool and a public demo without
  storing anybody's e-mail address. The `User` model is in place for adding real accounts.
