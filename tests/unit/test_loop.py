"""SyncLoop scheduling with a fake worker (no git): intervals, debounce, kick, backoff."""

import asyncio
import time

import pytest

from obsidian_share.sync.loop import SyncLoop
from obsidian_share.sync.settings import SyncReport, SyncSettings


class FakeWorker:
    def __init__(self, outcomes: list[str] | None = None) -> None:
        self.calls: list[float] = []
        self.outcomes = list(outcomes or [])
        self._push_requested = False

    def sync_once(self) -> SyncReport:
        self.calls.append(time.monotonic())
        self._push_requested = False
        return SyncReport(self.outcomes.pop(0) if self.outcomes else "synced")

    def push_requested(self) -> bool:
        return self._push_requested


async def run_for(loop: SyncLoop, seconds: float) -> None:
    task = asyncio.create_task(loop.run())
    await asyncio.sleep(seconds)
    await loop.stop()
    await asyncio.wait_for(task, timeout=5)


async def test_pulls_immediately_then_on_every_interval():
    worker = FakeWorker()
    await run_for(SyncLoop(worker, SyncSettings(pull_interval=0.1)), 0.55)
    assert 4 <= len(worker.calls) <= 7
    assert worker.calls[1] - worker.calls[0] >= 0.09


async def test_stop_is_prompt_even_with_a_long_interval():
    worker = FakeWorker()
    started = time.monotonic()
    await run_for(SyncLoop(worker, SyncSettings(pull_interval=3600)), 0.1)
    assert time.monotonic() - started < 6 and len(worker.calls) == 1


async def test_commit_notification_triggers_one_debounced_sync():
    worker = FakeWorker()
    loop = SyncLoop(worker, SyncSettings(pull_interval=3600, push_debounce=0.2))
    task = asyncio.create_task(loop.run())
    await asyncio.sleep(0.05)
    assert len(worker.calls) == 1  # the initial sync
    for _ in range(5):  # a burst of MCP writes
        worker._push_requested = True
        loop.notify_commit()
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.05)
    assert len(worker.calls) == 1, "must wait for the debounce window"
    await asyncio.sleep(0.3)
    assert len(worker.calls) == 2, "the burst is coalesced into a single sync"
    await loop.stop()
    await asyncio.wait_for(task, timeout=5)


async def test_debounce_is_measured_from_the_first_commit_not_the_last():
    worker = FakeWorker()
    loop = SyncLoop(worker, SyncSettings(pull_interval=3600, push_debounce=0.25))
    task = asyncio.create_task(loop.run())
    await asyncio.sleep(0.05)
    first = time.monotonic()
    for _ in range(20):  # constant writes would starve a trailing-edge debounce forever
        worker._push_requested = True
        loop.notify_commit()
        await asyncio.sleep(0.03)
    assert len(worker.calls) >= 2 and worker.calls[1] - first < 0.5
    await loop.stop()
    await asyncio.wait_for(task, timeout=5)


async def test_kick_syncs_immediately():
    worker = FakeWorker()
    loop = SyncLoop(worker, SyncSettings(pull_interval=3600))
    task = asyncio.create_task(loop.run())
    await asyncio.sleep(0.05)
    loop.kick()
    await asyncio.sleep(0.1)
    assert len(worker.calls) == 2
    await loop.stop()
    await asyncio.wait_for(task, timeout=5)


async def test_consecutive_failures_back_off_and_success_resets():
    worker = FakeWorker(["error", "error", "error", "synced"])
    loop = SyncLoop(worker, SyncSettings(pull_interval=0.05), max_backoff=10)
    await run_for(loop, 0.9)
    gaps = [b - a for a, b in zip(worker.calls, worker.calls[1:], strict=False)]
    assert gaps[0] < gaps[1] < gaps[2], gaps
    assert loop.consecutive_failures in (0, 1)


async def test_backoff_is_capped():
    worker = FakeWorker(["error"] * 50)
    loop = SyncLoop(worker, SyncSettings(pull_interval=0.05), max_backoff=0.2)
    await run_for(loop, 1.0)
    gaps = [b - a for a, b in zip(worker.calls, worker.calls[1:], strict=False)]
    assert max(gaps) < 0.45


async def test_a_crashing_sync_does_not_kill_the_loop():
    class Crashy(FakeWorker):
        def sync_once(self) -> SyncReport:
            self.calls.append(time.monotonic())
            if len(self.calls) == 1:
                raise RuntimeError("boom")
            return SyncReport("synced")

    worker = Crashy()
    await run_for(SyncLoop(worker, SyncSettings(pull_interval=0.05), max_backoff=0.1), 0.6)
    assert len(worker.calls) >= 3


async def test_kick_and_notify_before_run_are_safe():
    worker = FakeWorker()
    loop = SyncLoop(worker, SyncSettings(pull_interval=3600))
    loop.kick()
    loop.notify_commit()
    await run_for(loop, 0.1)
    assert len(worker.calls) >= 1


@pytest.mark.parametrize("bad", [0, -1])
def test_max_backoff_validated(bad):
    with pytest.raises(ValueError):
        SyncLoop(FakeWorker(), SyncSettings(), max_backoff=bad)


async def test_idle_means_nothing_running_and_no_kick_waiting():
    import threading

    gate = threading.Event()

    class SlowWorker(FakeWorker):
        def sync_once(self) -> SyncReport:
            gate.wait(timeout=5)
            return super().sync_once()

    loop = SyncLoop(SlowWorker(), SyncSettings(pull_interval=3600))
    assert not loop.idle, "the first sync is due as soon as the loop runs: not idle before it"
    task = asyncio.create_task(loop.run())
    for _ in range(500):
        if loop.cycles_started == 1:
            break
        await asyncio.sleep(0.01)
    assert loop.cycles_started == 1 and loop.cycles_finished == 0 and not loop.idle, "mid-cycle is not idle"
    gate.set()
    for _ in range(500):
        if loop.idle:
            break
        await asyncio.sleep(0.01)
    assert loop.idle and loop.cycles_finished == 1
    loop.kick()
    assert not loop.idle, "a kick that has not run yet counts as work waiting, even before the loop wakes up"
    for _ in range(500):
        if loop.idle and loop.cycles_finished == 2:
            break
        await asyncio.sleep(0.01)
    assert loop.idle and loop.cycles_finished == 2
    await loop.stop()
    await asyncio.wait_for(task, timeout=5)


async def test_a_scheduled_push_is_work_waiting_so_the_loop_is_not_idle():
    worker = FakeWorker()
    loop = SyncLoop(worker, SyncSettings(pull_interval=3600, push_debounce=0.2))
    task = asyncio.create_task(loop.run())
    for _ in range(500):
        if loop.idle:
            break
        await asyncio.sleep(0.01)
    assert loop.idle and len(worker.calls) == 1
    worker._push_requested = True
    loop.notify_commit()
    assert not loop.idle, "a debounced sync is due: not idle, even though nothing is running right now"
    for _ in range(1000):
        if loop.idle and len(worker.calls) == 2:
            break
        await asyncio.sleep(0.01)
    assert loop.idle and len(worker.calls) == 2
    await loop.stop()
    await asyncio.wait_for(task, timeout=5)
