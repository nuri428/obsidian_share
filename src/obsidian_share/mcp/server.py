"""The MCP server: tool definitions, error mapping and the mount into the FastAPI app.

Transport: Streamable HTTP, stateless + JSON responses, so every request is authenticated on its own
(no session that could outlive a revoked token). Host/Origin headers are validated against BASE_URL
(DNS-rebinding defence) and no CORS headers are sent. Bodies are capped just above the note limit.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import math
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.templating import Jinja2Templates
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AuthProvider
from fastmcp.server.dependencies import get_access_token
from pydantic import Field
from starlette.types import ASGIApp, Receive, Scope, Send

from obsidian_share.admin.audit import AuditService
from obsidian_share.admin.state import AdminState
from obsidian_share.admin.tokens import TokenInfo, TokenService
from obsidian_share.core.ratelimit import RateLimits
from obsidian_share.core.version import PRODUCT_VERSION
from obsidian_share.mcp.auth import TokenAuth, token_info_from
from obsidian_share.mcp.notes import NoteWriteError
from obsidian_share.mcp.oauth import ObsidianOAuthProvider
from obsidian_share.mcp.service import DEFAULT_LIST_LIMIT, MAX_LIST_LIMIT, McpError, NoteService
from obsidian_share.sync.gitcmd import GitError
from obsidian_share.sync.repo import RepoStateError
from obsidian_share.sync.worker import SyncBusyError
from obsidian_share.vault.index import MAX_NOTE_BYTES
from obsidian_share.vault.paths import PathError
from obsidian_share.vault.registry import VaultRegistry
from obsidian_share.vault.runtime import ReadOnlyVaultError
from obsidian_share.web.admin.clientip import client_ip
from obsidian_share.web.oauth_routes import build_oauth_router

log = logging.getLogger(__name__)
MCP_PATH = "/mcp"
MAX_MCP_BODY = MAX_NOTE_BYTES * 2 + 64 * 1024  # a note, JSON-escaped, plus envelope

INSTRUCTIONS = """\
Read, search and edit an Obsidian vault that is kept in git. You see the WHOLE vault, public and
private notes alike; every note reports its `visibility` (what the anonymous website shows).
The server pulls from git about once a minute; call obsidian_sync to pull right now (after the user changed something elsewhere).
Workflow: obsidian_search_notes / obsidian_list_notes -> obsidian_read_note (gives `sha`) ->
obsidian_update_note(expected_sha=sha). Prefer obsidian_append_to_note for additions. Paths are vault-relative and end in .md. Wikilinks use
[[Note Name]]. Every write becomes a git commit. Making a private note public needs
confirm_public=true; do that only for content that is meant to be public (the user asked to publish it, or it
is a page of an LLM wiki, whose wiki folder is public by design: see `publication` in obsidian_vault_status).
"""

Vault = Annotated[str | None, Field(description="Vault slug. Optional when the token can use only one vault or the default vault.")]
Path_ = Annotated[str, Field(description="Vault-relative note path ending in .md, e.g. 'projects/Plan.md'.", min_length=1, max_length=400)]
Confirm = Annotated[bool, Field(description="Set true ONLY for content meant to be public (the user asked to publish it, or it belongs in an LLM wiki's public folder): it allows this change to make a private note public on the open website.")]
Visibility = Annotated[Literal["all", "public", "private"], Field(description="Filter by what the anonymous website shows. Default 'all'.")]

READ = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
WRITE = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}
DESTRUCTIVE = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False}
SYNC = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}  # talks to the git remote


def _caller() -> TokenInfo:
    access = get_access_token()
    if access is None:
        raise ToolError("Authentication required.")
    return token_info_from(access)


async def _guard[T](call: Awaitable[T]) -> T:
    """Turn every expected failure into a ToolError the agent can act on; mask the rest."""
    try:
        return await call
    except ToolError:
        raise
    except (McpError, NoteWriteError) as exc:
        raise ToolError(str(exc)) from None
    except PathError as exc:
        raise ToolError(f"Invalid path: {exc}") from None
    except ReadOnlyVaultError as exc:
        raise ToolError(f"This vault cannot be modified right now: {exc}") from None
    except SyncBusyError:
        raise ToolError("The vault is busy synchronising with git. Wait a few seconds and retry.") from None
    except RepoStateError as exc:
        raise ToolError(f"The git repository is not in a state that allows writing: {exc}") from None
    except GitError as exc:
        raise ToolError(f"The change could not be committed: {exc.public_message}. Nothing was changed.") from None
    except Exception:
        log.exception("unexpected MCP tool failure")
        raise ToolError("Internal error. Nothing was changed; try again or ask an administrator to check the server log.") from None


async def _now(value: Callable[[], Any]) -> Any:
    """Run a synchronous read in a worker thread: index scans, link maps and snippet building are
    O(vault size) and must never run on the event loop that also serves the public site."""
    return await asyncio.to_thread(value)


def build_mcp(
    tokens: TokenService, registry: VaultRegistry, audit: AuditService, limits: RateLimits | None = None,
    auth: AuthProvider | None = None,
) -> FastMCP:
    service = NoteService(registry, audit)
    limits = limits or RateLimits.disabled()

    def limited(kind: str) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
        """Charge one call to the calling token's read or write budget BEFORE the tool does any work."""
        limiter = limits.mcp_write if kind == "write" else limits.mcp_read
        rate = limits.mcp_write_rate if kind == "write" else limits.mcp_read_rate

        def decorate(tool: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
            @functools.wraps(tool)
            async def guarded(*args: Any, **kwargs: Any) -> Any:
                wait = limiter.acquire(_caller().token_id)
                if wait > 0:
                    raise ToolError(
                        f"Rate limit exceeded for this token ({rate} {kind} calls per minute). "
                        f"Wait about {max(1, math.ceil(wait))} seconds before the next call and do not retry in a tight loop."
                    )
                return await tool(*args, **kwargs)

            return guarded

        return decorate
    mcp = FastMCP("obsidian_share_mcp", instructions=INSTRUCTIONS, version=PRODUCT_VERSION, auth=auth or TokenAuth(tokens), mask_error_details=True)

    @mcp.tool(name="obsidian_list_vaults", annotations=READ)
    @limited("read")
    async def list_vaults() -> dict[str, Any]:
        """List the vaults this token can use.

        Returns {vaults: [{slug, name, notes, kind: obsidian|llm_wiki, wiki_dir?, default, writable, read_only_reason}]}."""
        return await _guard(_now(lambda: service.list_vaults(_caller())))

    @mcp.tool(name="obsidian_list_notes", annotations=READ)
    @limited("read")
    async def list_notes(
        vault: Vault = None,
        folder: Annotated[str | None, Field(description="Only notes under this folder, e.g. 'projects'.")] = None,
        tag: Annotated[str | None, Field(description="Only notes with this tag (with or without #).")] = None,
        visibility: Visibility = "all",
        limit: Annotated[int, Field(ge=1, le=MAX_LIST_LIMIT)] = DEFAULT_LIST_LIMIT,
        cursor: Annotated[str | None, Field(description="next_cursor from the previous call.")] = None,
    ) -> dict[str, Any]:
        """List notes sorted by path. Paginated: while has_more is true, pass next_cursor as `cursor`.

        Returns {notes: [{path, title, tags, visibility: {public, reason}, size}], total, count, has_more, next_cursor}."""
        return await _guard(_now(lambda: service.list_notes(_caller(), vault, folder, tag, visibility, limit, cursor)))

    @mcp.tool(name="obsidian_read_note", annotations=READ)
    @limited("read")
    async def read_note(path: Path_, vault: Vault = None) -> dict[str, Any]:
        """Read one note.

        Returns {path, title, content (full Markdown), sha (pass as expected_sha to update/delete), frontmatter, tags,
        visibility: {public, reason}, size, modified, outlinks, backlinks, unresolved_links}."""
        return await _guard(_now(lambda: service.read_note(_caller(), vault, path)))

    @mcp.tool(name="obsidian_search_notes", annotations=READ)
    @limited("read")
    async def search_notes(
        query: Annotated[str, Field(description="Text to find in titles, paths, tags and bodies.", min_length=1, max_length=200)],
        vault: Vault = None,
        limit: Annotated[int, Field(ge=1, le=MAX_LIST_LIMIT)] = 20,
        tag: Annotated[str | None, Field(description="Only notes with this tag.")] = None,
        folder: Annotated[str | None, Field(description="Only notes under this folder.")] = None,
        visibility: Visibility = "all",
    ) -> dict[str, Any]:
        """Search ALL notes, public and private.

        Returns {results: [{path, title, score, snippet, public}], count, total, has_more}."""
        return await _guard(_now(lambda: service.search_notes(_caller(), vault, query, limit, tag, folder, visibility)))

    @mcp.tool(name="obsidian_get_links", annotations=READ)
    @limited("read")
    async def get_links(
        path: Path_, vault: Vault = None,
        depth: Annotated[int, Field(ge=1, le=3, description="How many link hops around the note (1-3).")] = 1,
    ) -> dict[str, Any]:
        """The local link graph around a note, including private notes.

        Returns {center, nodes: [{id, ...}], edges: [{source, target}]}."""
        return await _guard(_now(lambda: service.get_links(_caller(), vault, path, depth)))

    @mcp.tool(name="obsidian_vault_status", annotations=READ)
    @limited("read")
    async def vault_status(vault: Vault = None) -> dict[str, Any]:
        """Sync state of a vault.

        Returns {slug, name, notes, kind, wiki_dir?, publication: {public_folder, private_tags, public_tags}, writable,
        read_only_reason, warnings, sync: {state, last_error, last_sync_at, unpushed_commits}}.
        `publication` tells what the website publishes: for an LLM wiki only `public_folder`, minus pages tagged with a private tag."""
        return await _guard(_now(lambda: service.vault_status(_caller(), vault)))

    @mcp.tool(name="obsidian_sync", annotations=SYNC)
    @limited("write")
    async def sync(vault: Vault = None) -> dict[str, Any]:
        """Pull the latest changes from the git remote NOW (the server does it on its own every minute or so) and push
        what is waiting. Use it right after the user says they changed something in Obsidian or on GitHub, so the
        notes you read are current. Never discards local work: it only fast-forwards. Needs a git-backed vault.

        Returns {slug, outcome: synced|attention|blocked|error, pulled: bool (new commits arrived), notes_before, notes,
        sync: {state, last_error, last_sync_at, unpushed_commits}}. If `outcome` is not `synced`, read `sync.last_error`."""
        return await _guard(_now(lambda: service.sync_vault(_caller(), vault)))

    @mcp.tool(name="obsidian_recent_changes", annotations=READ)
    @limited("read")
    async def recent_changes(
        vault: Vault = None,
        limit: Annotated[int, Field(ge=1, le=100, description="How many commits (newest first).")] = 20,
        folder: Annotated[str | None, Field(description="Only commits that touched this vault folder, e.g. 'wiki'.")] = None,
    ) -> dict[str, Any]:
        """The latest git commits that changed notes: who changed what, when. Use it to see what was touched lately
        (for example before a lint or to review an agent's work). Needs a git-backed vault.

        Returns {changes: [{commit, author, date, message, files: [{status: A|M|D, path, public: bool|null}], files_total}]}."""
        return await _guard(_now(lambda: service.recent_changes(_caller(), vault, limit, folder)))

    @mcp.tool(name="obsidian_note_history", annotations=READ)
    @limited("read")
    async def note_history(
        path: Path_, vault: Vault = None,
        limit: Annotated[int, Field(ge=1, le=100, description="How many commits (newest first).")] = 20,
    ) -> dict[str, Any]:
        """The commits that changed one note, following renames; works for a note that was deleted. Empty when the
        path never existed. Needs a git-backed vault.

        Returns {path, history: [{commit, author, date, message, change: A|M|D|R, path, renamed_from?}]}."""
        return await _guard(_now(lambda: service.note_history(_caller(), vault, path, limit)))

    @mcp.tool(name="obsidian_lint", annotations=READ)
    @limited("read")
    async def lint(
        vault: Vault = None,
        limit: Annotated[int, Field(ge=1, le=MAX_LIST_LIMIT, description="Maximum entries per problem list.")] = 50,
    ) -> dict[str, Any]:
        """Health check of the wiki: orphan pages nobody links to, broken links, pages without `sources` (LLM wiki),
        pages the private tags hide inside the public folder, public pages that link to private ones (their links
        are dead on the website), and duplicate titles. Scope: the wiki folder of an LLM wiki, else the whole vault.

        Returns {kind, scope, checks, counts, truncated, orphans, broken_links, missing_sources?, hidden_by_rules?,
        public_links_to_private, duplicate_titles}; lists are capped by `limit`, `counts` are exact."""
        return await _guard(_now(lambda: service.lint(_caller(), vault, limit)))

    @mcp.tool(name="obsidian_create_note", annotations=WRITE)
    @limited("write")
    async def create_note(
        path: Path_,
        content: Annotated[str, Field(description="Full Markdown, optionally starting with YAML frontmatter.")],
        vault: Vault = None, confirm_public: Confirm = False,
    ) -> dict[str, Any]:
        """Create a new note and commit it. Fails if the note already exists (use obsidian_update_note or obsidian_append_to_note).

        Returns {path, commit, sha, visibility, created}."""
        return await _guard(service.create_note(_caller(), vault, path, content, confirm_public))

    @mcp.tool(name="obsidian_update_note", annotations=WRITE)
    @limited("write")
    async def update_note(
        path: Path_,
        content: Annotated[str, Field(description="The complete new Markdown for the note (replaces the old content).")],
        expected_sha: Annotated[str, Field(description="The `sha` returned by read_note. The update is refused if the note changed since.")],
        vault: Vault = None, confirm_public: Confirm = False,
    ) -> dict[str, Any]:
        """Replace a note's content (optimistic concurrency via expected_sha) and commit it.

        Returns {path, commit, sha, visibility, changed}. On a stale sha it fails with Conflict: re-read and retry."""
        return await _guard(service.update_note(_caller(), vault, path, content, expected_sha, confirm_public))

    @mcp.tool(name="obsidian_append_to_note", annotations=WRITE)
    @limited("write")
    async def append_to_note(
        path: Path_,
        text: Annotated[str, Field(description="Markdown to append.")],
        vault: Vault = None,
        heading: Annotated[str | None, Field(description="Append at the end of this section (heading text) instead of the end of the note.")] = None,
        expected_sha: Annotated[str | None, Field(description="Optional: refuse if the note changed since this sha.")] = None,
        confirm_public: Confirm = False,
    ) -> dict[str, Any]:
        """Append text to a note (at the end, or under a heading) and commit. Safe against concurrent edits.

        Returns {path, commit, sha, visibility, changed}."""
        return await _guard(service.append_to_note(_caller(), vault, path, text, heading, expected_sha, confirm_public))

    @mcp.tool(name="obsidian_set_visibility", annotations=WRITE)
    @limited("write")
    async def set_visibility(
        path: Path_,
        public: Annotated[bool, Field(description="true: publish on the open website; false: hide it.")],
        vault: Vault = None, confirm_public: Confirm = False,
    ) -> dict[str, Any]:
        """Set the note's publish flag in its frontmatter. Publishing requires confirm_public=true. The result says
        whether the note is actually public (a private tag or rule can still win)."""
        return await _guard(service.set_visibility(_caller(), vault, path, public, confirm_public))

    @mcp.tool(name="obsidian_move_note", annotations=WRITE)
    @limited("write")
    async def move_note(
        src: Path_, dst: Path_, vault: Vault = None,
        update_links: Annotated[bool, Field(description="Rewrite [[wikilinks]] in other notes that point to this note.")] = True,
        confirm_public: Confirm = False,
    ) -> dict[str, Any]:
        """Rename/move a note and (by default) fix the wikilinks pointing at it, as ONE commit.

        Returns {path (new), moved_from, commit, sha, visibility, links_updated: [paths], links_skipped_uncommitted?}."""
        return await _guard(service.move_note(_caller(), vault, src, dst, update_links, confirm_public))

    @mcp.tool(name="obsidian_delete_note", annotations=DESTRUCTIVE)
    @limited("write")
    async def delete_note(
        path: Path_, vault: Vault = None,
        expected_sha: Annotated[str | None, Field(description="Optional: refuse if the note changed since this sha.")] = None,
    ) -> dict[str, Any]:
        """Delete a note and commit the deletion (recoverable from git history).

        Returns {path, deleted, commit}."""
        return await _guard(service.delete_note(_caller(), vault, path, expected_sha))

    return mcp


# the OAuth endpoints the MCP SDK serves (only when OAUTH_ENABLED): discovery documents, registration, authorize, token, revoke
OAUTH_PATHS = frozenset({"/authorize", "/token", "/register", "/revoke"})
OAUTH_PREFIX = "/.well-known/oauth-"


def _is_oauth_path(path: str) -> bool:
    return path in OAUTH_PATHS or path.startswith(OAUTH_PREFIX)


class _McpGate:
    """Route /mcp (and /mcp/) straight to the MCP app, ahead of the website's routing, after charging the
    caller's ADDRESS: a flood of garbage tokens must not reach the token lookup (a database query each).
    With OAuth on, the protocol endpoints (``/authorize``, ``/token``, ``/register``, ``/revoke`` and the
    ``/.well-known/oauth-*`` documents) go the same way and draw on the same per-address budget."""

    def __init__(self, app: ASGIApp, mcp_app: ASGIApp, limits: RateLimits | None = None, oauth: bool = False) -> None:
        self.app, self.mcp_app, self.oauth = app, mcp_app, oauth
        self.limits = limits or RateLimits.disabled()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self.oauth and scope["type"] == "http" and _is_oauth_path(scope["path"]):
            headers = dict(scope.get("headers") or [])
            peer = scope["client"][0] if scope.get("client") else None
            address = client_ip(peer, headers.get(b"x-forwarded-for", b"").decode("latin-1"), trusted=self.limits.trusted_proxies)
            if (wait := self.limits.mcp_ip.acquire(address)) > 0:
                retry = str(max(1, math.ceil(wait)))
                await JSONResponse({"error": "temporarily_unavailable"}, status_code=429, headers={"Retry-After": retry})(scope, receive, send)
                return
            await self.mcp_app(scope, receive, send)
            return
        if scope["type"] == "http" and scope["path"] in (MCP_PATH, MCP_PATH + "/"):
            headers = dict(scope.get("headers") or [])
            peer = scope["client"][0] if scope.get("client") else None
            address = client_ip(peer, headers.get(b"x-forwarded-for", b"").decode("latin-1"), trusted=self.limits.trusted_proxies)
            if (wait := self.limits.mcp_ip.acquire(address)) > 0:
                retry = str(max(1, math.ceil(wait)))
                response = JSONResponse({"detail": "Too Many Requests"}, status_code=429, headers={"Retry-After": retry})
                await response(scope, receive, send)
                return
            await self.mcp_app({**scope, "path": MCP_PATH, "raw_path": MCP_PATH.encode()}, receive, send)
            return
        await self.app(scope, receive, send)


def mount_mcp(app: FastAPI, state: AdminState, registry: VaultRegistry, limits: RateLimits | None = None) -> None:
    provider: ObsidianOAuthProvider | None = None
    if state.settings.oauth_enabled:
        provider = ObsidianOAuthProvider(settings=state.settings, tokens=state.tokens, factory=state.sessions, audit=state.audit)
    mcp = build_mcp(state.tokens, registry, state.audit, limits, auth=provider)
    mcp_app = mcp.http_app(
        path=MCP_PATH, json_response=True, stateless_http=True, host_origin_protection=True,
        allowed_hosts=list(state.settings.allowed_hosts), allowed_origins=list(state.settings.allowed_origins),
        max_request_body_size=MAX_MCP_BODY,
    )
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        async with inner(application), mcp_app.lifespan(mcp_app):
            yield

    app.router.lifespan_context = lifespan
    if provider is not None:
        # the consent page lives on the website's own app (it needs the console session), ahead of the website's catch-all routes
        templates = Jinja2Templates(directory=str(Path(__file__).resolve().parents[1] / "templates"))
        oauth_router = build_oauth_router(state, templates, provider)
        app.include_router(oauth_router)
        app.router.routes[:0] = [app.router.routes.pop() for _ in oauth_router.routes][::-1]
        log.info("OAuth is on: consent page at %s/oauth/consent, issuer %s", state.settings.oauth_consent_base, state.settings.base_url)
    app.add_middleware(_McpGate, mcp_app=mcp_app, limits=limits, oauth=provider is not None)
