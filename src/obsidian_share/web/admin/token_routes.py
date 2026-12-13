"""MCP access tokens: issue (shown once), list and revoke."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from obsidian_share.admin.auth import SessionInfo
from obsidian_share.admin.state import AdminState
from obsidian_share.admin.tokens import MAX_EXPIRY_DAYS, VALID_SCOPES, TokenError, TokenView
from obsidian_share.web.admin.deps import check_csrf, request_ip, require_roles
from obsidian_share.web.admin.pages import render

ANY_ROLE = require_roles("admin", "operator")
DEFAULT_EXPIRY_DAYS = "90"


def _expiry(raw: str) -> int | None:
    raw = raw.strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        raise TokenError("만료일은 숫자(일)로 입력하세요. 비워 두면 만료되지 않습니다") from None


def build_token_router(state: AdminState, templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()
    tokens = state.tokens

    def visible(session: SessionInfo) -> list[TokenView]:
        return tokens.list_tokens(None if session.role == "admin" else session.user_id)

    def page(
        request: Request, session: SessionInfo, *, status: int = 200, errors: list[str] | None = None,
        created: tuple[str, TokenView] | None = None, values: dict[str, object] | None = None,
    ) -> Response:
        return render(
            templates, state, request, "admin/tokens.html", session=session, status_code=status,
            tokens=visible(session), vault_slugs=tokens.vault_slugs(),
            scopes=VALID_SCOPES if session.role == "admin" else ("read",),
            errors=errors or [], created=created, mcp_url=f"{state.settings.base_url}/mcp",
            v=values or {"expires_in_days": DEFAULT_EXPIRY_DAYS, "scopes": ["read"], "vaults": []},
            max_days=MAX_EXPIRY_DAYS,
        )

    @router.get("/admin/tokens", include_in_schema=False)
    def token_list(request: Request, session: SessionInfo = Depends(ANY_ROLE)) -> Response:
        return page(request, session)

    @router.post("/admin/tokens", include_in_schema=False)
    async def token_create(request: Request, session: SessionInfo = Depends(ANY_ROLE)) -> Response:
        form = await request.form()
        check_csrf(session, str(form.get("csrf_token", "")))
        name = str(form.get("name", ""))
        scopes = [v for v in form.getlist("scopes") if isinstance(v, str)]
        vaults = [v for v in form.getlist("vaults") if isinstance(v, str)]
        days_raw = str(form.get("expires_in_days", ""))
        values = {"name": name, "scopes": scopes, "vaults": vaults, "expires_in_days": days_raw}
        try:
            plain, view = await asyncio.to_thread(
                lambda: tokens.create(session.user_id, name=name, scopes=scopes, vault_slugs=vaults, expires_in_days=_expiry(days_raw))
            )
        except TokenError as exc:
            return page(request, session, status=400, errors=[str(exc)], values=values)
        await state.audit.arecord(
            session.username, "token.created", target=view.name, ip=request_ip(request),
            detail={"prefix": view.prefix, "scopes": list(view.scopes), "vaults": list(view.vaults), "expires": bool(view.expires_at)},
        )
        return page(request, session, created=(plain, view))

    @router.post("/admin/tokens/{token_id}/revoke", include_in_schema=False)
    async def token_revoke(token_id: str, request: Request, session: SessionInfo = Depends(ANY_ROLE)) -> Response:
        form = await request.form()
        check_csrf(session, str(form.get("csrf_token", "")))
        known = {t.id: t for t in visible(session)}
        if token_id not in known or not tokens.revoke(token_id, by_user_id=session.user_id, is_admin=session.role == "admin"):
            raise HTTPException(status_code=404)
        await state.audit.arecord(session.username, "token.revoked", target=known[token_id].name, detail={"prefix": known[token_id].prefix}, ip=request_ip(request))
        return RedirectResponse("/admin/tokens?notice=token_revoked", status_code=303)

    return router
