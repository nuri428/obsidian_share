"""User administration (administrators only)."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from obsidian_share.admin.auth import SessionInfo
from obsidian_share.admin.state import AdminState
from obsidian_share.admin.users import ROLES, UserError
from obsidian_share.core.security import PasswordPolicyError
from obsidian_share.web.admin.deps import check_csrf, request_ip, require_roles
from obsidian_share.web.admin.pages import render
from obsidian_share.web.admin.vault_routes import read_form

ADMIN_ONLY = require_roles("admin")
BAD_INPUT = (UserError, PasswordPolicyError, ValueError)


def build_user_router(state: AdminState, templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()
    users = state.users

    def page(request: Request, session: SessionInfo, *, status: int = 200, errors: list[str] | None = None, values: dict[str, str] | None = None) -> Response:
        return render(
            templates, state, request, "admin/users.html", session=session, status_code=status,
            users=users.list(), roles=ROLES, errors=errors or [], v=values or {},
        )

    def target_of(user_id: str):  # type: ignore[no-untyped-def]
        user = users.get(user_id)
        if user is None:
            raise HTTPException(status_code=404)
        return user

    @router.get("/admin/users", include_in_schema=False)
    def user_list(request: Request, session: SessionInfo = Depends(ADMIN_ONLY)) -> Response:
        return page(request, session)

    @router.post("/admin/users", include_in_schema=False)
    async def user_create(request: Request, session: SessionInfo = Depends(ADMIN_ONLY)) -> Response:
        form = await read_form(request)
        check_csrf(session, form.get("csrf_token", ""))
        username, role = form.get("username", ""), form.get("role", "")
        try:
            created = await asyncio.to_thread(users.create, username, role, form.get("password", ""))
        except BAD_INPUT as exc:
            return page(request, session, status=400, errors=[str(exc)], values={"username": username, "role": role})
        await state.audit.arecord(session.username, "user.created", target=created.username, detail={"role": created.role}, ip=request_ip(request))
        return RedirectResponse("/admin/users?notice=user_created", status_code=303)

    async def act(request: Request, session: SessionInfo, user_id: str, action: str, notice: str, run) -> Response:  # type: ignore[no-untyped-def]
        form = await read_form(request)
        check_csrf(session, form.get("csrf_token", ""))
        target = target_of(user_id)
        try:
            await asyncio.to_thread(run, target, form)
        except BAD_INPUT as exc:
            return page(request, session, status=400, errors=[str(exc)])
        await state.audit.arecord(session.username, action, target=target.username, ip=request_ip(request))
        return RedirectResponse(f"/admin/users?notice={notice}", status_code=303)

    @router.post("/admin/users/{user_id}/role", include_in_schema=False)
    async def user_role(user_id: str, request: Request, session: SessionInfo = Depends(ADMIN_ONLY)) -> Response:
        return await act(
            request, session, user_id, "user.role_changed", "role_changed",
            lambda target, form: users.set_role(target.id, form.get("role", ""), actor_id=session.user_id),
        )

    @router.post("/admin/users/{user_id}/active", include_in_schema=False)
    async def user_active(user_id: str, request: Request, session: SessionInfo = Depends(ADMIN_ONLY)) -> Response:
        form = await read_form(request)
        activate = form.get("active") == "1"
        return await act(
            request, session, user_id, "user.activated" if activate else "user.deactivated",
            "user_activated" if activate else "user_deactivated",
            lambda target, _form: users.set_active(target.id, activate, actor_id=session.user_id),
        )

    @router.post("/admin/users/{user_id}/password", include_in_schema=False)
    async def user_password(user_id: str, request: Request, session: SessionInfo = Depends(ADMIN_ONLY)) -> Response:
        return await act(
            request, session, user_id, "user.password_reset", "password_reset",
            lambda target, form: users.reset_password(target.id, form.get("password", ""), actor_id=session.user_id),
        )

    @router.post("/admin/users/{user_id}/delete", include_in_schema=False)
    async def user_delete(user_id: str, request: Request, session: SessionInfo = Depends(ADMIN_ONLY)) -> Response:
        def run(target, form):  # type: ignore[no-untyped-def]
            if form.get("confirm_username", "") != target.username:
                raise UserError("확인을 위해 삭제할 사용자명을 정확히 입력해야 합니다")
            users.delete(target.id, actor_id=session.user_id)

        return await act(request, session, user_id, "user.deleted", "user_deleted", run)

    return router
