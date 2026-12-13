"""Inspect an existing repository before the server adopts it (and before every sync).

Adopting means running git on a repo whose ``.git/config`` the server did not write.

* Keys the runner overrides per command (hooks, fsmonitor, sshCommand, askpass, credential
  helpers, signature checks…) only produce a *warning*.
* Everything that cannot be pre-empted from the command line BLOCKS: config includes, URL
  rewrites, relocated work trees, keys whose NAME is attacker-chosen and which make git run a
  program (``filter.<x>.clean`` …), URL-scoped ``http.*`` settings that outrank ``-c``
  (proxies would see the access token), a different ``pushurl``, alternates.

The EFFECTIVE configuration is read (``git config --list`` without ``--local``), so
``.git/config.worktree`` and expanded ``include`` files are covered. Reading it executes nothing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from obsidian_share.sync.gitcmd import GitError, GitRunner, redact

_TRUE = frozenset({"true", "yes", "on", "1"})
_MAX_ATTRIBUTES_BYTES = 100_000

# Config keys whose NAME is chosen by the repo owner and that make git run a program:
# `git add` runs filter.<any>.clean for files matched by .gitattributes, a merge/rebase runs
# merge.<any>.driver, `git diff` runs diff.<any>.textconv, remote.<any>.vcs/uploadpack name
# programs outright. Since the name is arbitrary they cannot be pre-empted with `-c`.
_EXEC_KEY = re.compile(
    r"filter\..+\.(clean|smudge|process)"
    r"|merge\..+\.(driver|recursivedriver)"
    r"|diff\..+\.(textconv|command)"
    r"|remote\..+\.(vcs|uploadpack|receivepack)"
)
_BLOCK_KEYS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"include\..*|includeif\..*"), "설정 include 지시문({key})은 무력화할 수 없습니다"),
    (re.compile(r"url\..+\.(insteadof|pushinsteadof)"), "URL 재작성 규칙({key})이 원격 주소를 몰래 바꿀 수 있습니다"),
    (re.compile(r"extensions\.worktreeconfig"), "{key}: git이 worktree별 설정 파일을 추가로 읽게 합니다"),
    (re.compile(r"core\.worktree"), "{key}: 작업 트리의 위치를 바꿉니다"),
    (re.compile(r"core\.(alternaterefscommand|gitproxy)"), "{key}: git이 외부 프로그램을 실행하게 합니다"),
    (_EXEC_KEY, "{key}: git이 외부 프로그램을 실행하게 하며 무력화할 수 없습니다"),
    (
        re.compile(r"https?\..+"),
        (
            "{key}: http 설정(특히 URL 범위 설정)은 서버의 보호 설정보다 우선하여 "
            "자격증명을 가로채거나 다른 곳으로 보낼 수 있습니다"
        ),
    ),
    (re.compile(r"remote\..+\.(proxy|proxyauthmethod)"), "{key}: 접근 토큰을 보게 될 프록시로 원격을 연결합니다"),
    (re.compile(r"remote\..+\.pushurl"), "{key}: push 대상 주소를 바꿉니다"),
)
_WARN_EXACT = {
    "core.fsmonitor": "status마다 프로그램을 실행합니다. 서버가 덮어씁니다",
    "core.sshcommand": "ssh 명령을 바꿉니다. 서버가 덮어씁니다",
    "core.hookspath": "훅 디렉터리를 바꿉니다. 서버가 덮어씁니다",
    "core.askpass": "사용자 지정 비밀번호 입력 프로그램입니다. 서버가 덮어씁니다",
    "core.autocrlf": "줄바꿈 변환이 파일 내용을 바꿀 수 있습니다. 덮어쓰지 않습니다",
    "commit.gpgsign": "커밋 서명 설정입니다. 서버가 덮어씁니다",
    "tag.gpgsign": "태그 서명 설정입니다. 서버가 덮어씁니다",
    "merge.verifysignatures": "서명 검증 설정입니다. 서버가 덮어씁니다",
    "diff.external": "외부 diff 프로그램입니다. 서버는 외부 diff를 쓰지 않습니다",
}
_WARN_PREFIX = (
    ("credential.", "자격증명 헬퍼가 설정되어 있습니다. 서버가 덮어씁니다"),
    ("gpg.", "gpg 프로그램이 설정되어 있습니다. 서버가 덮어씁니다"),
    ("filter.", "필터 설정입니다 (예: Git LFS). 파일이 포인터 파일일 수 있습니다"),
)


@dataclass(frozen=True)
class ConfigReport:
    blocking: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    remote_url: str | None = None


@dataclass(frozen=True)
class AdoptionReport:
    blocking: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    remote_url: str | None = None
    branch: str | None = None

    @property
    def ok(self) -> bool:
        return not self.blocking


def _config_entries(runner: GitRunner, path: Path) -> list[tuple[str, str]]:
    result = runner.run(
        path, "config", "--list", "-z", raw=True, git_dir=path / ".git", check=False
    )
    if result.returncode != 0:
        raise GitError("저장소 설정을 읽을 수 없습니다")
    entries: list[tuple[str, str]] = []
    for chunk in result.stdout.split("\0"):
        if chunk:
            key, _, value = chunk.partition("\n")
            entries.append((key.lower(), value))
    return entries


def _classify(
    entries: list[tuple[str, str]], expected_remote: str | None, remote: str
) -> tuple[list[str], list[str], str | None]:
    blocking: list[str] = []
    warnings: list[str] = []
    remote_url: str | None = None
    for key, value in entries:
        reason = next((msg for pattern, msg in _BLOCK_KEYS if pattern.fullmatch(key)), None)
        if reason is not None:
            blocking.append(reason.format(key=key))
        elif key == "core.bare" and value.strip().lower() in _TRUE:
            blocking.append("core.bare=true: 작업 트리가 아닙니다")
        elif key == f"remote.{remote.lower()}.url":
            remote_url = value
        elif key in _WARN_EXACT:
            warnings.append(f"{key} 설정이 있습니다 ({_WARN_EXACT[key]})")
        else:
            for prefix, why in _WARN_PREFIX:
                if key.startswith(prefix):
                    warnings.append(f"{key} 설정이 있습니다 ({why})")
                    break
    if expected_remote is not None and remote_url != expected_remote:
        blocking.append("원격 URL이 설정된 값과 다릅니다")
    return blocking, warnings, remote_url


def _filesystem_blockers(path: Path) -> list[str]:
    alternates = path / ".git" / "objects" / "info" / "alternates"
    if alternates.exists():
        return ["objects/info/alternates가 다른 저장소의 객체를 빌려 씁니다"]
    return []


def config_report(
    runner: GitRunner, path: Path, *, expected_remote: str | None = None, remote: str = "origin"
) -> ConfigReport:
    """Everything about the repo's configuration that matters before running git in it. Called
    before every sync operation, so a config edited after adoption is caught too."""
    try:
        entries = _config_entries(runner, path)
    except GitError as exc:
        return ConfigReport(blocking=(exc.public_message,))
    blocking, warnings, remote_url = _classify(entries, expected_remote, remote)
    blocking += _filesystem_blockers(path)
    return ConfigReport(
        tuple(blocking), tuple(warnings), redact(remote_url) if remote_url else None
    )


def config_blockers(
    runner: GitRunner, path: Path, expected_remote: str | None = None, remote: str = "origin"
) -> list[str]:
    return list(config_report(runner, path, expected_remote=expected_remote, remote=remote).blocking)


def _filesystem_warnings(path: Path) -> list[str]:
    warnings: list[str] = []
    hooks = path / ".git" / "hooks"
    if hooks.is_dir():
        active = sorted(p.name for p in hooks.iterdir() if p.is_file() and not p.name.endswith(".sample"))
        warnings += [f"훅 {name} 이(가) 있습니다 (서버는 훅을 끄고 git을 실행합니다)" for name in active]
    if (path / ".gitmodules").is_file():
        warnings.append("서브모듈이 있으며 동기화되지 않습니다")
    attributes = path / ".gitattributes"
    try:
        if attributes.is_file() and not attributes.is_symlink():
            text = attributes.read_text(encoding="utf-8", errors="replace")[:_MAX_ATTRIBUTES_BYTES]
            if "filter=lfs" in text:
                warnings.append("Git LFS를 사용 중입니다: 큰 파일이 포인터 파일일 수 있습니다")
    except OSError:
        pass
    return warnings


def inspect_repo(
    runner: GitRunner, path: Path, *, expected_remote: str | None = None, remote: str = "origin"
) -> AdoptionReport:
    path = Path(path)
    git_dir = path / ".git"
    if git_dir.is_symlink() or git_dir.is_file():
        return AdoptionReport(blocking=(".git이 포인터 파일이거나 심볼릭 링크입니다 (gitdir 간접 참조는 지원하지 않습니다)",))
    if not git_dir.is_dir():
        return AdoptionReport(blocking=("git 저장소가 아닙니다",))
    report = config_report(runner, path, expected_remote=expected_remote, remote=remote)
    symbolic = runner.run(path, "symbolic-ref", "-q", "HEAD", raw=True, git_dir=git_dir, check=False)
    branch = symbolic.stdout.strip().removeprefix("refs/heads/") if symbolic.returncode == 0 else None
    return AdoptionReport(
        report.blocking,
        report.warnings + tuple(_filesystem_warnings(path)),
        report.remote_url,
        branch,
    )
