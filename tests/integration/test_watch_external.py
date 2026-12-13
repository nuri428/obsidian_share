"""watch_external end to end: setting -> database -> runtime -> index -> public site (stage 11)."""

import asyncio
import re
import time
from pathlib import Path

import pytest

from obsidian_share.sync.settings import SyncSettings
from obsidian_share.vault.registry import VaultRegistry
from tests.integration.gitfixtures import make_origin
from tests.integration.test_admin_vaults import SYNC, Console
from tests.integration.test_registry import adopt_dir, local, registry, runner  # noqa: F401 - fixtures

PUBLIC = "---\npublish: true\n---\n"
SLOW_SYNC = {"pull_interval": 3600.0}  # the periodic sync must NOT be what delivers the change


def wait_for(condition, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


async def settle(runtime, timeout: float = 25.0) -> None:
    """Wait until the vault's sync loop is idle: nothing running and no kick waiting to run. A negative
    check ("the watcher is off, so the file is NOT indexed") is only meaningful after this, otherwise the
    sync cycle itself, not the watcher, is what would index the file."""
    loop = runtime.loop
    assert loop is not None
    stable = 0

    def quiet() -> bool:
        nonlocal stable
        stable = stable + 1 if loop.idle else 0
        return stable >= 3  # idle on three consecutive polls: not just between two cycles

    assert await asyncio.to_thread(wait_for, quiet, timeout), "the sync loop never became idle"


async def wait_until_watching(runtime, path: Path, timeout: float = 25.0) -> None:
    """Probe until the OS watcher really delivers an event (a fixed sleep races with how long it takes to arm
    under load); the probes are removed again so the test sees a clean vault."""
    deadline = time.monotonic() + timeout
    probes: list[str] = []
    try:
        n = 0
        while time.monotonic() < deadline:
            n += 1
            name = f"probe-{n}.md"
            probes.append(name)
            (path / name).write_text(PUBLIC, encoding="utf-8")
            if await asyncio.to_thread(wait_for, lambda name=name: runtime.index.snapshot().get(name) is not None, 0.8):
                return
        raise AssertionError("the file watcher never delivered an event")
    finally:
        for name in probes:
            (path / name).unlink(missing_ok=True)
        await asyncio.to_thread(wait_for, lambda: all(runtime.index.snapshot().get(n) is None for n in probes), 5.0)


@pytest.fixture
def origin(tmp_path: Path, runner):  # noqa: F811
    return make_origin(tmp_path, runner, {"a.md": PUBLIC + "hello\n"})


async def started(registry: VaultRegistry, tmp_path: Path, runner, origin, **sync):  # noqa: F811
    path = adopt_dir(tmp_path, runner, origin)
    runtime = await registry.add(local("main", path, sync=SyncSettings(**SLOW_SYNC, **sync)))
    await registry.start()
    # the sync loop runs one cycle right after start: let it finish, or IT (not the watcher, or its absence)
    # would be what picks up the file the test writes next
    await settle(runtime)
    if sync.get("watch_external"):
        await wait_until_watching(runtime, path)
    return runtime, path


@pytest.mark.asyncio
async def test_with_watch_external_an_edit_in_the_app_appears_without_waiting_for_a_sync(registry, runner, origin, tmp_path):  # noqa: F811
    runtime, path = await started(registry, tmp_path, runner, origin, watch_external=True)
    watcher = runtime.watcher
    assert watcher is not None and watcher.running
    (path / "typed-in-obsidian.md").write_text(PUBLIC + "# Typed\nfresh\n", encoding="utf-8")
    assert await asyncio.to_thread(wait_for, lambda: runtime.index.snapshot().get("typed-in-obsidian.md") is not None)
    await registry.stop()
    assert not watcher.running and runtime.watcher is None


@pytest.mark.asyncio
async def test_without_it_the_same_edit_waits_for_the_next_sync(registry, runner, origin, tmp_path):  # noqa: F811
    """The negative control: nothing but the watcher can explain the previous test."""
    runtime, path = await started(registry, tmp_path, runner, origin, watch_external=False)
    assert runtime.watcher is None
    (path / "typed-in-obsidian.md").write_text(PUBLIC + "# Typed\n", encoding="utf-8")
    await asyncio.sleep(2.0)
    assert runtime.index.snapshot().get("typed-in-obsidian.md") is None
    await registry.stop()


@pytest.mark.asyncio
async def test_it_works_for_a_vault_whose_background_sync_is_switched_off_and_for_read_only_vaults(registry, runner, origin, tmp_path):  # noqa: F811
    path = adopt_dir(tmp_path, runner, origin)
    runtime = await registry.add(local("main", path, auto_sync=False, sync=SyncSettings(watch_external=True)))
    await registry.start()
    await wait_until_watching(runtime, path)
    (path / "n.md").write_text(PUBLIC, encoding="utf-8")
    assert await asyncio.to_thread(wait_for, lambda: runtime.index.snapshot().get("n.md") is not None)
    await registry.stop()


@pytest.mark.asyncio
async def test_toggling_it_in_the_console_takes_effect_on_the_running_vault(registry, runner, origin, tmp_path):  # noqa: F811
    runtime, path = await started(registry, tmp_path, runner, origin, watch_external=False)
    assert runtime.watcher is None
    registry.reconfigure("main", SyncSettings(**SLOW_SYNC, watch_external=True))
    assert runtime.watcher is not None and runtime.watcher.running
    await wait_until_watching(runtime, path)
    (path / "now-watched.md").write_text(PUBLIC, encoding="utf-8")
    assert await asyncio.to_thread(wait_for, lambda: runtime.index.snapshot().get("now-watched.md") is not None)
    await settle(runtime)  # a cycle kicked by the previous toggle may still be running
    registry.reconfigure("main", SyncSettings(**SLOW_SYNC, watch_external=False))
    assert runtime.watcher is None
    # changing settings KICKS the sync loop (one immediate cycle): let it finish, or that cycle, not the
    # absence of a watcher, would be what indexes the next file
    await settle(runtime)
    (path / "no-longer-watched.md").write_text(PUBLIC, encoding="utf-8")
    await asyncio.sleep(1.5)
    assert runtime.index.snapshot().get("no-longer-watched.md") is None
    await registry.stop()


@pytest.mark.asyncio
async def test_a_disabled_vault_is_not_watched_and_stopping_leaves_no_thread_behind(registry, runner, origin, tmp_path):  # noqa: F811
    import threading

    runtime, _ = await started(registry, tmp_path, runner, origin, watch_external=True)
    await registry.set_enabled("main", False)
    assert runtime.watcher is None or not runtime.watcher.running
    await registry.stop()
    assert [t.name for t in threading.enumerate() if t.name.startswith("watch-main")] == []


@pytest.mark.asyncio
async def test_a_hot_reload_moves_the_watching_to_the_new_runtime(registry, runner, origin, tmp_path):  # noqa: F811
    runtime, path = await started(registry, tmp_path, runner, origin, watch_external=True)
    old_watcher = runtime.watcher
    new = await registry.replace(local("main", path, sync=SyncSettings(**SLOW_SYNC, watch_external=True)))
    assert old_watcher is not None and not old_watcher.running and runtime.watcher is None
    assert new.watcher is not None and new.watcher.running
    await wait_until_watching(new, path)
    (path / "after-reload.md").write_text(PUBLIC, encoding="utf-8")
    assert await asyncio.to_thread(wait_for, lambda: new.index.snapshot().get("after-reload.md") is not None)
    await registry.stop()


# --- the console ---------------------------------------------------------------------------------------------
@pytest.fixture
def console_watchers(request):
    """Console tests that switch watching on start a REAL file watcher thread in the app's registry; nothing
    else stops it, and a leaked ``watch-main`` thread fails an unrelated test that runs later in the process."""
    consoles: list[Console] = []

    def release() -> None:
        for con in consoles:
            runtime = con.registry.get("main")
            if runtime is not None:
                runtime._stop_watcher()

    request.addfinalizer(release)
    return consoles


def test_the_console_saves_the_setting_and_shows_it(tmp_path, console_watchers):
    con = Console(tmp_path)
    console_watchers.append(con)
    assert con.create("main", path=con.make_vault_dir("main")).status_code == 303
    assert con.rows()[0].watch_external is False
    page = con.admin.get("/admin/vaults/main").text
    assert 'name="watch_external"' in page and "Obsidian" in page
    assert con.post(con.admin, "/admin/vaults/main/sync-settings", {**SYNC, "watch_external": "on"}).status_code == 303
    assert con.rows()[0].watch_external is True
    assert con.registry.get("main").config.sync.watch_external is True
    assert re.search(r'name="watch_external"\s+checked', con.admin.get("/admin/vaults/main").text), "the box shows the saved value"
    assert con.post(con.admin, "/admin/vaults/main/sync-settings", SYNC).status_code == 303
    assert con.rows()[0].watch_external is False
    assert not re.search(r'name="watch_external"\s+checked', con.admin.get("/admin/vaults/main").text)
    assert any(a.action == "vault.sync_updated" and "watch_external" in (a.detail or {}).get("fields", []) for a in con.audit())


def test_operators_may_toggle_it_since_it_cannot_widen_what_is_published_or_touch_git(tmp_path, console_watchers):
    con = Console(tmp_path)
    console_watchers.append(con)
    con.create("main", path=con.make_vault_dir("main"))
    ops = con.operator()
    assert con.post(ops, "/admin/vaults/main/sync-settings", {**SYNC, "watch_external": "on"}).status_code == 303
    assert con.rows()[0].watch_external is True


@pytest.mark.asyncio
async def test_a_vault_that_starts_disabled_is_never_watched_even_with_the_setting_on(registry, runner, origin, tmp_path):  # noqa: F811
    path = adopt_dir(tmp_path, runner, origin)
    runtime = await registry.add(local("main", path, enabled=False, sync=SyncSettings(**SLOW_SYNC, watch_external=True)))
    await registry.start()
    assert runtime.watcher is None
    registry.reconfigure("main", SyncSettings(**SLOW_SYNC, watch_external=True))
    assert runtime.watcher is None, "changing settings must not wake a disabled vault"
    await registry.stop()
