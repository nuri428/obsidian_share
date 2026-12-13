"""Admin console routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.templating import Jinja2Templates

from obsidian_share.admin.state import AdminState
from obsidian_share.web.admin.audit_routes import build_audit_router
from obsidian_share.web.admin.auth_routes import build_auth_router
from obsidian_share.web.admin.dashboard import build_dashboard_router
from obsidian_share.web.admin.deps import origin_guard
from obsidian_share.web.admin.theme_routes import build_theme_router
from obsidian_share.web.admin.token_routes import build_token_router
from obsidian_share.web.admin.user_routes import build_user_router
from obsidian_share.web.admin.vault_routes import build_vault_router


def build_admin_router(state: AdminState, templates: Jinja2Templates) -> APIRouter:
    router = APIRouter(dependencies=[Depends(origin_guard)])
    router.include_router(build_auth_router(state, templates))
    router.include_router(build_dashboard_router(state, templates))
    if state.registry is not None:
        router.include_router(build_vault_router(state, templates))
    router.include_router(build_theme_router(state, templates))
    router.include_router(build_user_router(state, templates))
    router.include_router(build_token_router(state, templates))
    router.include_router(build_audit_router(state, templates))
    return router
