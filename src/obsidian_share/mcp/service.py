"""MCP tool logic: vault resolution, reads over the FULL vault, and guarded writes.

Public/private never limits what an MCP caller can read or write (the token's scopes and vault
range are the only limits); it is reported on every result and it gates only ONE thing: a write
that would turn a private note public needs an explicit ``confirm_public``.

Writes go exclusively through ``VaultRuntime.acommit`` with a ``write`` callback, so path safety,
locking, ``commit --only`` and the push schedule are the reviewed code paths.
"""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import PurePosixPath
from typing import Any

from obsidian_share.admin.audit import AuditService
from obsidian_share.admin.tokens import TokenInfo
from obsidian_share.mcp.lint import lint_vault
from obsidian_share.mcp.notes import (
    NoteWriteError,
    append_text,
    atomic_write,
    encode_like,
    read_for_edit,
    rewrite_markdown_links,
    rewrite_wikilinks,
    set_frontmatter_flag,
)
from obsidian_share.sync.repo import Identity
from obsidian_share.vault.index import MAX_NOTE_BYTES, NoteRecord
from obsidian_share.vault.links import Target
from obsidian_share.vault.links import candidates as link_candidates
from obsidian_share.vault.parser import parse_note
from obsidian_share.vault.paths import PathError, ensure_note_path, normalize_rel, resolve_in_vault
from obsidian_share.vault.profiles import profile_for
from obsidian_share.vault.registry import VaultRegistry
from obsidian_share.vault.runtime import VaultRuntime
from obsidian_share.vault.visibility import evaluate

log = logging.getLogger(__name__)
DEFAULT_LIST_LIMIT = 50
MAX_LIST_LIMIT = 200
MAX_QUERY = 200
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class McpError(Exception):
    """A refused tool call. The text is shown to an AI agent: say what is wrong and what to do next."""


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _vis(rec: NoteRecord) -> dict[str, Any]:
    return {"public": rec.visibility.public, "reason": rec.visibility.reason}


class _Journal:
    """Undo steps for a write, run by the worker under its locks if the commit is refused."""

    def __init__(self) -> None:
        self._steps: list[Callable[[], None]] = []

    def add(self, step: Callable[[], None]) -> None:
        self._steps.append(step)

    def undo(self) -> None:
        for step in reversed(self._steps):
            try:
                step()
            except Exception:
                log.warning("rollback step failed", exc_info=True)


_FORBIDDEN_NAME_CHARS = frozenset('<>:"|?*\\')
_WINDOWS_RESERVED = frozenset({"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))})


class NoteService:
    def __init__(self, registry: VaultRegistry, audit: AuditService) -> None:
        self._registry = registry
        self._audit = audit

    # ------------------------------------------------------------------ resolution
    def runtime_for(self, info: TokenInfo, vault: str | None, scope: str) -> VaultRuntime:
        """The vault a call targets. A vault outside the token's range answers exactly like one that
        does not exist, so a token cannot probe for other vaults."""
        if scope not in info.scopes:
            raise McpError(f"This token has no '{scope}' scope. Ask an administrator for a token that includes it.")
        allowed = sorted(info.vault_slugs)
        slug = vault
        if slug is None:
            default = self._registry.default_slug
            if default in info.vault_slugs:
                slug = default
            elif len(allowed) == 1:
                slug = allowed[0]
            else:
                raise McpError(f"Specify `vault`. Vaults this token can use: {', '.join(allowed) or 'none'}.")
        runtime = self._registry.get(slug) if slug in info.vault_slugs else None
        if runtime is None or not runtime.config.enabled or not info.allows(slug, scope):
            raise McpError(f"Vault {slug!r} was not found or this token cannot access it. Call obsidian_list_vaults to see the vaults available to you.")
        return runtime

    @staticmethod
    def _rel(path: str) -> str:
        if _CONTROL.search(path):
            raise McpError("Invalid note path: control characters are not allowed.")
        try:
            return ensure_note_path(path)
        except PathError as exc:
            raise McpError(f"Invalid note path {path!r}: {exc}. Use a vault-relative path ending in .md, e.g. 'folder/Note.md'.") from None

    @staticmethod
    def _writable_name(rel: str) -> None:
        stem = PurePosixPath(rel).stem
        if any(ch in stem for ch in "|#^[]"):
            raise McpError("Note names may not contain | # ^ [ or ] (they break [[wikilinks]]). Choose a simpler file name.")
        for segment in rel.split("/"):
            bad = sorted({ch for ch in segment if ch in _FORBIDDEN_NAME_CHARS or ord(ch) < 32})
            if bad:
                shown = " ".join(repr(ch)[1:-1] for ch in bad)
                raise McpError(f"Names may not contain {shown}: Windows checkouts and Obsidian reject them (and | splits a table cell that links to the note). Choose a simpler name.")
            if segment != segment.strip() or segment.endswith("."):
                raise McpError(f"A name may not start or end with a space, or end with a dot ({segment!r}): Windows checkouts reject it.")
            if segment.split(".")[0].lower() in _WINDOWS_RESERVED:
                raise McpError(f"{segment!r} is a reserved name on Windows. Choose another name.")

    @staticmethod
    def _record(runtime: VaultRuntime, rel: str) -> NoteRecord:
        rec = runtime.index.snapshot().get(rel)
        if rec is None:
            raise McpError(f"Note not found: {rel}. Use obsidian_list_notes or obsidian_search_notes to find the right path.")
        return rec

    # ------------------------------------------------------------------ reads
    def list_vaults(self, info: TokenInfo) -> dict[str, Any]:
        if "read" not in info.scopes:
            raise McpError("This token has no 'read' scope.")
        rows = []
        for slug in sorted(info.vault_slugs):
            runtime = self._registry.get(slug)
            if runtime is None or not runtime.config.enabled:
                continue
            status = runtime.status()
            blocker = runtime.write_blocker()
            rows.append({
                "slug": slug, "name": status.name, "notes": status.notes,
                "kind": runtime.config.kind, "wiki_dir": runtime.config.wiki_dir if runtime.config.kind == "llm_wiki" else None,
                "default": slug == self._registry.default_slug,
                "writable": "write" in info.scopes and blocker is None,
                "read_only_reason": blocker,
            })
        return {"vaults": rows}

    def list_notes(
        self, info: TokenInfo, vault: str | None, folder: str | None, tag: str | None,
        visibility: str, limit: int, cursor: str | None,
    ) -> dict[str, Any]:
        runtime = self.runtime_for(info, vault, "read")
        if visibility not in {"all", "public", "private"}:
            raise McpError("visibility must be 'all', 'public' or 'private'.")
        limit = max(1, min(limit, MAX_LIST_LIMIT))
        offset = self._cursor(cursor)
        prefix = folder.strip("/") + "/" if folder and folder.strip("/") else None
        wanted = tag.lstrip("#").lower() if tag else None
        rows = []
        for rec in runtime.index.snapshot().records():
            if prefix and not rec.path.startswith(prefix):
                continue
            if wanted and wanted not in {t.lower() for t in rec.parsed.tags}:
                continue
            if visibility != "all" and rec.visibility.public != (visibility == "public"):
                continue
            rows.append(rec)
        page = rows[offset : offset + limit]
        more = offset + limit < len(rows)
        return {
            "notes": [
                {"path": r.path, "title": r.title, "tags": sorted(r.parsed.tags), "visibility": _vis(r), "size": r.size}
                for r in page
            ],
            "total": len(rows), "count": len(page), "has_more": more,
            "next_cursor": str(offset + limit) if more else None,
        }

    @staticmethod
    def _cursor(cursor: str | None) -> int:
        if not cursor:
            return 0
        if not cursor.isdigit() or len(cursor) > 9:
            raise McpError("Invalid cursor: pass the next_cursor value from the previous call unchanged.")
        return int(cursor)

    def read_note(self, info: TokenInfo, vault: str | None, path: str) -> dict[str, Any]:
        runtime = self.runtime_for(info, vault, "read")
        rel = self._rel(path)
        snap = runtime.index.snapshot()
        rec = self._record(runtime, rel)
        if rec.readonly_reason:
            raise McpError(f"Note {rel} cannot be read through MCP ({rec.readonly_reason}).")
        return {
            "path": rec.path, "title": rec.title, "content": rec.text, "sha": rec.sha,
            "frontmatter": _jsonable(rec.parsed.frontmatter), "tags": sorted(rec.parsed.tags),
            "visibility": _vis(rec), "size": rec.size, "modified": datetime.fromtimestamp(rec.mtime).astimezone().isoformat(),
            "outlinks": snap.outlinks(rel), "backlinks": snap.backlinks(rel, public_only=False),
            "unresolved_links": snap.unresolved(rel),
        }

    def search_notes(
        self, info: TokenInfo, vault: str | None, query: str, limit: int,
        tag: str | None, folder: str | None, visibility: str,
    ) -> dict[str, Any]:
        runtime = self.runtime_for(info, vault, "read")
        query = query.strip()
        if not query or len(query) > MAX_QUERY:
            raise McpError(f"query must be 1-{MAX_QUERY} characters.")
        if visibility not in {"all", "public", "private"}:
            raise McpError("visibility must be 'all', 'public' or 'private'.")
        limit = max(1, min(limit, MAX_LIST_LIMIT))
        hits, total = runtime.index.snapshot().search_with_total(
            query, public_only=False, limit=limit, tag=tag, folder=folder, visibility=visibility
        )
        return {"results": hits, "count": len(hits), "total": total, "has_more": total > len(hits)}

    def get_links(self, info: TokenInfo, vault: str | None, path: str, depth: int) -> dict[str, Any]:
        runtime = self.runtime_for(info, vault, "read")
        rel = self._rel(path)
        self._record(runtime, rel)
        graph = runtime.index.snapshot().local_graph(rel, depth=max(1, min(depth, 3)), public_only=False)
        return {"center": rel, **graph}

    @staticmethod
    def _sync_view(sync: Any) -> dict[str, Any] | None:
        if sync is None:
            return None
        return {
            "state": sync.state, "last_error": sync.last_error,
            "last_sync_at": datetime.fromtimestamp(sync.last_sync_at, UTC).isoformat() if sync.last_sync_at else None,
            "unpushed_commits": sync.unpushed,
        }

    def sync_vault(self, info: TokenInfo, vault: str | None) -> dict[str, Any]:
        """Pull the remote now (and push what waits), exactly what the console's "지금 동기화" does. Blocking (runs git):
        the server calls it off the event loop. A `read` token may do it: it only mirrors what the remote already has,
        the background loop does the same every interval, and it never discards local work (fast-forward only)."""
        runtime = self.runtime_for(info, vault, "read")
        if runtime.worker is None:
            raise McpError("This vault is not synchronised with git (it is read-only or has no remote): there is nothing to pull.")
        before = runtime.status()
        report = runtime.worker.sync_once()
        after = runtime.status()
        try:
            self._audit.record(f"mcp:{info.name}", "mcp.vault_synced", target=runtime.config.slug, detail={"outcome": report.outcome})
        except Exception:
            log.exception("audit record failed for an MCP sync of %s", runtime.config.slug)
        moved = before.sync is not None and after.sync is not None and before.sync.head != after.sync.head
        return {
            "slug": after.slug, "outcome": report.outcome, "pulled": moved,
            "notes_before": before.notes, "notes": after.notes, "sync": self._sync_view(after.sync),
        }

    def vault_status(self, info: TokenInfo, vault: str | None) -> dict[str, Any]:
        runtime = self.runtime_for(info, vault, "read")
        status = runtime.status()
        sync = status.sync
        blocker = runtime.write_blocker()
        return {
            "slug": status.slug, "name": status.name, "notes": status.notes,
            "kind": runtime.config.kind, "wiki_dir": runtime.config.wiki_dir if runtime.config.kind == "llm_wiki" else None,
            "publication": {  # what an anonymous visitor can see, so an agent knows where publishing happens
                "public_folder": runtime.config.rules.scope.rstrip("/") or None,
                "private_tags": list(runtime.config.rules.private_tags),
                "public_tags": list(runtime.config.rules.public_tags),
            },
            "writable": blocker is None, "read_only_reason": blocker,
            "warnings": list(status.warnings),
            "sync": self._sync_view(sync),
        }

    def _history_repo(self, runtime: VaultRuntime) -> Any:
        if runtime.repo is None:
            raise McpError("This vault has no git history: it is not a git repository.")
        return runtime.repo

    def recent_changes(self, info: TokenInfo, vault: str | None, limit: int, folder: str | None) -> dict[str, Any]:
        """Latest commits touching notes. Blocking (runs git): the server calls it off the event loop."""
        runtime = self.runtime_for(info, vault, "read")
        repo = self._history_repo(runtime)
        wanted = self._folder(folder)
        changes, complete = repo.recent_changes(max(1, min(limit, 100)), wanted)
        snap = runtime.index.snapshot()
        for change in changes:
            for item in change["files"]:
                rec = snap.get(item["path"])
                item["public"] = None if rec is None else rec.visibility.public
        return {"changes": changes, "complete": complete}

    def note_history(self, info: TokenInfo, vault: str | None, path: str, limit: int) -> dict[str, Any]:
        runtime = self.runtime_for(info, vault, "read")
        repo = self._history_repo(runtime)
        rel = self._rel(path)
        return {"path": rel, "history": repo.file_history(rel, max(1, min(limit, 100)))}

    def lint(self, info: TokenInfo, vault: str | None, limit: int) -> dict[str, Any]:
        runtime = self.runtime_for(info, vault, "read")
        profile = profile_for(runtime.config.kind)
        wiki_dir = runtime.config.wiki_dir
        report = lint_vault(
            runtime.index.snapshot(), scope=profile.folder_scope(wiki_dir), special=profile.special_pages(wiki_dir),
            requires_sources=profile.requires_sources, scope_is_public=bool(runtime.config.rules.scope),
            limit=max(1, min(limit, MAX_LIST_LIMIT)),
        )
        return {"kind": runtime.config.kind, **report}

    @staticmethod
    def _folder(folder: str | None) -> str:
        if not folder:
            return ""
        if _CONTROL.search(folder):
            raise McpError("Invalid folder: control characters are not allowed.")
        try:
            return normalize_rel(folder)
        except PathError as exc:
            raise McpError(f"Invalid folder {folder!r}: {exc}. Use a vault-relative folder such as 'wiki' or 'notes/ideas'.") from None

    # ------------------------------------------------------------------ write plumbing
    @staticmethod
    def _check_size(text: str, what: str = "content") -> None:
        if len(text.encode("utf-8")) > MAX_NOTE_BYTES:
            raise McpError(f"{what} is larger than the {MAX_NOTE_BYTES} byte note limit. Split it into several notes.")

    @staticmethod
    def _guard_publication(
        runtime: VaultRuntime, rel: str, new_text: str, *, original: bytes | None,
        old_rel: str | None, old_text: str | None, confirm: bool,
    ) -> None:
        """Turning a private note public publishes it to the open web: require explicit confirmation.
        The decision is made on the bytes that will really be written, parsed exactly as the index
        parses them (a leading BOM must not hide frontmatter from the guard but not from the index)."""
        rules = runtime.index.rules
        indexed = encode_like(original, new_text).decode("utf-8").removeprefix("\ufeff")
        now_public = evaluate(rel, parse_note(indexed), rules)
        was_public = old_text is not None and evaluate(old_rel or rel, parse_note(old_text), rules).public
        if now_public.public and not was_public and not confirm:
            raise NoteWriteError(
                f"This change would PUBLISH {rel} on the open website ({now_public.reason}). "
                "Re-send with confirm_public=true if that is intended; otherwise add `publish: false` "
                + (f"or the private tag #{rules.private_tags[0]} " if rules.private_tags else "")
                + "to keep it private."
            )

    async def _commit(
        self, info: TokenInfo, runtime: VaultRuntime, rels: list[str], message: str, action: str,
        write: Callable[[], None], journal: _Journal, detail: dict[str, Any],
    ) -> str | None:
        author = Identity.sanitized(f"{info.name} via MCP", f"{info.owner}@obsidian-share")

        def rollback() -> None:
            journal.undo()  # files first, then the index: nothing of ours may stay staged
            if runtime.repo is not None:
                try:
                    runtime.repo.unstage(rels)
                except Exception:
                    log.warning("could not unstage after a refused commit", exc_info=True)

        sha = await runtime.acommit(rels, f"mcp: {message}", author=author, write=write, rollback=rollback)
        try:
            await asyncio.to_thread(
                self._audit.record, f"mcp:{info.name}", action, target=f"{runtime.config.slug}:{rels[0]}",
                detail={"token": info.prefix, "owner": info.owner, "commit": sha, **detail},
            )
        except Exception:
            log.exception("audit record failed for an MCP write that was committed (%s %s)", action, rels[0])
        return sha

    @staticmethod
    def _conflict(info: TokenInfo, rel: str, sha: str) -> NoteWriteError:
        """A stale expected_sha. The current sha is only revealed to tokens that may read the note."""
        if "read" in info.scopes:
            return NoteWriteError(
                f"Conflict: {rel} changed since you read it (current sha {sha}). Call obsidian_read_note again, "
                "merge your change into the new content, and retry with the new sha."
            )
        return NoteWriteError(f"Conflict: {rel} changed since the sha you passed. Re-read it with a token that can read, then retry.")

    @staticmethod
    def _fresh(runtime: VaultRuntime, rel: str) -> NoteRecord | None:
        return runtime.index.snapshot().get(rel)

    def _result(self, runtime: VaultRuntime, rel: str, sha: str | None, **extra: Any) -> dict[str, Any]:
        rec = self._fresh(runtime, rel)
        out: dict[str, Any] = {"path": rel, "commit": sha}
        if rec is not None:
            out.update(sha=rec.sha, visibility=_vis(rec))
        return {**out, **extra}

    @staticmethod
    def _remember(journal: _Journal, runtime: VaultRuntime, rel: str, previous: bytes | None) -> None:
        """Undo for one file: restore its bytes, or remove it if it did not exist before."""
        def undo() -> None:
            if previous is None:
                resolve_in_vault(runtime.root, rel).unlink(missing_ok=True)
            else:
                atomic_write(runtime.root, rel, previous)
        journal.add(undo)

    # ------------------------------------------------------------------ writes
    async def create_note(self, info: TokenInfo, vault: str | None, path: str, content: str, confirm_public: bool) -> dict[str, Any]:
        runtime = self.runtime_for(info, vault, "write")
        rel = self._rel(path)
        self._writable_name(rel)
        self._check_size(content)
        if self._fresh(runtime, rel) is not None:
            raise McpError(f"Note already exists: {rel}. Use obsidian_update_note (with expected_sha from obsidian_read_note) or obsidian_append_to_note.")
        journal = _Journal()

        def write() -> None:
            if (runtime.root / rel).exists() or resolve_in_vault(runtime.root, rel).exists():
                raise NoteWriteError(f"Note already exists: {rel}. Use obsidian_update_note or obsidian_append_to_note.")
            self._guard_publication(runtime, rel, content, original=None, old_rel=None, old_text=None, confirm=confirm_public)
            self._remember(journal, runtime, rel, None)
            atomic_write(runtime.root, rel, encode_like(None, content))

        sha = await self._commit(info, runtime, [rel], f"create {rel}", "mcp.note_created", write, journal, {})
        return self._result(runtime, rel, sha, created=True)

    async def update_note(
        self, info: TokenInfo, vault: str | None, path: str, content: str, expected_sha: str, confirm_public: bool
    ) -> dict[str, Any]:
        runtime = self.runtime_for(info, vault, "write")
        rel = self._rel(path)
        self._check_size(content)
        self._record(runtime, rel)
        journal = _Journal()

        def write() -> None:
            read, old_text = read_for_edit(runtime.root, rel)
            if read.sha != expected_sha:
                raise self._conflict(info, rel, read.sha)
            self._guard_publication(runtime, rel, content, original=read.data, old_rel=rel, old_text=old_text, confirm=confirm_public)
            self._remember(journal, runtime, rel, read.data)
            atomic_write(runtime.root, rel, encode_like(read.data, content))

        sha = await self._commit(info, runtime, [rel], f"update {rel}", "mcp.note_updated", write, journal, {})
        return self._result(runtime, rel, sha, changed=sha is not None)

    async def append_to_note(
        self, info: TokenInfo, vault: str | None, path: str, text: str, heading: str | None,
        expected_sha: str | None, confirm_public: bool,
    ) -> dict[str, Any]:
        runtime = self.runtime_for(info, vault, "write")
        rel = self._rel(path)
        self._check_size(text, "text")
        self._record(runtime, rel)
        journal = _Journal()

        def write() -> None:
            read, old_text = read_for_edit(runtime.root, rel)
            if expected_sha is not None and read.sha != expected_sha:
                raise self._conflict(info, rel, read.sha)
            new_text = append_text(old_text, text, heading, list_headings="read" in info.scopes)
            self._check_size(new_text, "the resulting note")
            self._guard_publication(runtime, rel, new_text, original=read.data, old_rel=rel, old_text=old_text, confirm=confirm_public)
            self._remember(journal, runtime, rel, read.data)
            atomic_write(runtime.root, rel, encode_like(read.data, new_text))

        sha = await self._commit(info, runtime, [rel], f"append to {rel}", "mcp.note_appended", write, journal, {"heading": heading})
        return self._result(runtime, rel, sha, changed=sha is not None)

    async def set_visibility(
        self, info: TokenInfo, vault: str | None, path: str, public: bool, confirm_public: bool
    ) -> dict[str, Any]:
        runtime = self.runtime_for(info, vault, "write")
        rel = self._rel(path)
        self._record(runtime, rel)
        key = runtime.index.rules.frontmatter_keys[0] if runtime.index.rules.frontmatter_keys else "publish"
        journal = _Journal()

        def write() -> None:
            read, old_text = read_for_edit(runtime.root, rel)
            new_text = set_frontmatter_flag(old_text, key, public)
            self._guard_publication(runtime, rel, new_text, original=read.data, old_rel=rel, old_text=old_text, confirm=confirm_public)
            self._remember(journal, runtime, rel, read.data)
            atomic_write(runtime.root, rel, encode_like(read.data, new_text))

        sha = await self._commit(
            info, runtime, [rel], f"set {key}: {str(public).lower()} on {rel}", "mcp.visibility_changed",
            write, journal, {"requested_public": public},
        )
        out = self._result(runtime, rel, sha, changed=sha is not None)
        actual = out.get("visibility", {}).get("public", False)
        if actual != public:
            state = "private" if public else "PUBLIC"
            out["warning"] = (
                f"`{key}: {str(public).lower()}` is set, but the note is still {state} because: "
                f"{out['visibility']['reason']}. Remove the conflicting tag, rule or duplicate frontmatter key."
            )
        return out

    async def delete_note(self, info: TokenInfo, vault: str | None, path: str, expected_sha: str | None) -> dict[str, Any]:
        runtime = self.runtime_for(info, vault, "write")
        rel = self._rel(path)
        self._record(runtime, rel)
        journal = _Journal()

        def write() -> None:
            read, _ = read_for_edit(runtime.root, rel)
            if expected_sha is not None and read.sha != expected_sha:
                raise self._conflict(info, rel, read.sha)
            self._remember(journal, runtime, rel, read.data)
            resolve_in_vault(runtime.root, rel).unlink()

        sha = await self._commit(info, runtime, [rel], f"delete {rel}", "mcp.note_deleted", write, journal, {})
        return {"path": rel, "deleted": sha is not None, "commit": sha}

    async def move_note(
        self, info: TokenInfo, vault: str | None, src: str, dst: str, update_links: bool, confirm_public: bool
    ) -> dict[str, Any]:
        runtime = self.runtime_for(info, vault, "write")
        src_rel, dst_rel = self._rel(src), self._rel(dst)
        if src_rel == dst_rel:
            raise McpError("src and dst are the same path.")
        self._writable_name(dst_rel)
        snap = runtime.index.snapshot()
        self._record(runtime, src_rel)
        clash = snap.canonical_note(dst_rel) or snap.canonical_asset(dst_rel)  # also a path that differs only in case
        if snap.get(dst_rel) is not None or (clash is not None and clash != src_rel):
            raise McpError(f"Destination already exists: {clash or dst_rel}. Choose another path or delete it first.")
        candidates = [p for p in snap.backlinks(src_rel, public_only=False) if p != src_rel] if update_links else []
        dst_noext = dst_rel[:-3]
        stems = Counter(PurePosixPath(p).stem for p in snap.paths() if p != src_rel)
        short = PurePosixPath(dst_rel).stem

        def new_target(raw: str) -> str:
            return dst_noext if "/" in raw or stems[short] else short

        def resolves(raw: str) -> str | None:
            return snap.resolve_link(raw, public_only=False)

        def exists(path: str) -> str | None:
            return snap.canonical_note(path) or snap.canonical_asset(path)

        def fix_links(text: str, *, old: str, new: str, wikilinks: bool = True) -> str:
            """[[wikilinks]] by name, then standard [text](path) links by path, for a note moving old -> new."""
            by_name = rewrite_wikilinks(text, source=src_rel, resolves=resolves, new_target=new_target) if wikilinks else text
            return rewrite_markdown_links(by_name, old_path=old, new_path=new, moved={src_rel: dst_rel}, exists=exists)

        def exists_after(path: str) -> str | None:
            """``exists`` as it will be once the move is done."""
            if unicodedata.normalize("NFC", path).casefold() == dst_rel.casefold():
                return dst_rel
            found = exists(path)
            return None if found == src_rel else found

        def first(paths_: list[str], present: Callable[[str], str | None]) -> str | None:
            return next((found for p in paths_ if (found := present(p))), None)

        after_tables = snap.tables_after_rename(src_rel, dst_rel)

        def relative_links(parsed: Any) -> list[Any]:
            """Every link whose meaning a move can change: path links and [[wikilinks]] (not external ones)."""
            return list(parsed.links)

        def wikilink_changed(before: Any, after: Any) -> bool:
            meant = snap.resolve_link(before.target)
            if meant is None:
                return False  # it was broken before: not caused by this move
            wanted = dst_rel if meant == src_rel else meant
            return snap.resolve_link_after_rename(after_tables, after.target, src_rel, dst_rel) != wanted

        def links_changed_meaning(was: list[Any], now: list[Any], *, old: str, new: str) -> bool:
            """Does any standard link of a note that lived at ``old`` (links ``was``) and will live at ``new``
            (links ``now``) mean something different after the move? That is a link form the rewriter could
            not edit (the index knows it, the rewrite does not): report it, never leave it silently broken."""
            if len(was) != len(now):
                return True
            for b, a in zip(was, now, strict=True):
                if not b.relative or not a.relative:
                    if b.relative != a.relative or wikilink_changed(b, a):
                        return True
                    continue
                meant = first(link_candidates(old, Target(b.target)), exists)
                if meant is None:
                    continue  # it was broken before: not caused by this move
                if first(link_candidates(new, Target(a.target)), exists_after) != {src_rel: dst_rel}.get(meant, meant):
                    return True
            return False

        def analyse(linker: str) -> tuple[bool, bool]:
            """(would the rewrite change this note, does a link in it mean something else after the move)."""
            rec = snap.get(linker)
            if rec is None:
                return False, False
            fixed = fix_links(rec.text, old=linker, new=linker)
            after = relative_links(parse_note(fixed)) if fixed != rec.text else relative_links(rec.parsed)
            return fixed != rec.text, links_changed_meaning(relative_links(rec.parsed), after, old=linker, new=linker)

        def shadowed() -> list[str]:
            """Notes that do not link to the moved note but have a link that may now find it instead of the file it
            meant: a path link that, from its own folder, resolves to the moved note (``note.md`` at the root, the moved
            note lands next to its linker), or a ``[[wikilink]]`` by a name that the moved note now shares with another."""
            if not update_links:
                return []
            wanted = PurePosixPath(dst_rel).name.casefold()
            stem = PurePosixPath(dst_rel).stem.casefold()
            found: list[str] = []
            for path in snap.paths():
                if path == src_rel or path in linked_here:
                    continue
                rec = snap.get(path)
                if rec is None:
                    continue
                links = relative_links(rec.parsed)
                # a cheap name filter first, then the real before/after comparison
                if any(
                    PurePosixPath(link.target).name.casefold() == (wanted if link.relative else stem)
                    or (not link.relative and PurePosixPath(link.target.removesuffix(".md")).name.casefold() == stem)
                    for link in links
                ) and links_changed_meaning(links, links, old=path, new=path):
                    found.append(path)
            return found

        def own_links_broken() -> bool:
            rec = snap.get(src_rel)
            if rec is None:
                return False
            moved_text = fix_links(rec.text, old=src_rel, new=dst_rel, wikilinks=update_links)
            return links_changed_meaning(relative_links(rec.parsed), relative_links(parse_note(moved_text)), old=src_rel, new=dst_rel)

        linked_here = set(candidates)

        def plan() -> tuple[list[str], set[str], list[str]]:
            results = {p: analyse(p) for p in candidates}
            edits = [p for p, (changed, _) in results.items() if changed]
            # a note with uncommitted work is never rewritten (and never committed) by an agent
            dirty_now = runtime.repo.changed_among(edits) if runtime.repo is not None and edits else set()
            unfixed = [p for p, (_, broken) in results.items() if broken and p not in dirty_now]
            return edits, dirty_now, unfixed + shadowed() + ([dst_rel] if own_links_broken() else [])

        edits, dirty, unfixed = await asyncio.to_thread(plan)  # regex work and a git subprocess: not on the event loop
        linkers = [p for p in edits if p not in dirty]
        journal = _Journal()
        changed: list[str] = []
        audit_detail: dict[str, Any] = {"to": dst_rel}  # filled in by write(), read by _commit AFTER the commit

        def write() -> None:
            src_read, src_text = read_for_edit(runtime.root, src_rel)
            src_abs = resolve_in_vault(runtime.root, src_rel)
            dst_abs = resolve_in_vault(runtime.root, dst_rel)
            if dst_abs.exists() or (runtime.root / dst_rel).exists():
                raise NoteWriteError(f"Destination already exists: {dst_rel}.")
            # the bytes that will really be written: the guard must judge THEM (a rewritten link can change what hides a note)
            own = fix_links(src_text, old=src_rel, new=dst_rel, wikilinks=update_links)  # without update_links: path links only
            self._guard_publication(runtime, dst_rel, own, original=src_read.data, old_rel=src_rel, old_text=src_text, confirm=confirm_public)
            plan: list[tuple[str, bytes, bytes]] = []  # decide every rewrite BEFORE touching the disk
            if runtime.repo is not None and (late := runtime.repo.changed_among([src_rel, *linkers])):
                raise NoteWriteError(f"Uncommitted changes appeared in {', '.join(sorted(late))}; commit or discard them first, then retry.")
            for linker in linkers:
                read, text = read_for_edit(runtime.root, linker)
                updated = fix_links(text, old=linker, new=linker)
                if updated != text:
                    self._guard_publication(runtime, linker, updated, original=read.data, old_rel=linker, old_text=text, confirm=confirm_public)
                    plan.append((linker, read.data, encode_like(read.data, updated)))
            dst_abs.parent.mkdir(parents=True, exist_ok=True)
            src_abs.rename(dst_abs)

            def undo_rename() -> None:
                dst_abs.rename(src_abs)

            journal.add(undo_rename)
            # the moved note's own relative links must keep pointing at the same files from its new folder
            if own != src_text:
                self._remember(journal, runtime, dst_rel, src_read.data)
                atomic_write(runtime.root, dst_rel, encode_like(src_read.data, own))
            for linker, before, after in plan:
                self._remember(journal, runtime, linker, before)
                atomic_write(runtime.root, linker, after)
                changed.append(linker)
            audit_detail["links_updated"] = len(changed)

        rels = [src_rel, dst_rel, *linkers]
        sha = await self._commit(
            info, runtime, rels, f"move {src_rel} to {dst_rel}", "mcp.note_moved", write, journal, audit_detail,
        )
        out = {**self._result(runtime, dst_rel, sha), "moved_from": src_rel, "links_updated": sorted(changed)}
        warnings: list[str] = []
        if unfixed:
            out["links_not_updated"] = sorted(unfixed)
            warnings.append(
                "These notes have links that could not be rewritten automatically, or that may now point at the moved "
                f"note instead of what they meant; open them and check by hand: {', '.join(sorted(unfixed))}."
            )
        if dirty:
            out["links_skipped_uncommitted"] = sorted(dirty)
            warnings.append("Some notes linking here have uncommitted changes and were left untouched; their links to the old name are now broken.")
        if warnings:
            out["warning"] = " ".join(warnings)
        return out
