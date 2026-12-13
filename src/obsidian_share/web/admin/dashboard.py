"""The admin landing page: vault health at a glance and the most recent audit entries."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from obsidian_share.admin.state import AdminState
from obsidian_share.web.admin.deps import current_session
from obsidian_share.web.admin.pages import render


def build_dashboard_router(state: AdminState, templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    @router.get("/admin/", include_in_schema=False)
    def dashboard(request: Request) -> Response:
        session = current_session(request)
        if session is None:
            return RedirectResponse("/admin/setup" if state.setup_open() else "/admin/login", status_code=303)
        if session.must_change_password:
            return RedirectResponse("/admin/account?must=1", status_code=303)
        registry = state.registry
        vaults = registry.status() if registry else []
        failures = registry.failures() if registry else {}
        recent = state.audit.recent(10) if session.role == "admin" else []
        return render(
            templates, state, request, "admin/dashboard.html",
            session=session, vaults=vaults, failures=failures, recent=recent, now=datetime.now(UTC),
        )

    return router
