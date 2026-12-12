"""One loaded vault: index + (optional) git repo + sync worker + background loop."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from obsidian_share.sync.loop import SyncLoop
from obsidian_share.sync.repo import GitRepo, Identity
from obsidian_share.sync.settings import SyncStatus
from obsidian_share.sync.worker import SyncWorker
from obsidian_share.vault.config import VaultConfig
from obsidian_share.vault.index import VaultIndex

STOP_TIMEOUT = 30.0


class ReadOnlyVaultError(Exception):
    """A write was attempted on a vault the server may not modify (and why)."""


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
        self.task: asyncio.Task[None] | None = None

    @property
    def sync_enabled(self) -> bool:
        return self.worker is not None

    # ---- writes (MCP) ------------------------------------------------------------
    def commit(
        self, paths: Sequence[str], message: str, *, author: Identity | None = None
    ) -> str | None:
        """Commit paths the caller already wrote, index them, and schedule a debounced push."""
        if self.worker is None:
            raise ReadOnlyVaultError(self.read_only_reason or "this vault is read-only")
        sha = self.worker.commit(paths, message, author=author)
        if sha is not None and self.loop is not None:
            self.loop.notify_commit()
        return sha

    def kick(self) -> None:
        """Ask the background loop to sync now (webhook / 'sync now')."""
        if self.loop is not None:
            self.loop.kick()

    # ---- lifecycle ------------------------------------------------------------------
    def start(self) -> None:
        if self.worker is None or not self.config.auto_sync:
            return
        if self.task is not None and not self.task.done():
            return
        self.loop = SyncLoop(self.worker, self.config.sync)
        self.task = asyncio.get_running_loop().create_task(self.loop.run())

    async def stop(self) -> None:
        if self.loop is None or self.task is None:
            return
        await self.loop.stop()
        try:
            await asyncio.wait_for(asyncio.shield(self.task), timeout=STOP_TIMEOUT)
        except TimeoutError:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task

    def status(self) -> RuntimeStatus:
        return RuntimeStatus(
            slug=self.config.slug,
            name=self.config.name,
            notes=len(self.index.paths()),
            read_only_reason=self.read_only_reason,
            warnings=self.warnings,
            sync=self.worker.status() if self.worker else None,
        )
