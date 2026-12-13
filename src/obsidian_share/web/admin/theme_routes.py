"""Site theme and branding."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from obsidian_share.admin.auth import SessionInfo
from obsidian_share.admin.forms import FormError, parse_theme
from obsidian_share.admin.state import AdminState
from obsidian_share.web.admin.deps import check_csrf, request_ip, require_roles
from obsidian_share.web.admin.pages import render
from obsidian_share.web.admin.vault_routes import read_form
from obsidian_share.web.site import THEME_PRESETS


def build_theme_router(state: AdminState, templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()
    allowed = require_roles("admin", "operator")

    def page(request: Request, session: SessionInfo, *, values: Mapping[str, object], errors: list[str] | None = None, status: int = 200) -> Response:
        return render(templates, state, request, "admin/theme.html", session=session, status_code=status,
                      v=values, errors=errors or [], presets=THEME_PRESETS, is_admin=session.role == "admin")

    @router.get("/admin/theme", include_in_schema=False)
    def theme_form(request: Request, session: SessionInfo = Depends(allowed)) -> Response:
        site = state.site_store.get()
        values = {
            "site_title": site.site_title, "preset": site.preset, "accent_color": site.accent_color,
            "default_mode": site.default_mode, "footer_text": site.footer_text, "logo_url": site.logo_url,
            "multi_vault": state.site_store.multi_vault(),
        }
        return page(request, session, values=values)

    @router.post("/admin/theme", include_in_schema=False)
    async def theme_save(request: Request, session: SessionInfo = Depends(allowed)) -> Response:
        form = await read_form(request)
        check_csrf(session, form.get("csrf_token", ""))
        try:
            theme = parse_theme(form, allow_multi_vault=session.role == "admin")
        except FormError as exc:
            values = {k: v for k, v in form.items() if k != "csrf_token"} | {"multi_vault": form.get("multi_vault") == "on"}
            return page(request, session, values=values, errors=exc.errors, status=400)
        changed = await asyncio.to_thread(state.site_store.update, theme)
        await state.audit.arecord(session.username, "site.theme_updated", detail={"fields": changed}, ip=request_ip(request))
        return RedirectResponse("/admin/theme?notice=theme_saved", status_code=303)

    return router
