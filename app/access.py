"""Who is asking, and which workspace they may see.

Three modes, chosen by the settings:

* single    One workspace, no sign-in. The default for a local install.
* private   Every browser gets its own workspace: a random token in a cookie. The default on
            serverless deployments, whose address is public.
* password  APP_PASSWORD is set: nothing works until you sign in, then there is one workspace.

The visitor token is the credential, so only its hash is stored. The sign-in cookie is signed with a
key made from the password: changing the password signs everybody out."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time

from fastapi import HTTPException, Request, Response

from .config import settings
from .db import LOCAL_USER_EMAIL, VISITOR_PREFIX, user_id_for
from .security import RateLimiter

VISITOR_COOKIE = "distill_workspace"
LOGIN_COOKIE = "distill_login"
LOGIN_DAYS = 30
_TOKEN = re.compile(r"[A-Za-z0-9_-]{40,60}")
login_limiter = RateLimiter(8)


def mode() -> str:
    return "password" if settings.app_password else "private" if settings.private_workspaces else "single"


def client_key(request: Request) -> str:
    """The caller's address. Behind Vercel's proxy it is in a header that Vercel itself sets."""
    if settings.on_vercel:
        forwarded = request.headers.get("x-real-ip") or request.headers.get("x-forwarded-for", "").split(",")[0]
        if forwarded.strip():
            return forwarded.strip()
    return request.client.host if request.client else "local"


# ------------------------------------------------------------------- sign-in
def _login_signature(expires: int) -> str:
    key = hashlib.sha256(f"distill-login|{settings.app_password}|{settings.database_url}".encode()).digest()
    return hmac.new(key, str(expires).encode(), hashlib.sha256).hexdigest()


def signed_in(request: Request) -> bool:
    if mode() != "password":
        return True
    expires, _, signature = request.cookies.get(LOGIN_COOKIE, "").partition(".")
    return expires.isascii() and expires.isdigit() and len(expires) < 12 and int(expires) > time.time() \
        and hmac.compare_digest(signature.encode(), _login_signature(int(expires)).encode())


def sign_in(request: Request, response: Response, password: str) -> None:
    wait = login_limiter.check(client_key(request))
    if wait is not None:
        raise HTTPException(429, f"Too many attempts. Try again in {wait:.0f}s.")
    if not settings.app_password or not hmac.compare_digest(password.encode(), settings.app_password.encode()):
        raise HTTPException(401, "That password isn't right.")
    expires = int(time.time()) + LOGIN_DAYS * 86400
    _set_cookie(request, response, LOGIN_COOKIE, f"{expires}.{_login_signature(expires)}", LOGIN_DAYS * 86400)


def _set_cookie(request: Request, response: Response, name: str, value: str, max_age: int) -> None:
    https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").startswith("https")
    # Lax: other websites can't use the cookie to change anything here
    response.set_cookie(name, value, max_age=max_age, httponly=True, samesite="lax", secure=https, path="/")


# ----------------------------------------------------------------- workspaces
def _account(request: Request) -> str | None:
    """users.email of the caller's workspace, or None for a browser without one yet."""
    if mode() == "password" and not signed_in(request):
        raise HTTPException(401, "Sign in to use this Distill.")
    if mode() != "private":
        return LOCAL_USER_EMAIL
    token = request.cookies.get(VISITOR_COOKIE, "")
    return VISITOR_PREFIX + hashlib.sha256(token.encode()).hexdigest()[:40] if _TOKEN.fullmatch(token) else None


def workspace(request: Request) -> str:
    """Dependency: the caller's workspace id for reading. "" (which owns nothing) if there is none."""
    account = _account(request)
    return (user_id_for(account, create=account == LOCAL_USER_EMAIL) if account else None) or ""


def new_workspace(request: Request, response: Response) -> str:
    """Dependency for requests that create something: makes the workspace if needed."""
    account = _account(request)
    if account is None:
        token = secrets.token_urlsafe(32)
        account = VISITOR_PREFIX + hashlib.sha256(token.encode()).hexdigest()[:40]
        _set_cookie(request, response, VISITOR_COOKIE, token, 365 * 86400)
    return user_id_for(account, create=True)
