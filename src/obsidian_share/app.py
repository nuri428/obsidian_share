"""Application factory."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Protocol
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from obsidian_share.web.public import create_public_router
from obsidian_share.web.site import SiteProvider

PACKAGE_DIR = Path(__file__).parent
CSP = (
    "default-src 'self'; img-src 'self' https: data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)
_VAULT_PREFIX = re.compile(r"^/(v/[^/]+)(?:/|$)")
_API_PATH = re.compile(r"^(?:/v/[^/]+)?/api/")
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": CSP,
}


class LifespanHooks(Protocol):
    """Anything with async start/stop, e.g. a VaultRegistry (starts/stops the sync loops)."""

    async def start(self) -> None: ...

    async def stop(self) -> None: ...


def create_app(provider: SiteProvider, *, lifespan_hooks: LifespanHooks | None = None) -> FastAPI:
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

    @app.middleware("http")
    async def security_headers(request: Request, call_next) -> Response:  # type: ignore[no-untyped-def]
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        path = request.url.path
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

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.mount("/static", StaticFiles(directory=str(PACKAGE_DIR / "static")), name="static")
    app.include_router(create_public_router(provider, templates))
    return app
