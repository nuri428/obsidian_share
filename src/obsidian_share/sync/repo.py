"""Operations on one working tree: preflight, scoped commits, ff-only pull, push.

Design rules (from the architecture/security review):

* The server shares the working tree with the Obsidian desktop app and possibly the Obsidian
  Git plugin, so it never touches what it did not write: commits use ``--only <paths>`` and
  pulls never stash.
* Anything surprising (detached HEAD, rebase in progress, wrong branch…) makes the repo
  read-only for the server and is reported, instead of being "fixed" automatically.
* A foreign ``index.lock`` is retried with backoff and NEVER deleted.
* Every call goes through ``GitRunner`` (neutralised config) with ``--literal-pathspecs`` so a
  path like ``:(glob)**`` is a file name, not pathspec magic.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from obsidian_share.sync.adopt import config_blockers
from obsidian_share.sync.credentials import Credential
from obsidian_share.sync.gitcmd import GitError, GitResult, GitRunner, validate_remote_url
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
    "permission denied",
    "terminal prompts disabled",
    "returned error: 403",
    "returned error: 401",
    "invalid username or password",
    "access denied",
)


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


class RepoStateError(Exception):
    """The repository is in a state where the server must not write."""

    def __init__(self, problems: Sequence[Problem]) -> None:
        self.problems = tuple(problems)
        super().__init__("; ".join(p.message for p in self.problems))


@dataclass(frozen=True)
class PullResult:
    status: str  # up_to_date | fast_forwarded | rebased | blocked | blocked_dirty | diverged_dirty | conflict
    old_head: str | None = None
    new_head: str | None = None
    changed: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    problems: tuple[Problem, ...] = ()
    detail: str = ""


@dataclass(frozen=True)
class PushResult:
    status: str  # pushed | rejected | auth | error | blocked
    detail: str = ""
    problems: tuple[Problem, ...] = ()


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
        self._sleep = sleep
        self._lock_retries = lock_retries
        self._lock_backoff = lock_backoff

    # ---- plumbing ----------------------------------------------------------------
    def _git(self, *args: str, retry_lock: bool = False, **kwargs: object) -> GitResult:
        attempts = self._lock_retries if retry_lock else 0
        for attempt in range(attempts + 1):
            try:
                return self.runner.run(self.path, "--literal-pathspecs", *args, **kwargs)  # type: ignore[arg-type]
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

    def remote_url(self) -> str | None:
        result = self._git("config", "--get", f"remote.{self.remote}.url", check=False)
        return result.stdout.strip() or None

    def set_remote_url(self, url: str) -> None:
        """Change the remote only after the same validation an admin-entered URL gets."""
        self._git("remote", "set-url", self.remote, validate_remote_url(url))

    def preflight(self) -> RepoState:
        git_dir = self.path / ".git"
        if git_dir.is_symlink() or git_dir.is_file():
            return RepoState(None, None, None, (Problem("gitdir_file", ".git is a pointer file or symlink"),))
        if not git_dir.is_dir():
            return RepoState(None, None, None, (Problem("no_git_dir", "not a git repository"),))

        problems: list[Problem] = []
        if (git_dir / "index.lock").exists():
            problems.append(Problem("locked", "index.lock is present (another git process?)"))
        if any((git_dir / marker).exists() for marker in _IN_PROGRESS):
            problems.append(Problem("in_progress", "a rebase, merge or similar operation is in progress"))

        problems += [Problem("hostile_config", reason) for reason in config_blockers(self.runner, self.path)]

        symbolic = self._git("symbolic-ref", "-q", "HEAD", check=False)
        branch: str | None = None
        if symbolic.returncode == 0:
            branch = symbolic.stdout.strip().removeprefix("refs/heads/")
            if branch != self.branch:
                problems.append(Problem("wrong_branch", f"on branch '{branch}', expected '{self.branch}'"))
        else:
            problems.append(Problem("detached", "HEAD is detached"))

        resolved = self._git("rev-parse", "-q", "--verify", "HEAD", check=False)
        head = resolved.stdout.strip() if resolved.returncode == 0 else None
        if head is None and branch is not None:
            problems.append(Problem("unborn", "the branch has no commits yet"))

        remote_url = self.remote_url()
        if remote_url is None:
            problems.append(Problem("no_remote", f"remote '{self.remote}' is not configured"))
        return RepoState(branch, head, remote_url, tuple(problems))

    def ensure_writable(self, *, ignore: Sequence[str] = ("locked", "no_remote")) -> RepoState:
        """Raise unless local writes are safe. A held lock is retried by the write itself, and a
        vault without a remote is a legitimate local-only vault."""
        state = self.preflight()
        blocking = [p for p in state.problems if p.code not in ignore]
        if blocking:
            raise RepoStateError(blocking)
        return state

    def tracked_dirty(self) -> bool:
        result = self._git("status", "--porcelain=v1", "-z", "--untracked-files=no")
        return bool(result.stdout.strip("\0"))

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
        out = self._git("diff", "--name-status", "-z", "--no-renames", "--no-ext-diff", old, new).stdout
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
        staged = self._git("diff", "--cached", "--name-only", "-z", "--no-ext-diff", "--", *rels)
        if not staged.stdout.strip("\0"):
            return None
        self._git(
            *self._identity_args(who),
            "commit", "--only", "--no-verify", "-m", text, "--", *rels,
            retry_lock=True,
        )
        return self.head()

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
        self.fetch(auth)
        ahead, behind = self.ahead_behind()
        if behind == 0:
            return PullResult("up_to_date", old, old)

        remote_ref = f"{self.remote}/{self.branch}"
        if ahead == 0:
            merged = self._git("merge", "--ff-only", "--no-edit", remote_ref, check=False)
            if merged.returncode != 0:
                return PullResult("blocked_dirty", old, old, detail=merged.stderr.strip())
            status = "fast_forwarded"
        else:
            if self.tracked_dirty():
                return PullResult("diverged_dirty", old, old)
            rebased = self._git(*self._identity_args(Identity()), "rebase", remote_ref, check=False)
            if rebased.returncode != 0:
                self._git("rebase", "--abort", check=False)
                return PullResult("conflict", old, old, detail=rebased.stderr.strip())
            status = "rebased"

        new = self.head()
        changed, removed = self.diff_names(old or new, new)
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
