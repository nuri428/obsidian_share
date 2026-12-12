"""Inspect an existing repository before the server adopts it.

Adopting means running git on a repo whose ``.git/config`` the server did not write. Most dangerous
keys are overridden per command by ``GitRunner`` (warned about here). A few cannot be neutralised
from the command line (config includes, URL rewrites, relocated work trees): those block adoption.

Reading the configuration with ``git config --local --list`` executes nothing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from obsidian_share.sync.gitcmd import GitError, GitRunner

_TRUE = frozenset({"true", "yes", "on", "1"})
_URL_REWRITE = re.compile(r"url\..+\.(insteadof|pushinsteadof)")
# Config keys whose NAME is chosen by the repo owner and that make git run a program:
# `git add` runs filter.<any>.clean for files matched by .gitattributes, a merge/rebase runs
# merge.<any>.driver, `git diff` runs diff.<any>.textconv, and remote.<any>.vcs/uploadpack name
# programs outright. Since the name is arbitrary they cannot be pre-empted with `-c`.
_EXEC_KEY = re.compile(
    r"filter\..+\.(clean|smudge|process)"
    r"|merge\..+\.(driver|recursivedriver)"
    r"|diff\..+\.(textconv|command)"
    r"|remote\..+\.(vcs|uploadpack|receivepack)"
)
_WARN_EXACT = {
    "core.fsmonitor": "runs a program on status",
    "core.sshcommand": "replaces the ssh command",
    "core.hookspath": "points hooks at another directory",
    "core.gitproxy": "proxy for git:// remotes",
    "core.askpass": "custom password prompt program",
    "core.autocrlf": "line-ending conversion can change file bytes",
    "commit.gpgsign": "commits would require signing",
    "tag.gpgsign": "tags would require signing",
    "diff.external": "external diff program",
    "http.proxy": "http proxy (credentials may pass through it)",
    "https.proxy": "https proxy (credentials may pass through it)",
}
_WARN_PREFIX = (
    ("credential.", "credential helper configured"),
    ("gpg.", "gpg program configured"),
    ("filter.", "clean/smudge filter (e.g. Git LFS): files may be pointer stubs"),
)
_MAX_ATTRIBUTES_BYTES = 100_000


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
    result = runner.run(path, "config", "--local", "--list", "-z", check=False)
    if result.returncode != 0:
        raise GitError("repository configuration could not be read")
    entries: list[tuple[str, str]] = []
    for chunk in result.stdout.split("\0"):
        if chunk:
            key, _, value = chunk.partition("\n")
            entries.append((key.lower(), value))
    return entries


def _classify_config(
    entries: list[tuple[str, str]], expected_remote: str | None
) -> tuple[list[str], list[str], str | None]:
    blocking: list[str] = []
    warnings: list[str] = []
    remote_url: str | None = None
    for key, value in entries:
        if key.startswith(("include.", "includeif.")):
            blocking.append(f"config include directive ({key}) cannot be neutralised")
        elif _URL_REWRITE.fullmatch(key):
            blocking.append(f"url rewrite rule ({key}) can silently redirect the remote")
        elif _EXEC_KEY.fullmatch(key):
            blocking.append(f"{key} makes git run an external program and cannot be neutralised")
        elif key == "core.worktree":
            blocking.append("core.worktree relocates the working tree")
        elif key == "core.bare" and value.strip().lower() in _TRUE:
            blocking.append("core.bare=true: this is not a working tree")
        elif key == "remote.origin.url":
            remote_url = value
        elif key == "remote.origin.pushurl" and expected_remote is not None:
            blocking.append("remote.origin.pushurl overrides where pushes go")
        elif key in _WARN_EXACT:
            warnings.append(f"{key} is set ({_WARN_EXACT[key]}); the server overrides it")
        else:
            for prefix, why in _WARN_PREFIX:
                if key.startswith(prefix):
                    warnings.append(f"{key} is set ({why})")
                    break
            else:
                if key.startswith("remote.") and key.endswith(".proxy"):
                    warnings.append(f"{key} is set (proxy for the remote)")
    if expected_remote is not None and remote_url != expected_remote:
        blocking.append("remote URL differs from the configured one")
    return blocking, warnings, remote_url


def config_blockers(
    runner: GitRunner, path: Path, expected_remote: str | None = None
) -> list[str]:
    """Reasons this repository's own config makes it unsafe to run git in. Called before every
    sync operation, so a config edited after adoption is caught too."""
    try:
        entries = _config_entries(runner, path)
    except GitError as exc:
        return [exc.public_message]
    return _classify_config(entries, expected_remote)[0]


def _filesystem_warnings(path: Path) -> list[str]:
    warnings: list[str] = []
    hooks = path / ".git" / "hooks"
    if hooks.is_dir():
        active = sorted(p.name for p in hooks.iterdir() if p.is_file() and not p.name.endswith(".sample"))
        warnings += [f"hook present: {name} (the server runs git with hooks disabled)" for name in active]
    if (path / ".gitmodules").is_file():
        warnings.append("submodules are present and are not synced")
    if (path / ".git" / "objects" / "info" / "alternates").is_file():
        warnings.append("objects/info/alternates borrows objects from another repository")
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
    runner: GitRunner, path: Path, *, expected_remote: str | None = None
) -> AdoptionReport:
    path = Path(path)
    git_dir = path / ".git"
    if git_dir.is_symlink() or git_dir.is_file():
        return AdoptionReport(blocking=(".git is a pointer file or symlink; gitdir indirection is not supported",))
    if not git_dir.is_dir():
        return AdoptionReport(blocking=("not a git repository",))
    try:
        entries = _config_entries(runner, path)
    except GitError as exc:
        return AdoptionReport(blocking=(exc.public_message,))

    blocking, warnings, remote_url = _classify_config(entries, expected_remote)
    warnings += _filesystem_warnings(path)
    symbolic = runner.run(path, "symbolic-ref", "-q", "HEAD", check=False)
    branch = symbolic.stdout.strip().removeprefix("refs/heads/") if symbolic.returncode == 0 else None
    return AdoptionReport(tuple(blocking), tuple(warnings), remote_url, branch)
