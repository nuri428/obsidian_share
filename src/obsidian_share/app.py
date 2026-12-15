"""Application factory."""

from __future__ import annotations

import math
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from obsidian_share.admin.state import AdminState
from obsidian_share.core.ratelimit import RateLimits
from obsidian_share.web.admin import build_admin_router
from obsidian_share.web.admin.clientip import client_ip
from obsidian_share.web.admin.deps import LoginRequired, PasswordChangeRequired
from obsidian_share.web.public import create_public_router
from obsidian_share.web.site import SiteProvider

PACKAGE_DIR = Path(__file__).parent
CSP = (
    "default-src 'self'; img-src 'self' https: data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)
_VAULT_PREFIX = re.compile(r"^/(v/[^/]+)(?:/|$)")
_API_PATH = re.compile(r"^(?:/v/[^/]+)?/api/")
MAX_ADMIN_BODY = 256 * 1024
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": CSP,
}


def _bucket_for(path: str) -> str | None:
    """Which budget a public request draws on. Static files, the health check, the console (its own
    login throttle) and MCP (its own gate) are not counted here."""
    if path == "/healthz" or path.startswith(("/static/", "/admin", "/mcp")):
        return None
    return "search" if path.endswith("/api/search") else "public"


def _too_many(path: str, wait: float) -> Response:
    retry = str(max(1, math.ceil(wait)))
    if "/api/" in path:
        return JSONResponse({"detail": "Too Many Requests"}, status_code=429, headers={"Retry-After": retry})
    return PlainTextResponse(
        f"요청이 너무 많습니다. {retry}초 후에 다시 시도하세요.\nToo many requests; retry in {retry} s.",
        status_code=429, headers={"Retry-After": retry},
    )


class LifespanHooks(Protocol):
    """Anything with async start/stop, e.g. a VaultRegistry (starts/stops the sync loops)."""

    async def start(self) -> None: ...

    async def stop(self) -> None: ...


def create_app(
    provider: SiteProvider,
    *,
    lifespan_hooks: LifespanHooks | None = None,
    admin: AdminState | None = None,
    limits: RateLimits | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if lifespan_hooks is not None:
            await lifespan_hooks.start()
        try:
            yield
        finally:
            if lifespan_hooks is not None:
                await lifespan_hooks.stop()

    app = FastAPI(
        title="obsidian-share", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
    templates.env.filters["urlencode_path"] = lambda value: quote(str(value), safe="/")
    templates.env.filters["epoch_utc"] = lambda value: datetime.fromtimestamp(float(value), UTC).strftime("%Y-%m-%d %H:%M:%S UTC")

    if limits is not None:

        @app.middleware("http")
        async def rate_limit(request: Request, call_next) -> Response:
            bucket = _bucket_for(request.url.path)
            if bucket is not None:
                limiter = limits.search if bucket == "search" else limits.public
                peer = request.client.host if request.client else None
                address = client_ip(peer, request.headers.get("x-forwarded-for"), trusted=limits.trusted_proxies)
                wait = limiter.acquire(address)
                if wait > 0:
                    return _too_many(request.url.path, wait)
            return await call_next(request)

    @app.middleware("http")
    async def security_headers(request: Request, call_next) -> Response:
        console = request.url.path == "/admin" or request.url.path.startswith("/admin/") or request.url.path == "/oauth/consent"
        if console and request.method not in {"GET", "HEAD", "OPTIONS"}:
            length = request.headers.get("content-length", "")
            if not length.isdigit():
                return JSONResponse({"detail": "Content-Length가 필요합니다"}, status_code=411)
            if int(length) > MAX_ADMIN_BODY:  # refused before any form parsing buffers it
                return JSONResponse({"detail": "요청이 너무 큽니다"}, status_code=413)
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if console:
            # the console shows tokens and settings (and the OAuth consent page is part of it): never cache it, never index it
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    @app.exception_handler(LoginRequired)
    async def login_required(_request: Request, _exc: LoginRequired) -> Response:
        return RedirectResponse("/admin/login", status_code=303)

    @app.exception_handler(PasswordChangeRequired)
    async def password_change_required(_request: Request, _exc: PasswordChangeRequired) -> Response:
        return RedirectResponse("/admin/account?must=1", status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        path = request.url.path
        if path.startswith("/admin") and "text/html" in request.headers.get("accept", ""):
            # a browser that submitted a console form gets a page, not a bare JSON object
            message = exc.detail if isinstance(exc.detail, str) else "요청을 처리할 수 없습니다"
            return templates.TemplateResponse(
                request, "admin/error.html", {"site": provider.site(), "status": exc.status_code, "message": message},
                status_code=exc.status_code, headers=exc.headers,
            )
        if exc.status_code == 404 and not _API_PATH.match(path):
            scoped = _VAULT_PREFIX.match(path)
            context = {
                "site": provider.site(),
                "prefix": f"/{scoped.group(1)}" if scoped else "",
                "vault": None,
                "vaults": [],
                "multi_vault": False,
                "tree": None,
            }
            return templates.TemplateResponse(request, "404.html", context, status_code=404)
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)

    @app.api_route("/healthz", methods=["GET", "HEAD"], include_in_schema=False)  # monitors and proxies probe with HEAD
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.mount("/static", StaticFiles(directory=str(PACKAGE_DIR / "static")), name="static")
    if admin is not None:
        app.state.admin = admin
        app.include_router(build_admin_router(admin, templates))
    app.include_router(create_public_router(provider, templates))
    return app
