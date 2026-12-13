"""Per-vault sync logic: pull -> index, debounced push with a retry policy, status.

Deliberately synchronous: every state transition is testable against real git without an
event loop. An asyncio loop (``sync/loop.py``) just calls ``sync_once`` from a thread.

Locking
-------
* One ``_op_lock`` per *working tree* (shared by every worker on the same resolved root, so an
  old and a new runtime can never run git on one tree at once).
* Lock order is always ``_op_lock`` then the index write lock. Callers must never take the
  index write lock first: ``commit(..., write=...)`` runs the caller's disk write INSIDE both
  locks in the right order, so MCP tools need no lock of their own.
* The lock is held per git phase, never across a retry back-off sleep, and ``commit`` fails
  fast with ``SyncBusyError`` instead of freezing a caller behind a slow network push.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import weakref
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Self

from obsidian_share.sync.gitcmd import GitError
from obsidian_share.sync.repo import (
    GitRepo,
    Identity,
    Problem,
    PullResult,
    RemoteAuth,
    RepoStateError,
)
from obsidian_share.sync.settings import SyncReport, SyncSettings, SyncStatus
from obsidian_share.vault.index import VaultIndex

log = logging.getLogger(__name__)

DEFAULT_COMMIT_TIMEOUT = 30.0
_ATTENTION = {
    "blocked_dirty": "가져오기를 건너뜀: 로컬 변경이 들어오는 변경과 겹칩니다",
    "diverged_dirty": "가져오기를 건너뜀: 이력이 갈라졌고 작업 트리에 로컬 변경이 있습니다",
    "conflict": "가져오기를 건너뜀: 로컬과 원격 편집이 충돌하여 git에서 직접 해결해야 합니다",
}
_REMOTE_ERRORS = {
    "auth": "인증 실패: 접근 토큰을 확인하세요",
    "network": "원격 저장소에 연결할 수 없습니다",
    "error": "동기화 실패: git이 저장소를 갱신하지 못했습니다",
}
_APPLIED = ("fast_forwarded", "rebased")
_UNSET = object()

_ROOT_LOCKS_GUARD = threading.Lock()


class _Lock:
    """RLock wrapper that can be weakly referenced (threading.RLock cannot)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()

    def acquire(self, timeout: float = -1) -> bool:
        return self._lock.acquire(timeout=timeout)

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> Self:
        self._lock.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._lock.release()


_ROOT_LOCKS: weakref.WeakValueDictionary[str, _Lock] = weakref.WeakValueDictionary()


def op_lock_for(root: Path) -> _Lock:
    """The single operation lock of a working tree, keyed by its resolved path."""
    key = os.path.realpath(root)
    with _ROOT_LOCKS_GUARD:
        lock = _ROOT_LOCKS.get(key)
        if lock is None:
            lock = _Lock()
            _ROOT_LOCKS[key] = lock
        return lock


class SyncBusyError(Exception):
    """Another operation on this vault holds the lock too long; the caller may retry."""


class SyncWorker:
    def __init__(
        self,
        repo: GitRepo,
        index: VaultIndex,
        settings: SyncSettings,
        *,
        auth: Callable[[], RemoteAuth | None],
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        label: str = "vault",
        last_head: object = _UNSET,
    ) -> None:
        self.label = label
        self.repo = repo
        self.index = index
        self.settings = settings
        self._auth = auth
        self._clock = clock
        self._sleep = sleep
        self._op_lock = op_lock_for(repo.path)
        self._status = SyncStatus()
        self._push_requested = False
        self._closed = False
        self._dirty_stamps: dict[str, tuple[int, int] | None] = {}
        # Callers that built the index should pass the HEAD they read BEFORE building it, so a
        # commit landing in between is not missed.
        self._last_head: str | None = self._current_head() if last_head is _UNSET else last_head  # type: ignore[assignment]

    # ---- read side ---------------------------------------------------------------
    def status(self) -> SyncStatus:
        return self._status

    def push_requested(self) -> bool:
        return self._push_requested

    def close(self) -> None:
        self._closed = True

    def reopen(self) -> None:
        self._closed = False

    def quiesce(self, timeout: float) -> bool:
        """Wait until no git operation is running on this tree (used after a stop timed out)."""
        if not self._op_lock.acquire(timeout=timeout):
            return False
        self._op_lock.release()
        return True

    def remote_has_history(self) -> bool | None:
        """May this repository, which has no commit yet, make its FIRST one? A root commit made here would be
        unrelated to history that already exists on the remote and every later pull would refuse.

        ``False``: safe (no remote at all, or the remote answered and has no such branch); the repository is then
        marked as verified. ``True``: the remote has history. ``None``: could not be asked (authentication, network):
        unknown, which is NOT the same as empty, so nothing is created."""
        if self.repo.remote_url() is None:
            return False
        with self._op_lock:
            try:
                self.repo.fetch(self._auth())
            except GitError as exc:
                if "couldn't find remote ref" in (exc.detail or "").lower():
                    self.repo.mark_first_commit_verified()
                    return False
                return None
            return True

    def _current_head(self) -> str | None:
        try:
            return self.repo.head()
        except GitError:
            return None

    def _unpushed(self) -> int:
        try:
            return self.repo.unpushed()
        except GitError:
            return self._status.unpushed

    # ---- writes made by the server itself (MCP) --------------------------------------
    @contextmanager
    def _write_locks(self, timeout: float) -> Iterator[None]:
        if not self._op_lock.acquire(timeout=timeout):
            raise SyncBusyError("이 볼트의 다른 작업이 아직 진행 중입니다")
        try:
            if not self.index.write_lock.acquire(timeout=timeout):
                raise SyncBusyError("인덱스가 사용 중입니다")
            try:
                yield
            finally:
                self.index.write_lock.release()
        finally:
            self._op_lock.release()

    def commit(
        self,
        paths: Sequence[str],
        message: str,
        *,
        author: Identity | None = None,
        write: Callable[[], None] | None = None,
        rollback: Callable[[], None] | None = None,
        timeout: float = DEFAULT_COMMIT_TIMEOUT,
    ) -> str | None:
        """Run ``write`` (the caller's disk changes) and commit exactly ``paths``, then index
        them, all under the operation lock and the index lock in the correct order.

        Raises ``SyncBusyError`` instead of waiting indefinitely. If ``write`` succeeded but the
        commit is refused (bad repo state, mass-deletion guard) the files stay written unless the
        caller passed ``rollback``: it then runs, still under the locks, so a refused commit leaves
        no half-applied edit behind.
        """
        with self._write_locks(timeout):
            try:
                if write is not None:
                    write()
                sha = self.repo.commit_paths(paths, message, author=author)
            except BaseException:
                if rollback is not None:
                    rollback()
                raise
            if sha is None:
                return None
            self.index.apply(changed=paths)
            self._push_requested = True
            self._status = SyncStatus(
                self._status.state, self._status.last_sync_at, self._status.last_error,
                self._unpushed(), sha,
            )
            return sha

    # ---- the sync cycle ------------------------------------------------------------
    def sync_once(self) -> SyncReport:
        if self._closed:
            return SyncReport("blocked")
        try:
            if self.settings.sync_owner == "external":
                return self._sync_external()
            return self._sync_server()
        except RepoStateError as exc:
            return self._blocked(exc.problems)
        except GitError as exc:
            log.warning("sync failed: %s", exc.detail or exc.public_message)
            return self._finish("error", f"동기화 실패: {exc.public_message}")

    def record_failure(self, message: str) -> None:
        """Surface an unexpected crash of the sync machinery in the vault's status."""
        self._finish("error", message)

    def _sync_server(self) -> SyncReport:
        auth = self._auth()
        if (waiting := self._first_commit_problem()) is not None:
            return waiting
        with self._op_lock:
            pull = self.repo.pull(auth)
            if (report := self._pull_problem(pull)) is not None:
                return report
            self._apply(pull)
            self._follow_head()
            self._reindex_working_tree()
        if self.settings.auto_push and (report := self._push_with_retries(auth)) is not None:
            return report
        return self._finish("synced")

    def _first_commit_problem(self) -> SyncReport | None:
        """A repository with no commit yet is pulled into by nobody (git cannot fast-forward an unborn branch here),
        so say what is the matter instead of leaving the operator with "no commit yet"."""
        if self._current_head() is not None or self.repo.first_commit_allowed():
            return None
        verdict = self.remote_has_history()
        if verdict is False:
            return None  # empty remote: the first commit may come from here
        if verdict is True:
            return self._finish("attention", "원격 저장소에는 이력이 있는데 이 저장소에는 아직 커밋이 없습니다. 서버의 저장소에서 git pull로 먼저 맞추세요")
        return self._finish("error", "원격 저장소에 연결하지 못해, 이력이 있는지 확인할 때까지 첫 커밋을 보류했습니다")

    def _follow_head(self) -> None:
        """Commits made in the server's own working tree (a human resolving a conflict with ``git rebase``, a
        local ``git commit``) move HEAD without any pull reporting them: bring the index to the current HEAD.
        A no-op when the pull already did (``_last_head`` is then HEAD)."""
        head = self._current_head()
        if head == self._last_head or head is None:
            return
        if self._last_head is None:
            self.index.rebuild()
        else:
            self._apply_range(self._last_head, head)
        self._last_head = head

    def _sync_external(self) -> SyncReport:
        """The server neither fetches nor pushes; it follows whatever HEAD and working tree the
        owner (Obsidian Git / the user) produced."""
        with self._op_lock:
            state = self.repo.preflight()
            blocking = [p for p in state.problems if p.code not in {"locked", "no_remote"}]
            if blocking:
                return self._blocked(blocking)
            if self._last_head is None:
                self.index.rebuild()
            elif state.head is not None and state.head != self._last_head:
                self._apply_range(self._last_head, state.head)
            self._last_head = state.head
            self._reindex_working_tree()
        return self._finish("synced")

    # ---- helpers ------------------------------------------------------------------
    def _pull_problem(self, pull: PullResult) -> SyncReport | None:
        if pull.status == "blocked":
            return self._blocked(pull.problems)
        if pull.status in _ATTENTION:
            return self._finish("attention", _ATTENTION[pull.status])
        if pull.status in _REMOTE_ERRORS:
            if pull.detail:
                log.warning("pull failed (%s): %s", pull.status, pull.detail)
            return self._finish("error", _REMOTE_ERRORS[pull.status])
        return None

    def _apply(self, pull: PullResult) -> None:
        """Only the unusual case lives here (no change list: re-scan everything). Otherwise ``_follow_head`` brings
        the index from the commit it last indexed to the current HEAD: that range holds the pulled commits AND any
        commit made in this clone meanwhile. Moving the mark here first would hide those local commits from it."""
        if pull.status in _APPLIED and pull.rescan:
            log.warning("vault %s: change list unavailable, re-scanning the whole vault", self.label)
            self.index.rebuild()
            self._last_head = pull.new_head

    def _apply_range(self, old: str, new: str) -> None:
        try:
            changed, removed = self.repo.diff_names(old, new)
        except GitError as exc:
            # old HEAD unreachable (history rewrite / gc) or diff too large: trust nothing
            log.warning("vault %s: cannot diff %s..%s (%s); re-scanning", self.label, old[:8], new[:8], exc.public_message)
            self.index.rebuild()
            return
        self._apply_paths(changed, removed)

    def _apply_paths(self, changed: Sequence[str], removed: Sequence[str]) -> None:
        non_notes = any(not p.lower().endswith(".md") for p in (*changed, *removed))
        self.index.apply(changed=changed, removed=removed, rescan_assets=non_notes)

    def _stamp(self, rel: str) -> tuple[int, int] | None:
        try:
            info = os.lstat(self.repo.path / rel)
        except OSError:
            return None
        return (info.st_mtime_ns, info.st_size)

    def _reindex_working_tree(self) -> None:
        """Reflect uncommitted edits (Obsidian saving a note) in the index: git only reports them
        as dirty paths, so follow those, and re-read paths that stopped being dirty (a revert).
        Publishes a snapshot only when some stamp actually changed."""
        try:
            entries = self.repo.dirty_paths()
        except GitError as exc:
            log.warning("vault %s: cannot list working tree changes: %s", self.label, exc.public_message)
            return
        current = {p: self._stamp(p) for _code, p in entries if p.lower().endswith(".md")}
        touched = [
            path
            for path in current.keys() | self._dirty_stamps.keys()
            if current.get(path, "gone") != self._dirty_stamps.get(path, "gone")
        ]
        if touched:
            self.index.apply(changed=sorted(touched))
        self._dirty_stamps = current

    def _push_with_retries(self, auth: RemoteAuth | None) -> SyncReport | None:
        """Push; if the remote moved, pull and try again, at most ``max_push_attempts`` times
        with exponential backoff (the sleep happens OUTSIDE the lock). Auth and unknown errors
        are never retried."""
        attempts = self.settings.max_push_attempts
        for attempt in range(attempts):
            with self._op_lock:
                if self.repo.unpushed() == 0:
                    self._push_requested = False
                    return None
                result = self.repo.push(auth)
            if result.status == "pushed":
                self._push_requested = False
                return None
            if result.status == "auth":
                return self._finish("error", "인증 실패: 접근 토큰을 확인하세요")
            if result.status == "blocked":
                return self._blocked(result.problems)
            if result.status != "rejected":
                log.warning("push failed: %s", result.detail)
                return self._finish("error", "push 실패")
            if attempt == attempts - 1:
                break
            self._sleep(self.settings.retry_backoff * (2**attempt))
            with self._op_lock:
                pull = self.repo.pull(auth)
                if (report := self._pull_problem(pull)) is not None:
                    return report
                self._apply(pull)
                self._follow_head()  # what this pull brought, and any commit made here meanwhile
        return self._finish("attention", "push가 반복해서 거부되었습니다: 원격이 계속 바뀌고 있습니다")

    def _blocked(self, problems: Sequence[Problem]) -> SyncReport:
        reasons = "; ".join(p.message for p in problems) or "알 수 없는 문제"
        return self._finish("blocked", f"저장소가 서버가 동기화할 수 있는 상태가 아닙니다: {reasons}")

    def _log_transition(self, before: SyncStatus, after: SyncStatus) -> None:
        """Say so when a vault goes stale or recovers, but only on a change: the loop retries
        every interval and must not spam the log. Messages carry no paths or secrets."""
        if (after.state, after.last_error) == (before.state, before.last_error):
            return
        if after.state in {"attention", "blocked", "error"}:
            log.warning("vault %s sync %s: %s", self.label, after.state, after.last_error)
        elif before.state in {"attention", "blocked", "error"}:
            log.info("vault %s sync recovered", self.label)

    def _finish(self, outcome: str, error: str | None = None) -> SyncReport:
        state = "ok" if outcome == "synced" else outcome
        before = self._status
        self._status = SyncStatus(
            state=state,
            last_sync_at=self._clock() if outcome == "synced" else before.last_sync_at,
            last_error=error,
            unpushed=self._unpushed() if outcome in {"synced", "attention"} else before.unpushed,
            head=self._current_head() or before.head,
        )
        self._log_transition(before, self._status)
        return SyncReport(outcome)
