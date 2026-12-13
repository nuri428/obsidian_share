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
    ("/admin/vaults", "볼트", ("admin", "operator")),
    ("/admin/theme", "테마", ("admin", "operator")),
    ("/admin/account", "내 계정", ("admin", "operator")),
)

# Flash messages are chosen by a whitelisted code in the query string, never echoed text.
NOTICES = {
    "created": "볼트를 만들었습니다",
    "rules_saved": "공개 규칙을 저장하고 공개 사이트에 즉시 반영했습니다",
    "sync_saved": "동기화 설정을 저장하고 적용했습니다",
    "source_saved": "소스 설정을 저장했습니다",
    "enabled": "볼트를 활성화했습니다",
    "disabled": "볼트를 비활성화했습니다 (공개 사이트에서 숨겨지고 동기화가 멈춥니다)",
    "default_set": "기본 볼트로 지정했습니다",
    "kicked": "동기화를 요청했습니다",
    "synced": "동기화를 실행했습니다",
    "read_only": "읽기 전용 볼트라서 동기화할 수 없습니다",
    "deleted": "볼트를 삭제했습니다 (디스크의 노트 파일은 그대로 남아 있습니다)",
    "theme_saved": "테마를 저장했습니다",
}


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
        "notice": NOTICES.get(request.query_params.get("notice", "")),
    }
    return templates.TemplateResponse(request, name, {**base, **context}, status_code=status_code)
