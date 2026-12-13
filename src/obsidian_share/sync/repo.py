"""Operations on one working tree: preflight, scoped commits, ff-only pull, push.

Design rules (from the architecture/security reviews):

* The server shares the working tree with the Obsidian desktop app and possibly the Obsidian
  Git plugin, so it never touches what it did not write: commits use ``--only <paths>`` and
  pulls never stash.
* Anything surprising (detached HEAD, rebase in progress, wrong branch, hostile config…) makes
  the repo read-only for the server and is reported, instead of being "fixed" automatically.
* A foreign ``index.lock`` is retried with backoff and NEVER deleted.
* Every call goes through ``GitRunner`` (neutralised config, pinned ``--git-dir``) with
  ``--literal-pathspecs`` so a path like ``:(glob)**`` is a file name, not pathspec magic.
"""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from obsidian_share.sync.adopt import ConfigReport, config_report
from obsidian_share.sync.credentials import Credential
from obsidian_share.sync.gitcmd import GitError, GitResult, GitRunner, validate_remote_url
from obsidian_share.sync.guards import mass_delete_blocked
from obsidian_share.sync.settings import SyncSettings
from obsidian_share.vault.paths import normalize_rel

DEFAULT_NAME = "obsidian-share"
DEFAULT_EMAIL = "obsidian-share@localhost"
MAX_MESSAGE = 2000
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,100}")
_REMOTE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,30}")
_EMAIL = re.compile(r"[A-Za-z0-9._+-]{1,64}@[A-Za-z0-9][A-Za-z0-9.-]{0,100}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f<>]")
_IN_PROGRESS = ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG")
_AUTH_MARKERS = (
    "authentication failed",
    "could not read username",
    "could not read password",
    "permission denied (publickey",
    "terminal prompts disabled",
    "returned error: 403",
    "returned error: 401",
    "invalid username or password",
    "access denied",
    "host key verification failed",
    "repository not found",
)
_NETWORK_MARKERS = (
    "could not resolve host",
    "connection refused",
    "connection timed out",
    "operation timed out",
    "network is unreachable",
    "failed to connect",
    "unable to access",
    "early eof",
)
_OVERWRITE_MARKERS = ("would be overwritten", "untracked working tree files", "local changes")
_CONFLICT_MARKERS = ("conflict", "could not apply", "patch failed", "failed to merge")


def validate_branch(branch: str) -> str:
    if (
        not _BRANCH.fullmatch(branch)
        or ".." in branch
        or branch.endswith((".lock", "/", "."))
        or "//" in branch
    ):
        raise ValueError(f"invalid branch name: {branch!r}")
    return branch


@dataclass(frozen=True)
class Identity:
    name: str = DEFAULT_NAME
    email: str = DEFAULT_EMAIL

    @classmethod
    def sanitized(cls, name: str | None, email: str | None) -> Identity:
        """Commit author text comes from token names; strip anything that could break the
        author line (newlines, angle brackets, NUL) and bound its length."""
        clean = re.sub(r"\s+", " ", _CONTROL.sub(" ", name or "")).strip()[:64] or DEFAULT_NAME
        mail = email if email and _EMAIL.fullmatch(email) else DEFAULT_EMAIL
        return cls(clean, mail)


@dataclass(frozen=True)
class RemoteAuth:
    credential: Credential
    host: str


@dataclass(frozen=True)
class Problem:
    code: str
    message: str


@dataclass(frozen=True)
class RepoState:
    branch: str | None
    head: str | None
    remote_url: str | None
    problems: tuple[Problem, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.problems


class MassDeleteError(Exception):
    """A commit would delete most of the vault (e.g. a mount that failed and looks empty)."""

    def __init__(self, deleted: int, total: int) -> None:
        self.deleted, self.total = deleted, total
        super().__init__(f"한 번의 커밋으로 추적 중인 파일 {total}개 중 {deleted}개를 삭제하는 것은 거부했습니다")


class RepoStateError(Exception):
    """The repository is in a state where the server must not write."""

    def __init__(self, problems: Sequence[Problem]) -> None:
        self.problems = tuple(problems)
        super().__init__("; ".join(p.message for p in self.problems))


@dataclass(frozen=True)
class PullResult:
    # up_to_date | fast_forwarded | rebased | blocked | blocked_dirty | diverged_dirty | conflict
    # | auth | network | error
    status: str
    old_head: str | None = None
    new_head: str | None = None
    changed: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    problems: tuple[Problem, ...] = ()
    detail: str = ""
    # True when the changed/removed lists could not be computed (diff too large / unavailable):
    # the caller must re-scan the whole vault instead of trusting them.
    rescan: bool = False


@dataclass(frozen=True)
class PushResult:
    status: str  # pushed | rejected | auth | error | blocked
    detail: str = ""
    problems: tuple[Problem, ...] = ()


def classify_remote_error(stderr: str) -> str:
    """Map git's fetch/clone stderr to ``auth`` | ``network`` | ``error``."""
    text = stderr.lower()
    if any(marker in text for marker in _AUTH_MARKERS):
        return "auth"
    if any(marker in text for marker in _NETWORK_MARKERS):
        return "network"
    return "error"


def classify_push_error(stderr: str) -> str:
    """Map git's push stderr to ``auth`` | ``rejected`` (needs pull) | ``error``."""
    text = stderr.lower()
    if any(marker in text for marker in _AUTH_MARKERS):
        return "auth"
    if "[rejected]" in text and ("non-fast-forward" in text or "fetch first" in text or "stale info" in text):
        return "rejected"
    return "error"


class GitRepo:
    def __init__(
        self,
        runner: GitRunner,
        path: Path,
        *,
        branch: str = "main",
        remote: str = "origin",
        expected_remote: str | None = None,
        url_validator: Callable[[str], str] | None = None,
        sync_settings: SyncSettings | None = None,
        sleep: Callable[[float], None] = time.sleep,
        lock_retries: int = 4,
        lock_backoff: float = 0.1,
    ) -> None:
        if not _REMOTE.fullmatch(remote):
            raise ValueError(f"invalid remote name: {remote!r}")
        self.runner = runner
        self.path = Path(path).resolve()
        self.branch = validate_branch(branch)
        self.remote = remote
        self.expected_remote = expected_remote
        self._url_validator = url_validator
        self._first_commit_verified = False
        self._settings = sync_settings or SyncSettings()
        self._sleep = sleep
        self._lock_retries = lock_retries
        self._lock_backoff = lock_backoff
        self._report_cache: tuple[tuple[object, ...], ConfigReport] | None = None

    # ---- plumbing ----------------------------------------------------------------
    def _git(
        self,
        *args: str,
        retry_lock: bool = False,
        check: bool = True,
        credential: Credential | None = None,
        pin_host: str | None = None,
        timeout: float | None = None,
    ) -> GitResult:
        if retry_lock and not check:
            raise ValueError("retry_lock needs check=True: a lock failure is only visible as GitError")
        attempts = self._lock_retries if retry_lock else 0
        for attempt in range(attempts + 1):
            try:
                return self.runner.run(
                    self.path,
                    "--literal-pathspecs",
                    *args,
                    credential=credential,
                    pin_host=pin_host,
                    timeout=timeout,
                    check=check,
                    git_dir=self.path / ".git",
                )
            except GitError as exc:
                if attempt < attempts and "index.lock" in exc.detail:
                    self._sleep(self._lock_backoff * (2**attempt))
                    continue
                raise
        raise AssertionError("unreachable")  # pragma: no cover

    def _identity_args(self, identity: Identity) -> list[str]:
        return ["-c", f"user.name={identity.name}", "-c", f"user.email={identity.email}"]

    @property
    def _remote_ref(self) -> str:
        return f"refs/remotes/{self.remote}/{self.branch}"

    # ---- state -------------------------------------------------------------------
    def head(self) -> str:
        return self._git("rev-parse", "HEAD").stdout.strip()

    def _config_signature(self) -> tuple[object, ...]:
        signature: list[object] = []
        for name in ("config", "config.worktree"):
            try:
                info = (self.path / ".git" / name).stat()
                signature.append((name, info.st_mtime_ns, info.st_size, info.st_ino))
            except OSError:
                signature.append((name, None))
        return tuple(signature)

    def config_report(self) -> ConfigReport:
        """Config inspection, cached until ``.git/config`` (or config.worktree) changes."""
        signature = self._config_signature()
        if self._report_cache is not None and self._report_cache[0] == signature:
            return self._report_cache[1]
        report = config_report(
            self.runner, self.path, expected_remote=self.expected_remote, remote=self.remote
        )
        self._report_cache = (signature, report)
        return report

    def remote_url(self) -> str | None:
        return self.config_report().remote_url

    def set_remote_url(self, url: str) -> None:
        """Change the remote only after the same validation an admin-entered URL gets."""
        self._git("remote", "set-url", self.remote, (self._url_validator or validate_remote_url)(url))
        self._report_cache = None
        self.expected_remote = url

    def preflight(self) -> RepoState:
        git_dir = self.path / ".git"
        if git_dir.is_symlink() or git_dir.is_file():
            return RepoState(None, None, None, (Problem("gitdir_file", ".git이 포인터 파일이거나 심볼릭 링크입니다"),))
        if not git_dir.is_dir():
            return RepoState(None, None, None, (Problem("no_git_dir", "git 저장소가 아닙니다"),))

        problems: list[Problem] = []
        if (git_dir / "index.lock").exists():
            problems.append(Problem("locked", "index.lock이 있습니다 (다른 git 프로세스가 실행 중일 수 있습니다)"))
        if any((git_dir / marker).exists() for marker in _IN_PROGRESS):
            problems.append(Problem("in_progress", "rebase/merge 같은 작업이 진행 중입니다"))

        report = self.config_report()
        problems += [Problem("hostile_config", reason) for reason in report.blocking]
        remote_url = report.remote_url
        if remote_url is None:
            problems.append(Problem("no_remote", f"원격 '{self.remote}'이(가) 설정되어 있지 않습니다"))
        elif self._url_validator is not None:
            try:
                self._url_validator(remote_url)
            except ValueError as exc:
                problems.append(Problem("bad_remote", f"원격 URL을 사용할 수 없습니다: {exc}"))

        symbolic = self._git("symbolic-ref", "-q", "HEAD", check=False)
        branch: str | None = None
        if symbolic.returncode == 0:
            branch = symbolic.stdout.strip().removeprefix("refs/heads/")
            if branch != self.branch:
                problems.append(Problem("wrong_branch", f"현재 브랜치가 '{branch}'입니다 ('{self.branch}' 필요)"))
        else:
            problems.append(Problem("detached", "HEAD가 분리(detached)된 상태입니다"))

        resolved = self._git("rev-parse", "-q", "--verify", "HEAD", check=False)
        head = resolved.stdout.strip() if resolved.returncode == 0 else None
        if head is None and branch is not None:
            problems.append(Problem("unborn", "브랜치에 아직 커밋이 없습니다"))
        return RepoState(branch, head, remote_url, tuple(problems))

    def mark_first_commit_verified(self) -> None:
        """The remote was asked and has no such branch: this repository may make the first commit of it."""
        self._first_commit_verified = True

    def first_commit_allowed(self) -> bool:
        """A branch without a commit may take its FIRST one only when that cannot clash with history somewhere else:
        the repository has no remote at all, or the remote was asked and is empty. "Never fetched" is not enough: a
        root commit made here would be unrelated to history on the remote and the next pull would refuse."""
        return self._first_commit_verified or self.remote_url() is None

    def ensure_writable(self, *, ignore: Sequence[str] = ("locked", "no_remote")) -> RepoState:
        """Raise unless local writes are safe. A held lock is retried by the write itself, and a
        vault without a remote is a legitimate local-only vault."""
        state = self.preflight()
        blocking = [p for p in state.problems if p.code not in ignore and not (p.code == "unborn" and self.first_commit_allowed())]
        if blocking:
            raise RepoStateError(blocking)
        return state

    def tracked_dirty(self) -> bool:
        result = self._git("status", "--porcelain=v1", "-z", "--untracked-files=no")
        return bool(result.stdout.strip("\0"))

    def dirty_paths(self, *, include_untracked: bool = True) -> list[tuple[str, str]]:
        """``(XY, path)`` for every changed path (rename sources are not listed separately)."""
        flag = "--untracked-files=all" if include_untracked else "--untracked-files=no"
        out = self._git("status", "--porcelain=v1", "-z", flag).stdout
        fields = out.split("\0")
        entries: list[tuple[str, str]] = []
        index = 0
        while index < len(fields):
            field = fields[index]
            index += 1
            if len(field) < 4:
                continue
            code, path = field[:2], field[3:]
            if code[0] in "RC":
                index += 1  # the original path follows as its own NUL-terminated field
            entries.append((code, path))
        return entries

    def tracked_count(self) -> int:
        return len([f for f in self._git("ls-files", "-z").stdout.split("\0") if f])

    def head_file_count(self) -> int:
        """Files in the last commit: the denominator for "how much of the vault is deleted". The
        index is no good for this, because staging a deletion removes it from the index."""
        out = self._git("ls-tree", "-r", "-z", "--name-only", "HEAD").stdout
        return len([f for f in out.split("\0") if f])

    def ahead_behind(self) -> tuple[int, int]:
        known = self._git("rev-parse", "-q", "--verify", self._remote_ref, check=False)
        if known.returncode != 0:
            return int(self._git("rev-list", "--count", "HEAD").stdout.strip() or 0), 0
        counts = self._git("rev-list", "--left-right", "--count", f"HEAD...{self._remote_ref}")
        ahead, behind = counts.stdout.split()
        return int(ahead), int(behind)

    def unpushed(self) -> int:
        return self.ahead_behind()[0]

    def diff_names(self, old: str, new: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Paths changed and removed between two commits (``-z`` keeps odd file names intact)."""
        out = self._git("diff", "--name-status", "-z", "--no-renames", "--no-ext-diff", "--no-textconv", old, new).stdout
        fields = [f for f in out.split("\0") if f != ""]
        changed: list[str] = []
        removed: list[str] = []
        for status, path in zip(fields[0::2], fields[1::2], strict=False):
            (removed if status.startswith("D") else changed).append(path)
        return tuple(changed), tuple(removed)

    # ---- writing -----------------------------------------------------------------
    def commit_paths(
        self, paths: Sequence[str], message: str, *, author: Identity | None = None
    ) -> str | None:
        """Commit exactly ``paths``; whatever else is staged stays staged and uncommitted.

        Returns the new commit sha, or None when those paths have no changes.
        """
        rels = [normalize_rel(p) for p in paths]
        if not rels:
            raise ValueError("no paths to commit")
        self.ensure_writable()
        who = Identity.sanitized(author.name if author else None, author.email if author else None)
        text = _CONTROL.sub(" ", message).strip()[:MAX_MESSAGE] or "update"

        self._git("add", "-A", "--", *rels, retry_lock=True)
        staged = self._git("diff", "--cached", "--name-status", "-z", "--no-renames", "--no-ext-diff", "--no-textconv", "--", *rels)
        fields = [f for f in staged.stdout.split("\0") if f]
        if not fields:
            return None
        deleted = sum(1 for status in fields[0::2] if status.startswith("D"))
        if deleted:
            total = self.head_file_count()
            if mass_delete_blocked(deleted, total, self._settings):
                self._git("reset", "-q", "--", *rels)  # unstage ONLY what we staged; the work tree is untouched
                raise MassDeleteError(deleted, total)
        self._git(
            *self._identity_args(who),
            "commit", "--only", "--no-verify", "-m", text, "--", *rels,
            retry_lock=True,
        )
        return self.head()

    MAX_HISTORY_FILES = 50
    _LOG_PAGE = 100
    MAX_SCANNED_COMMITS = 2000

    def _has_commits(self) -> bool:
        return self._git("rev-parse", "--verify", "-q", "HEAD", check=False).returncode == 0

    def _read_log(self, *args: str) -> list[tuple[list[str], list[tuple[str, str, str | None]]]]:
        """``git log -z --name-status`` parsed into (header fields, [(status, path, renamed_from)]).

        NUL-separated, so file names with quotes, tabs or unicode arrive verbatim; commits are separated by a
        random per-call marker, so nothing a commit message contains can forge a record."""
        marker = f"@@{secrets.token_hex(8)}@@"
        field = f"@{secrets.token_hex(6)}@"  # random per call too: an author name or subject cannot shift the fields
        out = self._git(
            "-c", "core.quotepath=off", "log", "-z", "--no-merges", "--name-status",
            f"--format={marker}%H{field}%an{field}%aI{field}%s", *args,
        ).stdout
        commits: list[tuple[list[str], list[tuple[str, str, str | None]]]] = []
        for chunk in out.split(marker)[1:]:
            header, _, rest = chunk.partition("\0")
            fields = (header.split(field, 3) + ["", "", "", ""])[:4]
            tokens = rest.lstrip("\n").split("\0")
            entries: list[tuple[str, str, str | None]] = []
            i = 0
            while i < len(tokens):
                status = tokens[i]
                if not status:
                    i += 1
                    continue
                width = 2 if status[0] in "RC" else 1
                paths = tokens[i + 1 : i + 1 + width]
                if len(paths) < width:
                    break
                entries.append((status[0], paths[-1], paths[0] if width == 2 else None))
                i += 1 + width
            commits.append((fields, entries))
        return commits

    def recent_changes(self, limit: int, folder: str = "") -> tuple[list[dict[str, Any]], bool]:
        """The latest commits that touched notes (newest first) with the note files each changed, and whether
        the search was COMPLETE (``False``: it stopped after ``MAX_SCANNED_COMMITS`` commits without finding
        ``limit`` note commits). ``folder`` limits the commits to a vault folder. Read-only."""
        if not self._has_commits():
            return [], True
        pathspec = ["--", normalize_rel(folder)] if folder else []
        changes: list[dict[str, Any]] = []
        scanned = 0
        while len(changes) < limit and scanned < self.MAX_SCANNED_COMMITS:
            page = self._read_log(f"--skip={scanned}", f"-n{self._LOG_PAGE}", "--no-renames", *pathspec)
            if not page:
                return changes, True
            scanned += len(page)
            for (commit, author, date, message), entries in page:
                files = [{"status": status, "path": path} for status, path, _old in entries if path.lower().endswith(".md") and self._safe(path)]
                if files:
                    changes.append({
                        "commit": commit, "author": author, "date": date, "message": message,
                        "files": files[: self.MAX_HISTORY_FILES], "files_total": len(files),
                    })
                    if len(changes) >= limit:
                        return changes, True
        return changes, len(changes) >= limit

    def file_history(self, path: str, limit: int) -> list[dict[str, Any]]:
        """History of one note, following renames, newest first. Works for a note that no longer exists."""
        rel = normalize_rel(path)
        if not self._has_commits():
            return []
        history: list[dict[str, Any]] = []
        for (commit, author, date, message), entries in self._read_log(f"-n{limit}", "--follow", "--", rel):
            entry: dict[str, Any] = {"commit": commit, "author": author, "date": date, "message": message, "change": "M", "path": rel}
            if entries:
                status, new_path, old_path = entries[0]
                entry["change"], entry["path"] = status, new_path
                if old_path is not None:
                    entry["renamed_from"] = old_path
            history.append(entry)
        return history

    @staticmethod
    def _safe(path: str) -> bool:
        try:
            normalize_rel(path)
        except ValueError:
            return False
        return True

    def unstage(self, paths: Sequence[str]) -> None:
        """Reset the index entries of ``paths`` to HEAD (undo of our own ``git add``); the work tree is untouched."""
        rels = [normalize_rel(p) for p in paths]
        if rels:
            self._git("reset", "-q", "--", *rels, retry_lock=True)

    def changed_among(self, paths: Sequence[str]) -> set[str]:
        """Which of ``paths`` differ from HEAD (staged or not): someone's uncommitted work."""
        rels = [normalize_rel(p) for p in paths]
        if not rels:
            return set()
        out = self._git("diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", "--no-textconv", "HEAD", "--", *rels)
        return {f for f in out.stdout.split("\0") if f}

    # ---- syncing -----------------------------------------------------------------
    def fetch(self, auth: RemoteAuth | None = None) -> None:
        refspec = f"+refs/heads/{self.branch}:{self._remote_ref}"
        self._git(
            "fetch", "--no-tags", "--prune", "--no-recurse-submodules", self.remote, refspec,
            credential=auth.credential if auth else None,
            pin_host=auth.host if auth else None,
        )

    def pull(self, auth: RemoteAuth | None = None) -> PullResult:
        """fetch + fast-forward. No autostash, ever: if the working tree is in the way the pull
        is skipped and reported, so a user's open file is never rewritten under them."""
        state = self.preflight()
        if not state.ok:
            return PullResult("blocked", problems=state.problems)
        old = state.head
        try:
            self.fetch(auth)
        except GitError as exc:
            if "couldn't find remote ref" in (exc.detail or "").lower():
                # the remote answered and has no such branch yet (an empty repository): nothing to pull, and what is
                # committed here is pushed as the branch's first commit
                return PullResult("no_remote_branch", old, old)
            return PullResult(classify_remote_error(exc.detail), old, old, detail=exc.detail)
        ahead, behind = self.ahead_behind()
        if behind == 0:
            return PullResult("up_to_date", old, old)

        if ahead == 0:
            merged = self._git("merge", "--ff-only", "--no-edit", self._remote_ref, check=False)
            if merged.returncode != 0:
                stderr = merged.stderr.lower()
                status = "blocked_dirty" if any(m in stderr for m in _OVERWRITE_MARKERS) else "error"
                return PullResult(status, old, old, detail=merged.stderr.strip())
            status = "fast_forwarded"
        else:
            if self.tracked_dirty():
                return PullResult("diverged_dirty", old, old)
            rebased = self._git(*self._identity_args(Identity()), "rebase", self._remote_ref, check=False)
            if rebased.returncode != 0:
                self._git("rebase", "--abort", check=False)
                # git prints "CONFLICT (content)…" on stdout and the failure on stderr: read both
                output = f"{rebased.stdout}\n{rebased.stderr}"
                conflict = any(m in output.lower() for m in _CONFLICT_MARKERS)
                return PullResult("conflict" if conflict else "error", old, old, detail=output.strip())
            status = "rebased"

        new = self.head()
        try:
            changed, removed = self.diff_names(old or new, new)
        except GitError as exc:
            # The merge already happened: never leave the index to trust a missing list.
            return PullResult(status, old, new, detail=exc.detail, rescan=True)
        return PullResult(status, old, new, changed, removed)

    def push(self, auth: RemoteAuth | None = None) -> PushResult:
        state = self.preflight()
        if not state.ok:
            return PushResult("blocked", problems=state.problems)
        result = self._git(
            "push", "--no-verify", "--no-follow-tags", "--no-recurse-submodules",
            self.remote, f"HEAD:refs/heads/{self.branch}",
            credential=auth.credential if auth else None,
            pin_host=auth.host if auth else None,
            check=False,
        )
        if result.returncode == 0:
            return PushResult("pushed")
        return PushResult(classify_push_error(result.stderr), detail=result.stderr.strip())
