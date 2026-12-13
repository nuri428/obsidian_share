"""asyncio scheduler for one vault's ``SyncWorker``.

* periodic sync every ``pull_interval`` (the first one runs immediately)
* a burst of MCP commits is coalesced into one sync, ``push_debounce`` seconds after the FIRST
  commit (trailing-edge debouncing would starve the push while writes keep arriving)
* ``kick()`` (webhook, "sync now") runs a sync right away
* consecutive failures back off exponentially up to ``max_backoff``; one success resets it

Blocking git work runs in a thread (``asyncio.to_thread``) so the event loop never stalls.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from concurrent.futures import Executor
from typing import Protocol

from obsidian_share.sync.settings import SyncReport, SyncSettings

log = logging.getLogger(__name__)
DEFAULT_MAX_BACKOFF = 900.0


class _Worker(Protocol):
    def sync_once(self) -> SyncReport: ...

    def record_failure(self, message: str) -> None: ...


class SyncLoop:
    def __init__(
        self,
        worker: _Worker,
        settings: SyncSettings,
        *,
        max_backoff: float = DEFAULT_MAX_BACKOFF,
        executor: Executor | None = None,
    ) -> None:
        if max_backoff <= 0:
            raise ValueError("max_backoff must be positive")
        self.worker = worker
        self.settings = settings  # may be swapped at runtime (hot reload); read each cycle
        self._executor = executor
        self.consecutive_failures = 0
        self._max_backoff = max_backoff
        self._wake: asyncio.Event | None = None
        self._stopping = False
        self._kicked = False
        self._first_pending = True  # the first sync is due immediately once run() starts
        self.cycles_started = 0  # sync cycles begun / ended: lets a caller (and the tests) tell "idle" from "mid-cycle"
        self.cycles_finished = 0
        self._push_due: float | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def idle(self) -> bool:
        """No sync is running and none is waiting to start: not before the first one, not with a kick or a
        scheduled push not yet picked up."""
        return not (self._kicked or self._first_pending or self._push_due is not None) and self.cycles_started == self.cycles_finished

    # ---- thread-safe controls -------------------------------------------------------
    def _signal(self) -> None:
        if self._loop is not None and self._wake is not None:
            try:
                self._loop.call_soon_threadsafe(self._wake.set)
            except RuntimeError:
                # the event loop is already closed (shutdown): nothing left to wake, and a commit
                # that already succeeded must not fail because of it
                log.debug("sync loop is closed; wake-up dropped")

    def notify_commit(self) -> None:
        """Called after the server committed something: schedule a debounced sync."""
        if self._push_due is None:
            self._push_due = time.monotonic() + self.settings.push_debounce
        self._signal()

    def kick(self) -> None:
        """Run a sync as soon as possible (webhook, manual 'sync now')."""
        self._kicked = True
        self._signal()

    async def stop(self) -> None:
        self._stopping = True
        self._signal()

    # ---- main loop --------------------------------------------------------------------
    def _next_pull_delay(self) -> float:
        if self.consecutive_failures == 0:
            return self.settings.pull_interval
        backed_off = self.settings.pull_interval * (2 ** (self.consecutive_failures - 1))
        return min(backed_off, self._max_backoff)

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        next_pull = time.monotonic()  # the first sync runs immediately
        while not self._stopping:
            due = next_pull if self._push_due is None else min(next_pull, self._push_due)
            timeout = max(due - time.monotonic(), 0.0)
            if not (self._kicked or self._stopping):
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=timeout)
            self._wake.clear()
            if self._stopping:
                break
            now = time.monotonic()
            if not (self._kicked or now >= next_pull or (self._push_due is not None and now >= self._push_due)):
                continue  # woken only to recompute the timeout
            self._kicked = False
            self._first_pending = False
            self._push_due = None
            self.cycles_started += 1
            try:
                failed = await self._sync()
            finally:
                self.cycles_finished += 1
            self.consecutive_failures = self.consecutive_failures + 1 if failed else 0
            next_pull = time.monotonic() + self._next_pull_delay()

    async def _sync(self) -> bool:
        running = asyncio.get_running_loop()
        try:
            report = await running.run_in_executor(self._executor, self.worker.sync_once)
        except Exception:
            log.exception("sync worker crashed; will retry")
            try:
                self.worker.record_failure("sync worker crashed unexpectedly; see the server log")
            except Exception:
                log.exception("could not record the crash in the vault status")
            return True
        return report.outcome in {"error", "blocked"}
