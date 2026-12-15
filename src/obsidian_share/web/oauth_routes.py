"""The OAuth consent page: where a logged-in console user decides what an MCP client (ChatGPT) may do.

It is reached by the browser after the SDK's ``/authorize`` endpoint parked the request (``ObsidianOAuthProvider.authorize``).
Only the request id travels in the URL; the client, redirect URI, PKCE challenge and scopes stay on the server, so the form
cannot be used to change what is being approved. Same protections as the rest of the console: a session, the CSRF token,
and the origin check (``origin_guard``).
"""

from __future__ import annotations

from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from obsidian_share.admin.auth import SessionInfo
from obsidian_share.admin.state import AdminState
from obsidian_share.mcp.oauth import GRANTABLE_SCOPES, ConsentError, ObsidianOAuthProvider
from obsidian_share.web.admin.deps import check_csrf, current_session, origin_guard, require_roles
from obsidian_share.web.admin.pages import render

ANY_ROLE = require_roles("admin", "operator")
CONSENT_PATH = "/oauth/consent"


def consent_next(request_id: str) -> str:
    return f"{CONSENT_PATH}?request={quote(request_id, safe='')}"


def build_oauth_router(state: AdminState, templates: Jinja2Templates, provider: ObsidianOAuthProvider) -> APIRouter:
    router = APIRouter(dependencies=[Depends(origin_guard)])

    def page(request: Request, session: SessionInfo, request_id: str, *, error: str | None = None, status: int = 200) -> Response:
        pending = provider.pending(request_id)
        if pending is None:
            return render(
                templates, state, request, "admin/oauth_consent.html", session=session, status_code=410, expired=True, error=error,
            )
        return render(
            templates, state, request, "admin/oauth_consent.html", session=session, status_code=status, expired=False,
            request_id=request_id, client_name=pending.client_name,
            redirect_host=urlsplit(str(pending.params.redirect_uri)).hostname or "",
            scopes=[s for s in GRANTABLE_SCOPES if s in pending.requested], can_write=session.role == "admin",
            vault_slugs=state.tokens.vault_slugs(), error=error,
        )

    @router.get(CONSENT_PATH, include_in_schema=False)
    def consent_form(request: Request) -> Response:
        request_id = request.query_params.get("request", "")
        session = current_session(request)
        if session is None:
            return RedirectResponse(f"/admin/login?next={quote(consent_next(request_id), safe='')}", status_code=303)
        if session.must_change_password:
            return RedirectResponse("/admin/account?must=1", status_code=303)
        if session.role not in ("admin", "operator"):
            return page(request, session, request_id, error="이 계정은 클라이언트를 승인할 권한이 없습니다", status=403)
        return page(request, session, request_id)

    @router.post(CONSENT_PATH, include_in_schema=False)
    async def consent_submit(request: Request, session: SessionInfo = Depends(ANY_ROLE)) -> Response:
        form = await request.form()
        check_csrf(session, str(form.get("csrf_token", "")))
        request_id = str(form.get("request_id", ""))
        try:
            if form.get("decision") == "approve":
                url = provider.approve(
                    request_id, user_id=session.user_id, username=session.username,
                    scopes=[str(v) for v in form.getlist("scopes")], vault_slugs=[str(v) for v in form.getlist("vaults")],
                )
            else:
                url = provider.deny(request_id, username=session.username)
        except ConsentError as exc:
            return page(request, session, request_id, error=str(exc), status=400)
        return RedirectResponse(url, status_code=303)

    return router
