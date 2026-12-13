"""Template plumbing shared by the admin routes."""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.responses import Response
from fastapi.templating import Jinja2Templates

from obsidian_share.admin.auth import SessionInfo
from obsidian_share.admin.state import AdminState

NAV = (
    ("/admin/", "대시보드", ("admin", "operator")),
    ("/admin/account", "내 계정", ("admin", "operator")),
)


def nav_for(session: SessionInfo | None) -> list[tuple[str, str]]:
    if session is None:
        return []
    return [(href, label) for href, label, roles in NAV if session.role in roles]


def render(
    templates: Jinja2Templates,
    state: AdminState,
    request: Request,
    name: str,
    *,
    session: SessionInfo | None = None,
    status_code: int = 200,
    **context: Any,
) -> Response:
    base = {
        "site": state.site(),
        "prefix": "",
        "session": session,
        "nav": nav_for(session),
        "csrf_token": session.csrf_token if session else context.pop("csrf_token", ""),
    }
    return templates.TemplateResponse(request, name, {**base, **context}, status_code=status_code)
