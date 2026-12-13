"""Request helpers for the admin console: state, client address, session, origin and CSRF checks."""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request

from obsidian_share.admin.auth import SessionInfo
from obsidian_share.admin.state import AdminState
from obsidian_share.core.security import constant_time_equal
from obsidian_share.web.admin.clientip import client_ip

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
MAX_USER_AGENT = 256


class LoginRequired(Exception):
    """Raised by dependencies; the app turns it into a redirect to the login page."""


class PasswordChangeRequired(Exception):
    """The account has an admin-set temporary password; only the account page and logout are open."""


def admin_state(request: Request) -> AdminState:
    state: AdminState = request.app.state.admin
    return state


def request_ip(request: Request) -> str:
    state = admin_state(request)
    peer = request.client.host if request.client else None
    return client_ip(peer, request.headers.get("x-forwarded-for"), trusted=state.trusted_proxies)


def session_cookie(request: Request) -> str:
    state = admin_state(request)
    return request.cookies.get(state.settings.session_cookie_name, "")


def current_session(request: Request) -> SessionInfo | None:
    cookie = session_cookie(request)
    return admin_state(request).auth.resolve_session(cookie) if cookie else None


def require_session_even_if_password_must_change(request: Request) -> SessionInfo:
    session = current_session(request)
    if session is None:
        raise LoginRequired
    return session


def require_session(request: Request) -> SessionInfo:
    session = require_session_even_if_password_must_change(request)
    if session.must_change_password:
        raise PasswordChangeRequired
    return session


def require_roles(*roles: str) -> Callable[[SessionInfo], SessionInfo]:
    def check(session: SessionInfo = Depends(require_session)) -> SessionInfo:
        if session.role not in roles:
            raise HTTPException(status_code=403, detail="이 작업을 할 권한이 없습니다")
        return session

    return check


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


async def origin_guard(request: Request) -> None:
    """Defence in depth on top of SameSite=Lax and CSRF tokens: a state-changing request must
    come from our own origin. A missing Origin AND Referer is refused (browsers always send one)."""
    if request.method in SAFE_METHODS:
        return
    settings = admin_state(request).settings
    allowed = settings.allowed_origins
    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    if origin is not None:
        good = origin in allowed
    elif referer is not None:
        good = any(referer == each or referer.startswith(each + "/") for each in allowed)
    else:
        good = False
    if not good:
        raise HTTPException(
            status_code=403,
            detail=f"요청의 출처가 올바르지 않습니다 (접속한 주소: {origin or referer or '알 수 없음'}, 허용된 주소: {allowed[0]}). 접속 주소와 BASE_URL이 같아야 합니다.",
        )


def check_csrf(session: SessionInfo, token: str) -> None:
    if not token or not constant_time_equal(token, session.csrf_token):
        raise HTTPException(status_code=403, detail="보안 토큰이 올바르지 않습니다. 페이지를 새로 고친 뒤 다시 시도하세요")
