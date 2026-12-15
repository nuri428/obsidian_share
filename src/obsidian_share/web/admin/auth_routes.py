"""Setup, login, logout and the account page."""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from obsidian_share.admin.auth import SessionInfo, normalise_username
from obsidian_share.admin.state import AdminState
from obsidian_share.core.security import PasswordPolicyError, constant_time_equal
from obsidian_share.web.admin.deps import (
    check_csrf,
    current_session,
    request_ip,
    require_session,
    require_session_even_if_password_must_change,
    session_cookie,
)
from obsidian_share.web.admin.pages import render

SETUP_THRESHOLD = 5
GENERIC_LOGIN_ERROR = "사용자명 또는 비밀번호가 올바르지 않거나, 시도가 너무 많습니다. 잠시 후 다시 시도하세요."


_NEXT = re.compile(r"^/oauth/consent\?request=[A-Za-z0-9_%-]{1,80}$")


def safe_next(value: str) -> str:
    """Where to go after logging in. Only the OAuth consent page qualifies: anything else (another site, another path)
    is ignored, so the login form cannot be used as an open redirect."""
    return value if _NEXT.match(value) else ""


def build_auth_router(state: AdminState, templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    def page(request: Request, name: str, session: SessionInfo | None = None, status_code: int = 200, **ctx: object) -> Response:
        return render(templates, state, request, name, session=session, status_code=status_code, **ctx)

    def set_cookie(response: Response, session_id: str) -> None:
        response.set_cookie(
            state.settings.session_cookie_name, session_id,
            max_age=12 * 3600, httponly=True, secure=state.settings.cookie_secure, samesite="lax", path="/",
        )

    # ---- landing --------------------------------------------------------------------------
    @router.get("/admin", include_in_schema=False)
    def landing(request: Request) -> Response:
        if current_session(request) is None:
            return RedirectResponse("/admin/setup" if state.setup_open() else "/admin/login", status_code=303)
        return RedirectResponse("/admin/", status_code=303)

    # ---- first-run setup ----------------------------------------------------------------------
    @router.get("/admin/setup", include_in_schema=False)
    def setup_form(request: Request) -> Response:
        if not state.setup_open():
            raise HTTPException(status_code=404)
        return page(request, "admin/setup.html", csrf_token=state.auth.login_csrf_token())

    @router.post("/admin/setup", include_in_schema=False)
    def setup_submit(
        request: Request,
        csrf_token: str = Form(""),
        setup_token: str = Form(""),
        username: str = Form(""),
        password: str = Form(""),
        confirm: str = Form(""),
    ) -> Response:
        if not state.setup_open():
            raise HTTPException(status_code=404)
        ip = request_ip(request)
        if not state.auth.verify_login_csrf(csrf_token):
            raise HTTPException(status_code=403, detail="보안 토큰이 올바르지 않습니다")

        def again(message: str, code: int) -> Response:
            return page(request, "admin/setup.html", status_code=code, csrf_token=state.auth.login_csrf_token(), error=message, username=username)

        key = f"setup|{ip}"
        if state.auth.throttled(key, SETUP_THRESHOLD):
            return again("시도가 너무 많습니다. 잠시 후 다시 시도하세요.", 429)
        expected = state.settings.setup_token
        if expected is None or not constant_time_equal(setup_token, expected.get_secret_value()):
            state.auth.register_failure(key, SETUP_THRESHOLD)
            state.audit.record("setup", "setup.token_rejected", ip=ip)
            return again("설정 토큰이 올바르지 않습니다.", 403)
        if password != confirm:
            return again("비밀번호와 확인 값이 일치하지 않습니다.", 400)
        try:
            user = state.auth.create_first_admin(username, password)
        except (PasswordPolicyError, ValueError) as exc:
            return again(str(exc), 400)
        if user is None:
            raise HTTPException(status_code=404)
        state.audit.record(user.username, "setup.admin_created", target=user.username, ip=ip)
        return RedirectResponse("/admin/login", status_code=303)

    # ---- login / logout ---------------------------------------------------------------------------
    @router.get("/admin/login", include_in_schema=False)
    def login_form(request: Request) -> Response:
        after = safe_next(request.query_params.get("next", ""))
        if current_session(request) is not None:
            return RedirectResponse(after or "/admin/", status_code=303)
        return page(request, "admin/login.html", csrf_token=state.auth.login_csrf_token(), next=after)

    @router.post("/admin/login", include_in_schema=False)
    def login_submit(
        request: Request,
        csrf_token: str = Form(""),
        username: str = Form(""),
        password: str = Form(""),
        next: str = Form(""),
    ) -> Response:
        after = safe_next(next)
        if not state.auth.verify_login_csrf(csrf_token):
            raise HTTPException(status_code=403, detail="보안 토큰이 올바르지 않습니다. 페이지를 새로 고친 뒤 다시 시도하세요")
        ip = request_ip(request)
        was_locked = state.auth.login_locked(username, ip)
        outcome = state.auth.login(username, password, ip=ip, user_agent=request.headers.get("user-agent"))
        if outcome.reason == "busy":
            return page(request, "admin/login.html", status_code=429, csrf_token=state.auth.login_csrf_token(), error="요청이 몰려 있습니다. 잠시 후 다시 시도하세요.")
        # never log what was typed in the username box (people paste passwords there); attempts made
        # during a lock are not recorded at all, so an attacker cannot flood the audit log
        actor = state.auth.canonical_username(username) or "unknown"
        if not outcome.ok or outcome.session_id is None:
            if not was_locked:
                state.audit.record(actor, "auth.login_failed", ip=ip)
            return page(
                request, "admin/login.html", status_code=401,
                csrf_token=state.auth.login_csrf_token(), error=GENERIC_LOGIN_ERROR, username=normalise_username(username)[:64], next=after,
            )
        state.audit.record(actor, "auth.login", ip=ip)
        response = RedirectResponse(after or "/admin/", status_code=303)
        set_cookie(response, outcome.session_id)
        return response

    @router.post("/admin/logout", include_in_schema=False)
    def logout(request: Request, session: SessionInfo = Depends(require_session_even_if_password_must_change), csrf_token: str = Form("")) -> Response:
        check_csrf(session, csrf_token)
        state.auth.logout(session_cookie(request))
        state.audit.record(session.username, "auth.logout", ip=request_ip(request))
        response = RedirectResponse("/admin/login", status_code=303)
        response.delete_cookie(
            state.settings.session_cookie_name, path="/",
            secure=state.settings.cookie_secure, httponly=True, samesite="lax",
        )
        return response

    # ---- account ----------------------------------------------------------------------------------
    @router.get("/admin/account", include_in_schema=False)
    def account(
        request: Request, session: SessionInfo = Depends(require_session_even_if_password_must_change), changed: int = 0
    ) -> Response:
        return page(request, "admin/account.html", session, changed=bool(changed), must=session.must_change_password)

    @router.post("/admin/account/password", include_in_schema=False)
    def change_password(
        request: Request,
        session: SessionInfo = Depends(require_session_even_if_password_must_change),
        csrf_token: str = Form(""),
        current: str = Form(""),
        new: str = Form(""),
        confirm: str = Form(""),
    ) -> Response:
        check_csrf(session, csrf_token)

        def again(message: str) -> Response:
            return page(request, "admin/account.html", session, status_code=400, error=message, must=session.must_change_password)

        if new != confirm:
            return again("새 비밀번호와 확인 값이 일치하지 않습니다.")
        try:
            state.auth.change_password(session.user_id, current, new, keep_session=session_cookie(request))
        except PasswordPolicyError as exc:
            return again(str(exc))
        except ValueError as exc:
            return again(str(exc))
        state.audit.record(session.username, "auth.password_changed", ip=request_ip(request))
        return RedirectResponse("/admin/account?changed=1", status_code=303)

    @router.post("/admin/account/logout-others", include_in_schema=False)
    def logout_others(request: Request, session: SessionInfo = Depends(require_session), csrf_token: str = Form("")) -> Response:
        check_csrf(session, csrf_token)
        state.auth.revoke_user_sessions(session.user_id, keep=session_cookie(request))
        state.audit.record(session.username, "auth.logout_others", ip=request_ip(request))
        return RedirectResponse("/admin/account?notice=others_logged_out", status_code=303)

    return router
