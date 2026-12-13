"""One loaded vault: index + (optional) git repo + sync worker + background loop."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Sequence
from concurrent.futures import Executor
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from obsidian_share.sync.gitcmd import GitError
from obsidian_share.sync.loop import SyncLoop
from obsidian_share.sync.repo import GitRepo, Identity, RepoStateError
from obsidian_share.sync.settings import SyncSettings, SyncStatus
from obsidian_share.sync.watcher import TreeWatcher
from obsidian_share.sync.worker import SyncWorker
from obsidian_share.vault.config import VaultConfig
from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.paths import ensure_note_path
from obsidian_share.vault.visibility import PublishRules

log = logging.getLogger(__name__)
STOP_GRACE = 5.0  # how long a running sync may finish by itself
STOP_TIMEOUT = 12.0  # then its git is stopped, and this is the limit for everything


class ReadOnlyVaultError(Exception):
    """A write was attempted on a vault the server may not modify (and why)."""


class RuntimeClosedError(ReadOnlyVaultError):
    """The runtime was replaced, removed or shut down; the caller holds a stale handle."""


@dataclass(frozen=True)
class RuntimeStatus:
    slug: str
    name: str
    notes: int
    read_only_reason: str | None
    warnings: tuple[str, ...]
    sync: SyncStatus | None


class VaultRuntime:
    def __init__(
        self,
        config: VaultConfig,
        root: Path,
        index: VaultIndex,
        repo: GitRepo | None,
        worker: SyncWorker | None,
        warnings: tuple[str, ...] = (),
        read_only_reason: str | None = None,
    ) -> None:
        self.config = config
        self.root = root
        self.index = index
        self.repo = repo
        self.worker = worker
        self.warnings = warnings
        self.read_only_reason = read_only_reason
        self.loop: SyncLoop | None = None
        self.watcher: TreeWatcher | None = None
        self.task: asyncio.Task[None] | None = None
        self.closed = False
        self._executor: Executor | None = None

    @property
    def sync_enabled(self) -> bool:
        return self.worker is not None

    # ---- writes (MCP) ------------------------------------------------------------
    def commit(
        self,
        paths: Sequence[str],
        message: str,
        *,
        author: Identity | None = None,
        write: Callable[[], None] | None = None,
        rollback: Callable[[], None] | None = None,
    ) -> str | None:
        """Commit note paths and index them, then schedule a debounced push.

        Blocking (runs git): async code must use ``acommit``. ``write`` performs the caller's disk
        changes inside the locks. Only markdown notes may be committed through here: an agent must
        not be able to push ``.github/workflows/*``, ``.gitattributes``, scripts or directories
        under the server's credential.
        """
        if self.closed:
            raise RuntimeClosedError("이 볼트는 다시 불러왔거나 종료되었습니다. 새 핸들로 다시 시도하세요")
        if not self.config.enabled:
            raise ReadOnlyVaultError("이 볼트는 비활성화되어 있습니다")
        if self.worker is None:
            raise ReadOnlyVaultError(self.read_only_reason or "이 볼트는 읽기 전용입니다")
        rels = [ensure_note_path(p) for p in paths]
        sha = self.worker.commit(rels, message, author=author, write=write, rollback=rollback)
        if sha is not None and self.loop is not None:
            self.loop.notify_commit()
        return sha

    async def acommit(
        self,
        paths: Sequence[str],
        message: str,
        *,
        author: Identity | None = None,
        write: Callable[[], None] | None = None,
        rollback: Callable[[], None] | None = None,
    ) -> str | None:
        """``commit`` on the sync executor, so a slow network push can never block the event loop."""
        if self.closed:  # after shutdown the executor refuses work: say why in the vault's own terms
            raise RuntimeClosedError("이 볼트는 다시 불러왔거나 종료되었습니다. 새 핸들로 다시 시도하세요")
        call = partial(self.commit, paths, message, author=author, write=write, rollback=rollback)
        return await asyncio.get_running_loop().run_in_executor(self._executor, call)

    def set_rules(self, rules: PublishRules) -> None:
        """Apply new publish rules live: re-evaluates visibility in one new snapshot, no rebuild."""
        self.config = replace(self.config, rules=rules)
        self.index.set_rules(rules)

    def kick(self) -> None:
        """Ask the background loop to sync now (the console's "지금 동기화" button)."""
        if self.loop is not None:
            self.loop.kick()

    def reconfigure(self, sync: SyncSettings) -> None:
        """Apply new sync settings without rebuilding the index (hot reload)."""
        self.config = replace(self.config, sync=sync)
        self._follow_external_edits()
        if self.worker is not None:
            self.worker.settings = sync
        if self.loop is not None:
            self.loop.settings = sync
            self.loop.kick()

    # ---- lifecycle ------------------------------------------------------------------
    def start(self, executor: Executor | None = None) -> None:
        self._executor = executor
        self.closed = False
        if self.worker is not None:
            self.worker.reopen()
        self._follow_external_edits()
        if self.worker is None or not self.config.enabled or not self.config.auto_sync:
            return
        if self.task is not None and not self.task.done():
            return
        self.loop = SyncLoop(self.worker, self.config.sync, executor=executor)
        self.task = asyncio.get_running_loop().create_task(self.loop.run())

    async def stop(self) -> None:
        """Stop the loop and refuse further commits. If the sync thread cannot be interrupted
        (a stalled git call), wait for it to release the tree before returning, so a replacement
        never runs git on the same working tree concurrently."""
        self.closed = True
        await asyncio.to_thread(self._stop_watcher)
        if self.worker is not None:
            self.worker.close()
        loop, task = self.loop, self.task
        if loop is None or task is None:
            return
        await loop.stop()
        timed_out = False
        try:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=STOP_GRACE)
            except TimeoutError:
                # a git command is still running (an unreachable remote can hold one for minutes): stop it, a
                # container is killed ten seconds after SIGTERM and would leave index.lock behind
                if self.worker is not None and (aborted := self.worker.repo.runner.abort_running()):
                    log.warning("vault %s: stopped %d git command(s) still running at shutdown", self.config.slug, aborted)
                await asyncio.wait_for(asyncio.shield(task), timeout=STOP_TIMEOUT - STOP_GRACE)
        except TimeoutError:
            timed_out = True
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        except Exception:
            log.exception("vault %s: sync loop ended with an error", self.config.slug)
        finally:
            self.loop = None
        if timed_out and self.worker is not None and not await asyncio.to_thread(self.worker.quiesce, STOP_TIMEOUT):
            log.error("vault %s: a git operation is still running after shutdown", self.config.slug)

    def _follow_external_edits(self) -> None:
        """Make the file watcher match the settings (called on start and whenever they change)."""
        wanted = self.config.enabled and self.config.sync.watch_external and not self.closed
        if wanted and self.watcher is None:
            self.watcher = TreeWatcher(self.root, self.index, label=self.config.slug)
        if wanted:
            self.watcher.start()  # type: ignore[union-attr]  # no-op when already running
        else:
            self._stop_watcher()

    def _stop_watcher(self) -> None:
        watcher, self.watcher = self.watcher, None
        if watcher is not None:
            watcher.stop()

    def write_blocker(self) -> str | None:
        """Why a write would be refused right now, or None. ``read_only_reason`` only covers what is known at load
        time; a repository can also be in a state (detached HEAD, a rebase in progress, a hostile config) where
        every commit is refused, and reporting such a vault as writable sends an agent into errors."""
        if self.read_only_reason:
            return self.read_only_reason
        if self.repo is None or self.worker is None:
            return "이 볼트는 읽기 전용입니다"
        try:
            self.repo.ensure_writable()
        except RepoStateError as exc:
            return str(exc)
        except GitError:
            return "저장소 상태를 확인하지 못했습니다"
        return None

    def status(self) -> RuntimeStatus:
        return RuntimeStatus(
            slug=self.config.slug,
            name=self.config.name,
            notes=len(self.index.paths()),
            read_only_reason=self.read_only_reason,
            warnings=self.warnings,
            sync=self.worker.status() if self.worker else None,
        )
