"""Anonymous, read-only public site: pages, graph/search APIs and attachments.

Every handler filters through ``public_only=True``; a private note and a missing note
must be indistinguishable (same 404) so existence never leaks.
"""

from __future__ import annotations

import hashlib
import mimetypes
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates

from obsidian_share.render.context import context_for
from obsidian_share.render.markdown import IMAGE_EXTENSIONS, RenderResult, render_markdown
from obsidian_share.vault.index import NoteRecord, VaultIndex
from obsidian_share.vault.paths import PathError, normalize_rel, resolve_in_vault
from obsidian_share.web.site import SiteProvider, VaultView
from obsidian_share.web.viewmodels import TreeNode, display_tags, note_meta, public_tree

APP_VERSION = "1"
SVG_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
RENDER_CACHE_SIZE = 256


class _RenderCache:
    """Tiny LRU keyed by (vault, prefix, path, index version)."""

    def __init__(self, size: int) -> None:
        self._size = size
        self._items: OrderedDict[tuple[Any, ...], RenderResult] = OrderedDict()

    def get_or_render(
        self, key: tuple[Any, ...], render: Callable[[], RenderResult]
    ) -> RenderResult:
        if key in self._items:
            self._items.move_to_end(key)
            return self._items[key]
        value = render()
        self._items[key] = value
        if len(self._items) > self._size:
            self._items.popitem(last=False)
        return value


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="Not Found")


def _slug(request: Request) -> str | None:
    return request.path_params.get("slug")


def _prefix(request: Request) -> str:
    slug = _slug(request)
    return f"/v/{slug}" if slug else ""


def _public_record(index: VaultIndex, raw: str) -> NoteRecord:
    try:
        rel = normalize_rel(raw)
    except PathError:
        raise _not_found() from None
    candidate = rel if rel.lower().endswith(".md") else f"{rel}.md"
    record = index.get(candidate)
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
    cache = _RenderCache(RENDER_CACHE_SIZE)
    trees: dict[tuple[str, int], TreeNode] = {}

    def tree_of(vault: VaultView) -> TreeNode:
        key = (vault.slug, vault.index.version)
        if key not in trees:
            if len(trees) >= 16:
                trees.clear()
            trees[key] = public_tree(vault.index)
        return trees[key]

    def vault_of(request: Request) -> VaultView:
        vault = provider.vault(_slug(request))
        if vault is None:
            raise _not_found()
        return vault

    def page(request: Request, name: str, vault: VaultView | None, **extra: Any) -> Response:
        base = {
            "site": provider.site(),
            "prefix": _prefix(request),
            "vault": vault,
            "vaults": provider.vaults(),
            "multi_vault": provider.multi_vault,
            "tree": tree_of(vault) if vault else None,
        }
        return templates.TemplateResponse(request, name, {**base, **extra})

    def home(request: Request) -> Response:
        if provider.multi_vault and _slug(request) is None:
            return page(request, "vaults.html", None)
        vault = vault_of(request)
        count = len(vault.index.records(public_only=True))
        return page(request, "index.html", vault, note_count=count)

    def note(request: Request, path: str) -> Response:
        vault = vault_of(request)
        index, prefix = vault.index, _prefix(request)
        record = _public_record(index, path)
        etag = make_etag(
            index.public_fingerprint(), record.path, prefix, repr(provider.site()), APP_VERSION
        )
        if _etag_matches(request, etag):
            return Response(status_code=304, headers={"ETag": etag})

        result = cache.get_or_render(
            (vault.slug, prefix, record.path, index.version),
            lambda: render_markdown(
                record.parsed.body,
                context_for(index, public_only=True, url_prefix=prefix),
                current_path=record.path,
            ),
        )
        ctx = context_for(index, public_only=True, url_prefix=prefix)
        backlinks = [
            {"title": linked.title, "url": ctx.note_url(linked.path)}
            for name in index.backlinks(record.path, public_only=True)
            if (linked := index.get(name)) is not None
        ]
        marker_tags = index.rules.public_tags + index.rules.private_tags
        response = page(
            request,
            "note.html",
            vault,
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
        vault = vault_of(request)
        index = vault.index
        etag = make_etag(
            index.public_fingerprint(), "graph", center or "", str(depth), _prefix(request)
        )
        if _etag_matches(request, etag):
            return Response(status_code=304, headers={"ETag": etag})
        data = (
            index.local_graph(center, depth=depth, public_only=True)
            if center
            else index.graph(public_only=True)
        )
        ctx = context_for(index, public_only=True, url_prefix=_prefix(request))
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
        vault = vault_of(request)
        ctx = context_for(vault.index, public_only=True, url_prefix=_prefix(request))
        hits = vault.index.search(q, public_only=True, limit=limit)
        results = [
            {"title": h["title"], "path": h["path"], "snippet": h["snippet"], "url": ctx.note_url(h["path"])}
            for h in hits
        ]
        return JSONResponse({"results": results})

    def asset(request: Request, path: str) -> Response:
        vault = vault_of(request)
        try:
            rel = normalize_rel(path)
            if not rel.lower().endswith(IMAGE_EXTENSIONS) or rel not in vault.index.public_assets():
                raise _not_found()
            target = resolve_in_vault(vault.index.root, rel, must_exist=True)
        except PathError:
            raise _not_found() from None
        media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        headers = {"Cache-Control": "public, max-age=300", "Content-Disposition": "inline"}
        if media_type == "image/svg+xml":
            headers["Content-Security-Policy"] = SVG_CSP
        return FileResponse(target, media_type=media_type, headers=headers)

    for prefix in ("", "/v/{slug}"):
        router.add_api_route(f"{prefix}/", home, methods=["GET"], include_in_schema=False)
        router.add_api_route(f"{prefix}/n/{{path:path}}", note, methods=["GET"], include_in_schema=False)
        router.add_api_route(f"{prefix}/api/graph", graph, methods=["GET"], include_in_schema=False)
        router.add_api_route(f"{prefix}/api/search", search, methods=["GET"], include_in_schema=False)
        router.add_api_route(f"{prefix}/assets/{{path:path}}", asset, methods=["GET"], include_in_schema=False)
    return router
