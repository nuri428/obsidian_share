"""Read-only audit log viewer (administrators only)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from fastapi.templating import Jinja2Templates

from obsidian_share.admin.auth import SessionInfo
from obsidian_share.admin.state import AdminState
from obsidian_share.web.admin.deps import require_roles
from obsidian_share.web.admin.pages import render

PER_PAGE = 50
ADMIN_ONLY = require_roles("admin")


def _page_number(raw: str) -> int:
    try:
        return int(raw)
    except ValueError:
        return 1


def build_audit_router(state: AdminState, templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    @router.get("/admin/audit", include_in_schema=False)
    def audit_page(
        request: Request, session: SessionInfo = Depends(ADMIN_ONLY), page: str = "1", action: str = ""
    ) -> Response:
        rows, shown, pages = state.audit.search(page=_page_number(page), per_page=PER_PAGE, action_prefix=action)
        return render(
            templates, state, request, "admin/audit.html", session=session,
            rows=rows, page=shown, pages=pages, action=action.strip()[:64],
        )

    return router
