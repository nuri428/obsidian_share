"""Per-vault sync logic: pull -> index, debounced push with a retry policy, status.

Deliberately synchronous: every state transition is testable against real git without an
event loop. An asyncio loop (``sync/loop.py``) just calls ``sync_once`` from a thread.

Lock order is always ``_op_lock`` (git operations on this working tree) then the index write
lock, so a pull and an MCP write can never interleave or deadlock.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence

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

_ATTENTION = {
    "blocked_dirty": "pull skipped: local changes overlap incoming changes",
    "diverged_dirty": "pull skipped: history diverged while the working tree has local changes",
    "conflict": "pull skipped: local and remote edits conflict and need to be resolved in git",
}
_REMOTE_ERRORS = {
    "auth": "authentication failed: check the access token",
    "network": "could not reach the remote repository",
    "error": "sync failed: git could not update the repository",
}
_APPLIED = ("fast_forwarded", "rebased")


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
    ) -> None:
        self.label = label
        self.repo = repo
        self.index = index
        self.settings = settings
        self._auth = auth
        self._clock = clock
        self._sleep = sleep
        self._op_lock = threading.RLock()
        self._status = SyncStatus()
        self._push_requested = False
        self._last_head: str | None = self._current_head()

    # ---- read side ---------------------------------------------------------------
    def status(self) -> SyncStatus:
        return self._status

    def push_requested(self) -> bool:
        return self._push_requested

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
    def commit(
        self, paths: Sequence[str], message: str, *, author: Identity | None = None
    ) -> str | None:
        """Commit exactly ``paths`` (already written to disk) and index them immediately."""
        with self._op_lock, self.index.write_lock:
            sha = self.repo.commit_paths(paths, message, author=author)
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
        with self._op_lock:
            try:
                if self.settings.sync_owner == "external":
                    return self._sync_external()
                return self._sync_server()
            except RepoStateError as exc:
                return self._blocked(exc.problems)
            except GitError as exc:
                log.warning("sync failed: %s", exc.detail or exc.public_message)
                return self._finish("error", f"sync failed: {exc.public_message}")

    def _sync_server(self) -> SyncReport:
        auth = self._auth()
        pull = self.repo.pull(auth)
        if (report := self._pull_problem(pull)) is not None:
            return report
        self._apply(pull)
        if self.settings.auto_push and (report := self._push_with_retries(auth)) is not None:
            return report
        return self._finish("synced")

    def _sync_external(self) -> SyncReport:
        """The server neither fetches nor pushes; it only follows whatever HEAD the owner
        (Obsidian Git / the user) moved to."""
        state = self.repo.preflight()
        blocking = [p for p in state.problems if p.code not in {"locked", "no_remote"}]
        if blocking:
            return self._blocked(blocking)
        if self._last_head is None:
            self.index.rebuild()
        elif state.head != self._last_head and state.head is not None:
            changed, removed = self.repo.diff_names(self._last_head, state.head)
            self._apply_paths(changed, removed)
        self._last_head = state.head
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
        if pull.status in _APPLIED:
            self._apply_paths(pull.changed, pull.removed)
            self._last_head = pull.new_head

    def _apply_paths(self, changed: Sequence[str], removed: Sequence[str]) -> None:
        non_notes = any(not p.lower().endswith(".md") for p in (*changed, *removed))
        self.index.apply(changed=changed, removed=removed, rescan_assets=non_notes)

    def _push_with_retries(self, auth: RemoteAuth | None) -> SyncReport | None:
        """Push; if the remote moved, pull and try again, at most ``max_push_attempts`` times
        with exponential backoff. Auth and unknown errors are never retried."""
        attempts = self.settings.max_push_attempts
        for attempt in range(attempts):
            if self.repo.unpushed() == 0:
                self._push_requested = False
                return None
            result = self.repo.push(auth)
            if result.status == "pushed":
                self._push_requested = False
                return None
            if result.status == "auth":
                return self._finish("error", "authentication failed: check the access token")
            if result.status == "blocked":
                return self._blocked(result.problems)
            if result.status != "rejected":
                log.warning("push failed: %s", result.detail)
                return self._finish("error", "push failed")
            if attempt == attempts - 1:
                break
            self._sleep(self.settings.retry_backoff * (2**attempt))
            pull = self.repo.pull(auth)
            if (report := self._pull_problem(pull)) is not None:
                return report
            self._apply(pull)
        return self._finish("attention", "push rejected repeatedly: the remote keeps changing")

    def _blocked(self, problems: Sequence[Problem]) -> SyncReport:
        reasons = "; ".join(p.message for p in problems) or "unknown problem"
        return self._finish("blocked", f"repository is not in a state the server can sync: {reasons}")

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
            last_sync_at=self._clock() if outcome == "synced" else self._status.last_sync_at,
            last_error=error,
            unpushed=self._unpushed() if outcome in {"synced", "attention"} else self._status.unpushed,
            head=self._current_head() or self._status.head,
        )
        self._log_transition(before, self._status)
        return SyncReport(outcome)
