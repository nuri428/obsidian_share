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
    (re.compile(r"include\..*|includeif\..*"), "config include directive ({key}) cannot be neutralised"),
    (re.compile(r"url\..+\.(insteadof|pushinsteadof)"), "url rewrite rule ({key}) can silently redirect the remote"),
    (re.compile(r"extensions\.worktreeconfig"), "{key} makes git read a second, per-worktree config file"),
    (re.compile(r"core\.worktree"), "{key} relocates the working tree"),
    (re.compile(r"core\.(alternaterefscommand|gitproxy)"), "{key} makes git run an external program"),
    (_EXEC_KEY, "{key} makes git run an external program and cannot be neutralised"),
    (
        re.compile(r"https?\..+"),
        (
            "{key}: http settings (especially URL-scoped ones) outrank the server's overrides "
            "and can redirect or intercept credentials"
        ),
    ),
    (re.compile(r"remote\..+\.(proxy|proxyauthmethod)"), "{key} routes the remote through a proxy that would see the access token"),
    (re.compile(r"remote\..+\.pushurl"), "{key} overrides where pushes go"),
)
_WARN_EXACT = {
    "core.fsmonitor": "runs a program on status; overridden by the server",
    "core.sshcommand": "replaces the ssh command; overridden by the server",
    "core.hookspath": "points hooks at another directory; overridden by the server",
    "core.askpass": "custom password prompt program; overridden by the server",
    "core.autocrlf": "line-ending conversion can change file bytes; NOT overridden",
    "commit.gpgsign": "commit signing; overridden by the server",
    "tag.gpgsign": "tag signing; overridden by the server",
    "merge.verifysignatures": "signature verification; overridden by the server",
    "diff.external": "external diff program; the server never uses external diffs",
}
_WARN_PREFIX = (
    ("credential.", "credential helper configured; overridden by the server"),
    ("gpg.", "gpg program configured; overridden by the server"),
    ("filter.", "filter setting (e.g. Git LFS): files may be pointer stubs"),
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
        raise GitError("repository configuration could not be read")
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
            blocking.append("core.bare=true: this is not a working tree")
        elif key == f"remote.{remote.lower()}.url":
            remote_url = value
        elif key in _WARN_EXACT:
            warnings.append(f"{key} is set ({_WARN_EXACT[key]})")
        else:
            for prefix, why in _WARN_PREFIX:
                if key.startswith(prefix):
                    warnings.append(f"{key} is set ({why})")
                    break
    if expected_remote is not None and remote_url != expected_remote:
        blocking.append("remote URL differs from the configured one")
    return blocking, warnings, remote_url


def _filesystem_blockers(path: Path) -> list[str]:
    alternates = path / ".git" / "objects" / "info" / "alternates"
    if alternates.exists():
        return ["objects/info/alternates borrows objects from another repository"]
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
        warnings += [f"hook present: {name} (the server runs git with hooks disabled)" for name in active]
    if (path / ".gitmodules").is_file():
        warnings.append("submodules are present and are not synced")
    attributes = path / ".gitattributes"
    try:
        if attributes.is_file() and not attributes.is_symlink():
            text = attributes.read_text(encoding="utf-8", errors="replace")[:_MAX_ATTRIBUTES_BYTES]
            if "filter=lfs" in text:
                warnings.append("Git LFS is used: large files may be pointer stubs")
    except OSError:
        pass
    return warnings


def inspect_repo(
    runner: GitRunner, path: Path, *, expected_remote: str | None = None, remote: str = "origin"
) -> AdoptionReport:
    path = Path(path)
    git_dir = path / ".git"
    if git_dir.is_symlink() or git_dir.is_file():
        return AdoptionReport(blocking=(".git is a pointer file or symlink; gitdir indirection is not supported",))
    if not git_dir.is_dir():
        return AdoptionReport(blocking=("not a git repository",))
    report = config_report(runner, path, expected_remote=expected_remote, remote=remote)
    symbolic = runner.run(path, "symbolic-ref", "-q", "HEAD", raw=True, git_dir=git_dir, check=False)
    branch = symbolic.stdout.strip().removeprefix("refs/heads/") if symbolic.returncode == 0 else None
    return AdoptionReport(
        report.blocking,
        report.warnings + tuple(_filesystem_warnings(path)),
        report.remote_url,
        branch,
    )
