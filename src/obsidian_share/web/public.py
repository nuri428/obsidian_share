"""Anonymous, read-only public site: pages, graph/search APIs and attachments.

Every handler filters through ``public_only=True``; a private note and a missing note
must be indistinguishable (same 404) so existence never leaks.
"""

from __future__ import annotations

import hashlib
import mimetypes
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from fastapi.templating import Jinja2Templates

from obsidian_share.core.version import PRODUCT_VERSION, render_fingerprint
from obsidian_share.render.context import context_for
from obsidian_share.render.markdown import IMAGE_EXTENSIONS, RenderResult, render_markdown
from obsidian_share.vault.index import IndexSnapshot, NoteRecord
from obsidian_share.vault.paths import PathError, normalize_rel
from obsidian_share.vault.walk import read_regular_file
from obsidian_share.web.site import SiteProvider, SiteSettings, VaultView
from obsidian_share.web.viewmodels import TreeNode, display_tags, note_meta, public_tree

APP_VERSION = f"{PRODUCT_VERSION}-{render_fingerprint()}"  # a deploy that changes the markup changes every ETag
SVG_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
RENDER_CACHE_SIZE = 256
RENDER_CACHE_BYTES = 32 * 1024 * 1024
TREE_CACHE_SIZE = 16
ASSET_MAX_BYTES = 25 * 1024 * 1024



class _Flight:
    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.users = 0


class _LruCache[T]:
    """Thread-safe LRU bounded by entry count AND total weight, with single flight: concurrent misses
    for one key wait for the first computation instead of each burning CPU on the same render."""

    def __init__(
        self, size: int, *, max_weight: int | None = None, weigher: Callable[[T], int] = lambda _v: 1
    ) -> None:
        self._size = size
        self._max_weight = max_weight
        self._weigher = weigher
        self._lock = threading.Lock()
        self._items: OrderedDict[tuple[Any, ...], tuple[T, int]] = OrderedDict()
        self._weight = 0
        self._flights: dict[tuple[Any, ...], _Flight] = {}

    @property
    def weight(self) -> int:
        with self._lock:
            return self._weight

    def peek(self, key: tuple[Any, ...]) -> T | None:
        with self._lock:
            hit = self._items.get(key)
            return hit[0] if hit else None

    def _lookup(self, key: tuple[Any, ...]) -> tuple[T] | None:
        if key in self._items:
            self._items.move_to_end(key)
            return (self._items[key][0],)
        return None

    def _store(self, key: tuple[Any, ...], value: T, weight: int) -> None:
        if (previous := self._items.pop(key, None)) is not None:
            self._weight -= previous[1]  # an overwritten entry no longer counts
        self._items[key] = (value, weight)
        self._weight += weight
        while len(self._items) > 1 and (
            len(self._items) > self._size
            or (self._max_weight is not None and self._weight > self._max_weight)
        ):
            _, (_old, old_weight) = self._items.popitem(last=False)
            self._weight -= old_weight

    def get_or_create(self, key: tuple[Any, ...], factory: Callable[[], T]) -> T:
        with self._lock:
            if (hit := self._lookup(key)) is not None:
                return hit[0]
            flight = self._flights.setdefault(key, _Flight())
            flight.users += 1
        try:
            with flight.lock:
                with self._lock:
                    if (hit := self._lookup(key)) is not None:
                        return hit[0]
                value = factory()
                weight = self._weigher(value)
                with self._lock:
                    self._store(key, value, weight)
                return value
        finally:
            # the flight lives while ANY caller still waits on it, so a failure never lets a newcomer
            # start a second concurrent computation next to the waiters
            with self._lock:
                flight.users -= 1
                if flight.users == 0 and self._flights.get(key) is flight:
                    del self._flights[key]


RECENT_LIMIT = 10  # entries in the 'recent updates' list of a wiki home page

@dataclass(frozen=True)
class _Scope:
    """Everything one request needs, with ONE immutable snapshot of the index."""

    vault: VaultView
    snap: IndexSnapshot
    prefix: str


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="Not Found")


def _slug(request: Request) -> str | None:
    return request.path_params.get("slug")


def _prefix(request: Request) -> str:
    slug = _slug(request)
    return f"/v/{slug}" if slug else ""


def _public_record(snap: IndexSnapshot, raw: str) -> NoteRecord:
    try:
        rel = normalize_rel(raw)
    except PathError:
        raise _not_found() from None
    candidate = rel if rel.lower().endswith(".md") else f"{rel}.md"
    record = snap.get(candidate)
    if record is None or not record.visibility.public:
        raise _not_found()
    return record


def make_etag(*parts: str) -> str:
    """Opaque, header-safe (ASCII) validator. User input only ever enters through the hash."""
    digest = hashlib.sha1("\x1f".join(parts).encode("utf-8"), usedforsecurity=False)
    return f'"{digest.hexdigest()[:20]}"'


def _etag_matches(request: Request, etag: str) -> bool:
    """Weak-aware If-None-Match comparison (proxies/CDNs rewrite ETags to W/"...")."""
    sent = request.headers.get("if-none-match", "").strip()
    if sent == "*":
        return True
    return etag in {part.strip().removeprefix("W/") for part in sent.split(",")}


def create_public_router(provider: SiteProvider, templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()
    renders: _LruCache[RenderResult] = _LruCache(RENDER_CACHE_SIZE, max_weight=RENDER_CACHE_BYTES, weigher=lambda r: len(r.html))
    trees: _LruCache[TreeNode] = _LruCache(TREE_CACHE_SIZE)

    def scope_of(request: Request) -> _Scope:
        slug = _slug(request)
        if slug is not None and not provider.multi_vault:
            raise _not_found()  # /v/{slug} exists only while multi-vault is switched on
        vault = provider.vault(slug)
        if vault is None:
            raise _not_found()
        snap = vault.index.snapshot()
        # A vault addressed by slug with nothing public looks exactly like an unknown vault.
        if slug is not None and not snap.records(public_only=True):
            raise _not_found()
        return _Scope(vault=vault, snap=snap, prefix=_prefix(request))

    def listed_vaults() -> list[VaultView]:
        return [v for v in provider.vaults() if v.index.snapshot().records(public_only=True)]

    def page(
        request: Request, name: str, scope: _Scope | None, site: SiteSettings, **extra: Any
    ) -> Response:
        tree = None
        if scope is not None:
            tree = trees.get_or_create(
                (scope.vault.slug, scope.snap.public_fingerprint()),
                lambda: public_tree(scope.snap),
            )
        base = {
            "site": site,
            "prefix": _prefix(request),
            "vault": scope.vault if scope else None,
            "vaults": listed_vaults(),
            "multi_vault": provider.multi_vault,
            "tree": tree,
        }
        return templates.TemplateResponse(request, name, {**base, **extra})

    def home(request: Request) -> Response:
        if provider.multi_vault and _slug(request) is None:
            return page(request, "vaults.html", None, provider.site())
        scope = scope_of(request)
        public = scope.snap.records(public_only=True)
        extra: dict[str, Any] = {}
        landing_path = scope.vault.landing_path
        landing = scope.snap.get(landing_path) if landing_path else None
        # a wiki home page: its index page plus what changed lately. Only PUBLIC pages, so a page the
        # private tags hide is neither shown as the introduction nor listed (not even by title).
        if landing is not None and landing.visibility.public:
            ctx = context_for(scope.snap, public_only=True, url_prefix=scope.prefix)
            fingerprint = scope.snap.public_fingerprint()
            extra["landing_html"] = renders.get_or_create(
                (scope.vault.slug, scope.prefix, landing.path, fingerprint),
                lambda: render_markdown(landing.parsed.body, ctx, current_path=landing.path),
            ).html
        if landing_path:
            ctx = context_for(scope.snap, public_only=True, url_prefix=scope.prefix)
            newest = sorted((r for r in public if r.path != landing_path), key=lambda r: (-r.mtime, r.path))[:RECENT_LIMIT]
            extra["recent"] = [
                {"title": r.title, "url": ctx.note_url(r.path), "date": datetime.fromtimestamp(r.mtime, tz=UTC).strftime("%Y-%m-%d")}
                for r in newest
            ]
        return page(request, "index.html", scope, provider.site(), note_count=len(public), **extra)

    def note(request: Request, path: str) -> Response:
        scope = scope_of(request)
        snap, prefix = scope.snap, scope.prefix
        record = _public_record(snap, path)
        fingerprint = snap.public_fingerprint()
        site = provider.site()  # read once: the ETag and the page must describe the same settings
        etag = make_etag(fingerprint, record.path, prefix, repr(site), APP_VERSION)
        if _etag_matches(request, etag):
            return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})

        ctx = context_for(snap, public_only=True, url_prefix=prefix)
        result = renders.get_or_create(
            (scope.vault.slug, prefix, record.path, fingerprint),
            lambda: render_markdown(record.parsed.body, ctx, current_path=record.path),
        )
        backlinks = [
            {"title": linked.title, "url": ctx.note_url(linked.path)}
            for name in snap.backlinks(record.path, public_only=True)
            if (linked := snap.get(name)) is not None
        ]
        marker_tags = snap.rules.public_tags + snap.rules.private_tags
        response = page(
            request,
            "note.html",
            scope,
            site,
            record=record,
            html=result.html,
            toc=result.toc,
            meta=note_meta(record),
            tags=display_tags(record, marker_tags),
            backlinks=backlinks,
        )
        response.headers["ETag"] = etag
        response.headers["Cache-Control"] = "no-cache"
        return response

    def graph(
        request: Request,
        center: str | None = Query(None, max_length=500),
        depth: int = Query(1, ge=0, le=3),
    ) -> Response:
        scope = scope_of(request)
        snap = scope.snap
        etag = make_etag(snap.public_fingerprint(), "graph", center or "", str(depth), scope.prefix, APP_VERSION)
        if _etag_matches(request, etag):
            return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
        data = (
            snap.local_graph(center, depth=depth, public_only=True)
            if center
            else snap.graph(public_only=True)
        )
        ctx = context_for(snap, public_only=True, url_prefix=scope.prefix)
        nodes = [{**n, "url": ctx.note_url(n["id"])} for n in data["nodes"]]
        return JSONResponse(
            {"nodes": nodes, "edges": data["edges"]},
            headers={"ETag": etag, "Cache-Control": "no-cache"},
        )

    def search(
        request: Request,
        q: str = Query("", max_length=200),
        limit: int = Query(20, ge=1, le=50),
    ) -> Response:
        scope = scope_of(request)
        ctx = context_for(scope.snap, public_only=True, url_prefix=scope.prefix)
        hits = scope.snap.search(q, public_only=True, limit=limit)
        results = [
            {"title": h["title"], "path": h["path"], "snippet": h["snippet"], "url": ctx.note_url(h["path"])}
            for h in hits
        ]
        return JSONResponse({"results": results})

    def asset(request: Request, path: str) -> Response:
        scope = scope_of(request)
        try:
            rel = normalize_rel(path)
        except PathError:
            raise _not_found() from None
        if not rel.lower().endswith(IMAGE_EXTENSIONS) or rel not in scope.snap.public_assets():
            raise _not_found()
        root = scope.vault.index.root
        # Read through dir-relative O_NOFOLLOW fds: no symlink swap can redirect this read.
        # Conditional requests only need size + mtime, so the body is read only on a miss.
        meta = read_regular_file(root, rel, max_bytes=ASSET_MAX_BYTES, read_data=False)
        if meta is None or meta.oversize:
            raise _not_found()
        etag = make_etag("asset", rel, str(meta.size), str(int(meta.mtime * 1_000_000)))
        headers = {"ETag": etag, "Cache-Control": "no-cache", "Content-Disposition": "inline"}
        if _etag_matches(request, etag):
            return Response(status_code=304, headers=headers)
        read = read_regular_file(root, rel, max_bytes=ASSET_MAX_BYTES)
        if read is None or read.oversize:
            raise _not_found()
        media_type = mimetypes.guess_type(rel)[0] or "application/octet-stream"
        if media_type == "image/svg+xml":
            headers["Content-Security-Policy"] = SVG_CSP
        return Response(content=read.data, media_type=media_type, headers=headers)

    for prefix in ("", "/v/{slug}"):
        router.add_api_route(f"{prefix}/", home, methods=["GET", "HEAD"], include_in_schema=False)
        router.add_api_route(f"{prefix}/n/{{path:path}}", note, methods=["GET", "HEAD"], include_in_schema=False)
        router.add_api_route(f"{prefix}/api/graph", graph, methods=["GET", "HEAD"], include_in_schema=False)
        router.add_api_route(f"{prefix}/api/search", search, methods=["GET", "HEAD"], include_in_schema=False)
        router.add_api_route(f"{prefix}/assets/{{path:path}}", asset, methods=["GET", "HEAD"], include_in_schema=False)
    return router
