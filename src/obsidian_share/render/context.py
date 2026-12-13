"""Adapter that wires a VaultIndex into the renderer's RenderContext."""

from __future__ import annotations

from urllib.parse import quote

from obsidian_share.render.markdown import RenderContext
from obsidian_share.vault.index import IndexSnapshot, VaultIndex


def context_for(
    index: IndexSnapshot | VaultIndex, *, public_only: bool, url_prefix: str = "", max_embed_depth: int = 1
) -> RenderContext:
    def read_note(path: str) -> str | None:
        record = index.get(path)
        return record.parsed.body if record else None

    def is_public(path: str) -> bool:
        record = index.get(path)
        return bool(record and record.visibility.public)

    return RenderContext(
        resolve_note=lambda target: index.resolve_link(target, public_only=public_only),
        resolve_asset=index.resolve_asset,
        is_public=is_public,
        read_note=read_note,
        public_only=public_only,
        note_url=lambda path: f"{url_prefix}/n/{quote(path.removesuffix('.md'), safe='/')}",
        asset_url=lambda path: f"{url_prefix}/assets/{quote(path, safe='/')}",
        max_embed_depth=max_embed_depth,
        resolve_relative_note=lambda source, path: index.resolve_relative(source, path, public_only=public_only),
        resolve_relative_asset=index.resolve_relative_asset,
    )
