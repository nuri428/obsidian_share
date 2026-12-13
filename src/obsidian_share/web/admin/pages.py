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
    ("/admin/tokens", "MCP 토큰", ("admin", "operator")),
    ("/admin/users", "사용자", ("admin",)),
    ("/admin/audit", "감사 로그", ("admin",)),
    ("/admin/account", "내 계정", ("admin", "operator")),
)

# Flash messages are chosen by a whitelisted code in the query string, never echoed text.
NOTICES = {
    "created": "볼트를 만들었습니다",
    "created_scaffolded": "볼트를 만들고 LLM 위키 시작 템플릿(index, log, SCHEMA, raw)을 커밋했습니다. SCHEMA.md를 에이전트에게 먼저 읽히세요",
    "created_scaffold_skipped_not_empty": "볼트를 만들었습니다. 이미 노트가 있는 볼트라서 시작 템플릿은 만들지 않았습니다 (기존 내용을 덮어쓰지 않기 위해서)",
    "created_scaffold_skipped_read_only": "볼트를 만들었습니다. 서버가 수정할 수 없는 볼트(읽기 전용)라서 시작 템플릿은 만들지 못했습니다",
    "created_scaffold_skipped_remote_unknown": "볼트를 만들었습니다. 원격 저장소에 연결하지 못해 이력이 있는지 확인할 수 없어서 시작 템플릿은 만들지 않았습니다 (이력이 있는 저장소와 무관한 첫 커밋을 만들지 않기 위해서). 연결을 고친 뒤 다시 시도하세요",
    "created_scaffold_failed": "볼트를 만들었지만 시작 템플릿을 쓰지 못했습니다. 서버 로그를 확인하세요",
    "rules_saved": "공개 규칙을 저장하고 공개 사이트에 즉시 반영했습니다",
    "sync_saved": "동기화 설정을 저장하고 적용했습니다",
    "source_saved": "소스 설정을 저장했습니다",
    "enabled": "볼트를 활성화했습니다",
    "disabled": "볼트를 비활성화했습니다 (공개 사이트에서 숨겨지고 동기화가 멈춥니다)",
    "default_set": "기본 볼트로 지정했습니다",
    "kicked": "동기화를 요청했습니다",
    "synced": "동기화를 실행했습니다",
    "read_only": "읽기 전용 볼트라서 동기화할 수 없습니다",
    "reloaded": "볼트를 다시 불러왔습니다",
    "reload_failed": "볼트를 아직 불러오지 못했습니다. 아래 사유를 해결한 뒤 다시 시도하세요",
    "deleted": "볼트를 삭제했습니다 (디스크의 노트 파일은 그대로 남아 있습니다)",
    "theme_saved": "테마를 저장했습니다",
    "user_created": "사용자를 만들었습니다. 첫 로그인 때 비밀번호를 바꾸게 됩니다",
    "role_changed": "역할을 바꾸고 해당 사용자의 세션을 모두 종료했습니다",
    "user_activated": "사용자를 활성화했습니다",
    "user_deactivated": "사용자를 비활성화하고 세션을 종료했습니다 (이 사용자의 토큰도 즉시 무효입니다)",
    "password_reset": "임시 비밀번호를 설정했습니다. 해당 사용자는 다음 로그인 때 바꿔야 합니다",
    "user_deleted": "사용자와 그 토큰을 삭제했습니다",
    "token_revoked": "토큰을 폐기했습니다",
    "others_logged_out": "다른 기기의 세션을 모두 종료했습니다",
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
