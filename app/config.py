"""All settings come from environment variables (see .env.example)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    """Minimal .env loader so the app runs without python-dotenv. Reads .env.local, then .env
    (`neon env pull` writes to .env when it exists, otherwise .env.local). Real environment
    variables always win, and .env.local wins over .env."""
    for name in (".env.local", ".env"):
        _load_env_file(BASE_DIR / name)


def _load_env_file(env: Path) -> None:
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8-sig", errors="replace").splitlines():      # Notepad adds a byte-order mark
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.removeprefix("export ").split("=", 1)
        v = v.strip()
        if v[:1] in ('"', "'") and v[-1:] == v[:1]:
            v = v[1:-1]
        else:
            v = re.sub(r"\s+#.*$", "", v)          # inline comment
        os.environ.setdefault(k.strip(), v)


_load_dotenv()


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


def _list(name: str) -> list[str]:
    return [x.strip().lower() for x in os.getenv(name, "").split(",") if x.strip()]


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    return default if v is None or v.strip() == "" else v.strip().lower() in ("1", "true", "yes", "on")


# ------------------------------------------------------------------------- AI
# Models their provider has switched off, and the replacement it names. An old .env keeps working;
# the app says what it did (Settings.ai_notes).
RETIRED_MODELS = {
    # https://developers.openai.com/api/docs/deprecations (shut down 11 December 2026)
    "gpt-5": "gpt-6.2-sol", "gpt-5-2025-08-07": "gpt-6.2-sol",
    "gpt-5-mini": "gpt-6.1-terra", "gpt-5-mini-2025-08-07": "gpt-6.1-terra",
    "gpt-5-nano": "gpt-6-luna", "gpt-5-nano-2025-08-07": "gpt-6-luna",
}
_MODEL_NOTES: list[str] = []


def _model(name: str, default: str) -> str:
    v = (os.getenv(name) or "").strip()
    if v in RETIRED_MODELS:
        note = f"{name}={v}: that model was shut down by its provider, so {RETIRED_MODELS[v]} is used instead. Update {name} in your settings."
        if note not in _MODEL_NOTES:
            _MODEL_NOTES.append(note)
        return RETIRED_MODELS[v]
    return v or default


def _key(name: str) -> str | None:
    """An API key without the quotes and spaces that come along when it is pasted."""
    return (os.getenv(name) or "").strip().strip("\"'").strip() or None


KEY_SETTINGS = {"anthropic": "ANTHROPIC_API_KEY", "gemini": "GEMINI_API_KEY", "openai": "OPENAI_API_KEY"}
_COMPANIES = {"anthropic": "Anthropic (Claude)", "gemini": "Google Gemini", "openai": "OpenAI"}
_KEY_STARTS = {"sk-ant-": "anthropic", "AIza": "gemini", "sk-proj-": "openai"}


def _ai_provider() -> str:
    """AI_PROVIDER, or simply the provider whose key is there when it isn't set."""
    chosen = (os.getenv("AI_PROVIDER") or "").strip().lower()
    chosen = {"google": "gemini", "claude": "anthropic", "gpt": "openai"}.get(chosen, chosen)
    keys = {"anthropic": _key("ANTHROPIC_API_KEY"), "gemini": _key("GEMINI_API_KEY") or _key("GOOGLE_API_KEY"),
            "openai": _key("OPENAI_API_KEY")}
    if chosen in keys:
        return chosen
    return next((name for name, key in keys.items() if key), "anthropic")


# ---------------------------------------------------------------- environment
# Vercel sets VERCEL=1 in builds and functions. SERVERLESS=1 opts any other read-only,
# short-lived platform (AWS Lambda, Cloud Run jobs, ...) into the same behaviour.
ON_VERCEL = os.getenv("VERCEL") == "1"
SERVERLESS = ON_VERCEL or _bool("SERVERLESS", False)

# Where runtime files may be written. The application directory is never written to on
# serverless platforms (it is read-only there); /tmp is writable but ephemeral and
# per-instance, so it only holds scratch data and the explicit-opt-in demo database.
RUNTIME_DIR = Path(os.getenv("RUNTIME_DIR") or ("/tmp/distill" if SERVERLESS else str(BASE_DIR / "data")))


_PG_SCHEMES = ("postgres://", "postgresql://", "postgresql+psycopg://")


def normalize_database_url(url: str) -> str:
    """Hosted Postgres providers (Neon, Supabase, Vercel Marketplace, Render, ...) hand out
    postgres:// or postgresql:// URLs. SQLAlchemy needs the driver named: we ship psycopg 3.

    Also undoes the usual copy-paste damage when the value is pasted into a dashboard: the
    quotes and NAME= prefix of a .env line, the psql '...' form of the Neon console, and line
    breaks or spaces (never valid in a Postgres URL; SQLite paths keep theirs)."""
    url = url.strip()
    if url.startswith("psql "):
        url = url[len("psql "):].strip()
    m = re.match(r"[A-Za-z_][A-Za-z0-9_]*\s*=\s*(.+)$", url, re.S)   # a URL has ':' before any '='
    if m:
        url = m.group(1).strip()
    while len(url) >= 2 and url[0] == url[-1] and url[0] in "\"'":
        url = url[1:-1].strip()
    if url.lower().startswith(_PG_SCHEMES):
        url = re.sub(r"\s+", "", url)
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def database_url_problem(name: str, url: str) -> str | None:
    """Why `url` (already normalised) can't be used, or None. Never echoes the value: it
    contains the password."""
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError

    shape = "It should look like postgresql://user:password@host/dbname, on one line, without quotes."
    try:
        u = make_url(url)
    except (ArgumentError, ValueError):
        return f"{name} is not a valid connection URL. {shape}"
    if u.drivername == "sqlite":
        return None
    if u.drivername != "postgresql+psycopg":
        return f"{name} must be a PostgreSQL URL (postgresql://...), not a '{u.drivername}' URL. {shape}"
    if not u.host:
        return f"{name} has no host name. {shape}"
    return None


def _database_url() -> tuple[str, bool, str | None]:
    """(url, explicitly_configured, problem). Vercel's Postgres integrations set POSTGRES_URL
    or DATABASE_URL; DATABASE_URL wins when both exist."""
    for name in ("DATABASE_URL", "POSTGRES_URL", "POSTGRES_PRISMA_URL"):
        v = os.getenv(name, "").strip()
        if v:
            url = normalize_database_url(v)
            return url, True, database_url_problem(name, url)
    return f"sqlite:///{RUNTIME_DIR / 'app.db'}", False, None


_DB_URL, _DB_EXPLICIT, _DB_PROBLEM = _database_url()


def _direct_database_url() -> tuple[str | None, str | None]:
    """(url, problem) for the non-pooled connection string, used only for schema changes
    (CREATE TABLE ...). Neon writes it as DATABASE_URL_UNPOOLED; Vercel's Postgres integrations
    as POSTGRES_URL_NON_POOLING. DDL through a transaction-mode pooler (PgBouncer) is unreliable."""
    if not _DB_EXPLICIT:
        return None, None
    for name in ("DATABASE_URL_UNPOOLED", "POSTGRES_URL_NON_POOLING"):
        v = os.getenv(name, "").strip()
        if v:
            url = normalize_database_url(v)
            return url, database_url_problem(name, url)
    return None, None


_DIRECT_URL, _DIRECT_PROBLEM = _direct_database_url()


@dataclass
class Settings:
    # environment
    on_vercel: bool = ON_VERCEL
    serverless: bool = SERVERLESS
    runtime_dir: Path = RUNTIME_DIR

    # storage
    database_url: str = _DB_URL                       # pooled: all application traffic
    database_url_direct: str | None = _DIRECT_URL     # direct: schema creation only
    database_explicit: bool = _DB_EXPLICIT
    # unusable connection strings (reported as deployment problems instead of crashing at import)
    database_url_problems: list[str] = field(
        default_factory=lambda: [p for p in (_DB_PROBLEM, _DIRECT_PROBLEM) if p])
    # "local": files on disk under storage_dir (development, Docker with a volume)
    # "database": files stored in the database (persistent on serverless, no extra service)
    storage_backend: str = (os.getenv("STORAGE_BACKEND") or ("database" if SERVERLESS else "local")).lower()
    storage_dir: Path = Path(os.getenv("STORAGE_DIR") or str(RUNTIME_DIR / "files"))
    max_stored_file_bytes: int = _int("MAX_STORED_FILE_BYTES", 25 * 1024 * 1024)
    # Running on a serverless platform with an ephemeral SQLite file must be a deliberate choice
    allow_ephemeral_storage: bool = _bool("ALLOW_EPHEMERAL_STORAGE", False)

    # jobs: "background" runs scrapes/generations after the response (long-lived servers);
    # "inline" finishes them inside the request (serverless, where the instance may be frozen
    # as soon as a response is sent)
    job_mode: str = (os.getenv("JOB_MODE") or ("inline" if SERVERLESS else "background")).lower()
    # A crawl stops by itself after this many seconds and keeps what it has (0 = no limit). On
    # serverless that must happen before the platform kills the function and the results with it.
    job_time_limit: float = _float("JOB_TIME_LIMIT", 240 if SERVERLESS else 0)
    # a job still "running" after this long is treated as interrupted (crash, timeout, freeze)
    stale_job_minutes: float = _float("STALE_JOB_MINUTES", 6 if SERVERLESS else 30)

    # fetching
    user_agent: str = os.getenv(
        "USER_AGENT", "Mozilla/5.0 (compatible; Distill/2.0; +https://github.com/distill-scraper)"
    )
    request_timeout: float = _float("REQUEST_TIMEOUT", 20)
    max_page_bytes: int = _int("MAX_PAGE_BYTES", 8 * 1024 * 1024)
    max_redirects: int = _int("MAX_REDIRECTS", 5)
    # Chromium isn't available in Vercel functions; static fetching and the ReportLab PDF
    # renderer are used instead unless a browser is explicitly enabled
    js_rendering: bool = _bool("JS_RENDERING", not SERVERLESS)
    browser_channel: str | None = os.getenv("BROWSER_CHANNEL") or None
    take_screenshots: bool = _bool("TAKE_SCREENSHOTS", not SERVERLESS)

    # crawl limits (hard caps, regardless of what a request asks for). Serverless requests must
    # finish within the function's max duration, so the defaults are smaller there.
    max_pages_cap: int = _int("MAX_PAGES_CAP", 20 if SERVERLESS else 100)
    max_depth_cap: int = _int("MAX_DEPTH_CAP", 3 if SERVERLESS else 5)
    min_delay: float = _float("MIN_CRAWL_DELAY", 0.5)

    # SSRF: host:port pairs that may resolve to private addresses (e.g. the local demo site)
    private_host_allowlist: list[str] = field(default_factory=lambda: _list("PRIVATE_HOST_ALLOWLIST"))

    # API protection (in-memory: per process/instance)
    rate_limit_per_minute: int = _int("RATE_LIMIT_PER_MINUTE", 30)
    max_concurrent_jobs: int = _int("MAX_CONCURRENT_JOBS", 3)

    # Who sees what. APP_PASSWORD puts the whole app behind a password. Without one, a public
    # (serverless) deployment gives every browser its own private workspace, so visitors can't see
    # or delete each other's projects; a local install has a single workspace and no sign-in.
    app_password: str | None = os.getenv("APP_PASSWORD") or None
    private_workspaces: bool = _bool("PRIVATE_WORKSPACES", SERVERLESS)
    # Limits for visitors without an account, so a public demo can't fill the database or use up
    # the owner's AI credit (0 = no limit)
    visitor_retention_days: int = _int("VISITOR_RETENTION_DAYS", 30)
    visitor_max_projects: int = _int("VISITOR_MAX_PROJECTS", 300)          # all visitors together
    visitor_ai_daily_limit: int = _int("VISITOR_AI_DAILY_LIMIT", 100)      # all visitors together

    # AI
    ai_provider: str = _ai_provider()                                  # anthropic | openai | gemini
    anthropic_api_key: str | None = _key("ANTHROPIC_API_KEY")
    anthropic_model: str = _model("ANTHROPIC_MODEL", "claude-sonnet-5-6")
    anthropic_fast_model: str = _model("ANTHROPIC_FAST_MODEL", "claude-haiku-5-5")
    openai_api_key: str | None = _key("OPENAI_API_KEY")
    openai_model: str = _model("OPENAI_MODEL", "gpt-6.2-sol")
    openai_fast_model: str = _model("OPENAI_FAST_MODEL", "gpt-6.1-terra")
    openai_base_url: str = os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1"
    gemini_api_key: str | None = _key("GEMINI_API_KEY") or _key("GOOGLE_API_KEY")
    gemini_model: str = _model("GEMINI_MODEL", "gemini-3.8-flash")
    gemini_fast_model: str = _model("GEMINI_FAST_MODEL", "gemini-3.5-flash-lite")
    gemini_base_url: str = os.getenv("GEMINI_BASE_URL") or "https://generativelanguage.googleapis.com/v1beta/openai"
    ai_timeout: float = _float("AI_TIMEOUT", 120)
    # characters of page text per chunk (~4 chars per token)
    ai_chunk_chars: int = _int("AI_CHUNK_CHARS", 24000)
    ai_max_total_chars: int = _int("AI_MAX_TOTAL_CHARS", 400000)

    def ai_notes(self) -> list[str]:
        """What the owner should know about the AI settings."""
        notes = [n for n in _MODEL_NOTES if n.startswith(self.ai_provider.upper())]
        if not self.ai_configured():
            keys = self._ai_keys()
            misplaced = next(((p, self._key_owner(p)) for p in keys if self._key_owner(p) != p), None)
            if misplaced:
                where, owner = misplaced
                notes.append(f"AI is off: {KEY_SETTINGS[where]} holds a key for {_COMPANIES[owner]}. Move it to {KEY_SETTINGS[owner]}, "
                             f"set AI_PROVIDER={owner}, and restart.")
            elif keys:
                notes.append(f"AI is off: AI_PROVIDER is '{self.ai_provider}', but the key that is set is "
                             f"{' and '.join(KEY_SETTINGS[p] for p in keys)}. Set AI_PROVIDER={next(iter(keys))}, or add {KEY_SETTINGS[self.ai_provider]}.")
        return notes

    def _ai_keys(self) -> dict[str, str]:
        keys = {"anthropic": self.anthropic_api_key, "gemini": self.gemini_api_key, "openai": self.openai_api_key}
        return {p: k for p, k in keys.items() if k}

    def _key_owner(self, provider: str) -> str:
        """Whose key is really in this provider's setting, going by how it begins."""
        if provider == "openai" and "api.openai.com" not in self.openai_base_url:
            return provider                    # a compatible service may use any kind of key
        key = self._ai_keys().get(provider, "")
        return next((owner for start, owner in _KEY_STARTS.items() if key.startswith(start)), provider)

    def ai_configured(self) -> bool:
        """There is a key for the chosen provider. One that belongs to another company is never sent."""
        return self.ai_provider in self._ai_keys() and self._key_owner(self.ai_provider) == self.ai_provider

    @property
    def database_is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def database_persistent(self) -> bool:
        """False when data would silently disappear (SQLite on a serverless platform)."""
        return not (self.serverless and self.database_is_sqlite)

    def deployment_problems(self) -> list[str]:
        """Configuration errors that make the deployment unusable. Empty means ready."""
        problems = list(self.database_url_problems)
        if not self.database_persistent and not self.allow_ephemeral_storage:
            problems.append(
                "No persistent database is configured. On Vercel the filesystem is read-only and /tmp is "
                "wiped between instances, so set DATABASE_URL to a hosted PostgreSQL database (Neon, Supabase, "
                "Vercel Marketplace Postgres...). To run a throwaway demo on temporary storage instead, set "
                "ALLOW_EPHEMERAL_STORAGE=1.")
        if self.storage_backend not in ("local", "database"):
            problems.append(f"STORAGE_BACKEND must be 'local' or 'database' (got '{self.storage_backend}').")
        if self.serverless and self.storage_backend == "local" and not self.allow_ephemeral_storage:
            problems.append("STORAGE_BACKEND=local keeps generated files in /tmp, which is lost between serverless "
                            "invocations. Use STORAGE_BACKEND=database (the default on Vercel).")
        if self.job_mode not in ("inline", "background"):
            problems.append(f"JOB_MODE must be 'inline' or 'background' (got '{self.job_mode}').")
        return problems

    def deployment_warnings(self) -> list[str]:
        warnings = []
        if self.serverless and self.allow_ephemeral_storage and not self.database_persistent:
            warnings.append("Running on temporary storage (ALLOW_EPHEMERAL_STORAGE=1): projects and files can "
                            "disappear at any time.")
        if self.serverless and not self.app_password and not self.private_workspaces:
            warnings.append("Everyone with this address shares one workspace and can see and delete everything in it. "
                            "Set APP_PASSWORD, or remove PRIVATE_WORKSPACES=0.")
        if self.serverless and self.job_mode == "background":
            warnings.append("JOB_MODE=background on a serverless platform: jobs may freeze after the response.")
        return warnings


def ensure_dir(path: Path) -> Path:
    """Create a runtime directory on first use (never at import time)."""
    path.mkdir(parents=True, exist_ok=True)
    return path


settings = Settings()
