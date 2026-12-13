"""Regression tests for the stage-4c security and Python review findings."""

import asyncio
import os
import threading
import time
from pathlib import Path

import pytest

from obsidian_share.cli import build_parser, build_registry
from obsidian_share.sync import gitcmd
from obsidian_share.sync.gitcmd import GitError, GitRunner, redact
from obsidian_share.sync.loop import SyncLoop
from obsidian_share.sync.repo import GitRepo, MassDeleteError
from obsidian_share.sync.settings import SyncReport, SyncSettings
from obsidian_share.sync.worker import SyncBusyError, SyncWorker
from obsidian_share.vault.config import VaultConfig
from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.paths import PathError
from obsidian_share.vault.registry import VaultRegistry
from obsidian_share.vault.runtime import ReadOnlyVaultError, RuntimeClosedError
from obsidian_share.vault.source import SourceError
from obsidian_share.vault.visibility import PublishRules
from tests.integration.gitfixtures import IDENT, clone, commit_push, make_origin, make_runner

PUBLIC = "---\npublish: true\n---\n"
FAST = SyncSettings(pull_interval=0.2, push_debounce=0.05)


@pytest.fixture
def runner(tmp_path: Path) -> GitRunner:
    return make_runner(tmp_path)


@pytest.fixture
def origin(tmp_path: Path, runner: GitRunner) -> Path:
    return make_origin(tmp_path, runner, {"a.md": PUBLIC + "a\n"})


def new_registry(tmp_path: Path, **kw) -> VaultRegistry:
    kw.setdefault("env", {})
    return VaultRegistry(
        data_dir=tmp_path / "data",
        allowed_roots=[tmp_path / "vaults"],
        runner_factory=lambda _slug: make_runner(tmp_path),
        url_validator=lambda url: url,
        secrets_dir=tmp_path / "secrets",
        **kw,
    )


def adopt_dir(tmp_path: Path, runner: GitRunner, origin: Path, name: str = "main") -> Path:
    dest = tmp_path / "vaults" / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    runner.run(None, "clone", "-q", str(origin), str(dest))
    return dest


def local(slug: str, path: Path, **kw) -> VaultConfig:
    kw.setdefault("name", slug.title())
    return VaultConfig(slug=slug, source_type="local", local_path=path, **kw)


def clone_cfg(slug: str, origin: Path, **kw) -> VaultConfig:
    kw.setdefault("name", slug.title())
    return VaultConfig(slug=slug, source_type="clone", git_url=str(origin), **kw)


# ---- H1: the credential host comes from the URL recorded at adoption, never the live config -------
def test_credential_stays_pinned_to_the_adopted_host_when_the_config_is_edited(tmp_path, runner, origin):
    path = adopt_dir(tmp_path, runner, origin)
    runner.run(path, "remote", "set-url", "origin", "https://github.com/me/vault.git")
    registry = new_registry(tmp_path, env={"GIT_PAT_MAIN": "secret-token", "GIT_PAT_ALLOWED_HOSTS": "github.com"})
    runtime = registry.add_blocking(local("main", path))  # note: no git_url configured
    first = runtime.worker._auth()
    assert first is not None and first.host == "github.com"

    runner.run(path, "remote", "set-url", "origin", "https://evil.example.com/x.git")  # attacker edits .git/config
    after = runtime.worker._auth()
    assert after is not None and after.host == "github.com", "the pin must not follow the live config"
    problems = runtime.repo.preflight().problems
    assert any(p.code == "hostile_config" and "원격 URL이 설정된 값과 다릅니다" in p.message for p in problems)
    assert runtime.worker.sync_once().outcome == "blocked"


def test_local_vault_without_a_remote_never_gets_a_credential(tmp_path, runner, origin):
    path = adopt_dir(tmp_path, runner, origin)
    registry = new_registry(tmp_path, env={"GIT_PAT_MAIN": "secret-token"})
    assert registry.add_blocking(local("main", path)).worker._auth() is None  # origin is a file path


# ---- locks: no deadlock inversion, no long freezes ------------------------------------------------
def make_worker(tmp_path, runner, origin, name="srv", **kw):
    path = clone(tmp_path, runner, origin, name)
    repo = GitRepo(runner, path, branch="main", sleep=lambda _s: None)
    index = VaultIndex.build(path, PublishRules())
    worker = SyncWorker(repo, index, kw.pop("settings", SyncSettings()), auth=lambda: None, **kw)
    return path, repo, index, worker


def test_workers_on_one_working_tree_share_a_single_lock(tmp_path, runner, origin):
    _path, repo, index, first = make_worker(tmp_path, runner, origin)
    second = SyncWorker(repo, index, SyncSettings(), auth=lambda: None)
    assert first._op_lock is second._op_lock


def test_commit_fails_fast_with_busy_instead_of_freezing(tmp_path, runner, origin):
    path, _repo, _index, worker = make_worker(tmp_path, runner, origin)
    (path / "n.md").write_text(PUBLIC + "x\n")
    held, release = threading.Event(), threading.Event()

    def hog() -> None:
        with worker._op_lock:
            held.set()
            release.wait(10)

    thread = threading.Thread(target=hog)
    thread.start()
    held.wait(5)
    started = time.monotonic()
    with pytest.raises(SyncBusyError):
        worker.commit(["n.md"], "busy", timeout=0.2)
    assert time.monotonic() - started < 2
    release.set()
    thread.join(5)
    assert worker.commit(["n.md"], "now free", timeout=5) is not None


def test_the_retry_backoff_sleep_does_not_hold_the_commit_lock(tmp_path, runner, origin):
    """A rejected push used to sleep for the whole backoff while holding the lock that MCP
    commits need, freezing writers (and the event loop if they ran on it)."""
    path = clone(tmp_path, runner, origin, "srv")
    repo = GitRepo(runner, path, branch="main", sleep=lambda _s: None)
    index = VaultIndex.build(path, PublishRules())
    committed: list[object] = []
    worker: SyncWorker

    def sleep(_seconds: float) -> None:
        (path / "during.md").write_text(PUBLIC + "committed while the worker sleeps\n")
        committed.append(worker.commit(["during.md"], "during backoff", timeout=1.0))

    worker = SyncWorker(repo, index, SyncSettings(), auth=lambda: None, sleep=sleep)
    (path / "n.md").write_text(PUBLIC + "x\n")
    worker.commit(["n.md"], "n")
    real_push, calls = repo.push, []

    def push(auth=None):
        calls.append(1)
        from obsidian_share.sync.repo import PushResult

        return PushResult("rejected", detail="scripted") if len(calls) == 1 else real_push(auth)

    repo.push = push  # type: ignore[method-assign]
    worker.sync_once()
    assert committed and committed[0] is not None


def test_commit_can_run_the_write_inside_the_locks(tmp_path, runner, origin):
    path, _repo, index, worker = make_worker(tmp_path, runner, origin)
    order: list[str] = []

    def write() -> None:
        order.append("write")
        (path / "w.md").write_text(PUBLIC + "written under the lock\n")

    sha = worker.commit(["w.md"], "write+commit", write=write)
    assert sha and order == ["write"] and "w.md" in index.paths()


# ---- runtime lifecycle: closed / disabled / allowed paths ---------------------------------------------
async def test_a_stopped_runtime_refuses_commits_and_so_does_a_replaced_one(tmp_path, runner, origin):
    registry = new_registry(tmp_path)
    registry.add_blocking(local("main", adopt_dir(tmp_path, runner, origin), sync=FAST))
    await registry.start()
    old = registry.get("main")
    await registry.replace(local("main", old.root, sync=FAST, name="Again"))
    (old.root / "late.md").write_text(PUBLIC + "x\n")
    with pytest.raises(RuntimeClosedError):
        old.commit(["late.md"], "from a stale handle")
    await registry.stop()
    with pytest.raises(RuntimeClosedError):
        registry.get("main").commit(["late.md"], "after shutdown")
    await registry.start()  # restartable: the runtime is writable again
    assert registry.get("main").commit(["late.md"], "after restart") is not None
    await registry.stop()


def test_disabled_vaults_do_not_commit(tmp_path, runner, origin):
    runtime = new_registry(tmp_path).add_blocking(local("main", adopt_dir(tmp_path, runner, origin), enabled=False))
    (runtime.root / "n.md").write_text(PUBLIC + "x\n")
    with pytest.raises(ReadOnlyVaultError):
        runtime.commit(["n.md"], "x")


@pytest.mark.parametrize("bad", [".github/workflows/x.yml", ".gitattributes", ".gitmodules", "scripts/run.sh", "notes", "a.txt"])
def test_runtime_commit_only_accepts_markdown_notes(tmp_path, runner, origin, bad):
    runtime = new_registry(tmp_path).add_blocking(local("main", adopt_dir(tmp_path, runner, origin)))
    target = runtime.root / bad
    target.parent.mkdir(parents=True, exist_ok=True)
    if bad != "notes":
        target.write_text("x")
    with pytest.raises(PathError):
        runtime.commit([bad], "sneak")
    assert runtime.repo.unpushed() == 0


async def test_disabled_vaults_do_not_run_a_loop(tmp_path, runner, origin):
    registry = new_registry(tmp_path)
    registry.add_blocking(local("main", adopt_dir(tmp_path, runner, origin), enabled=False, sync=FAST))
    await registry.start()
    assert registry.get("main").task is None
    await registry.stop()


# ---- registry races --------------------------------------------------------------------------------
async def test_concurrent_replaces_leave_exactly_one_live_loop(tmp_path, runner, origin):
    registry = new_registry(tmp_path)
    registry.add_blocking(local("main", adopt_dir(tmp_path, runner, origin), sync=FAST))
    await registry.start()
    root = registry.get("main").root
    created = await asyncio.gather(*(registry.replace(local("main", root, sync=FAST, name=f"N{i}")) for i in range(4)))
    live = registry.get("main")
    assert live in created
    running = [r for r in created if r.task is not None and not r.task.done()]
    assert running == [live], "every superseded runtime must be stopped"
    await registry.remove("main")
    await asyncio.sleep(0.1)
    assert all(r.task is None or r.task.done() for r in created)
    await registry.stop()


async def test_replace_racing_remove_does_not_resurrect_the_vault(tmp_path, runner, origin):
    registry = new_registry(tmp_path)
    registry.add_blocking(local("main", adopt_dir(tmp_path, runner, origin), sync=FAST))
    await registry.start()
    root = registry.get("main").root
    replaced = asyncio.create_task(registry.replace(local("main", root, sync=FAST, name="X")))
    await registry.remove("main")
    with pytest.raises(KeyError):
        await replaced  # queued behind the remove: it must be refused, not applied
    assert registry.get("main") is None, "a replace that raced a remove must not bring the vault back"
    await registry.stop()


@pytest.mark.asyncio
async def test_replace_still_works_for_a_vault_that_failed_to_load_earlier(tmp_path, runner, origin):
    """update_source uses replace() as an upsert to retry a vault that is not registered: that must keep working."""
    registry = new_registry(tmp_path)
    await registry.start()
    assert registry.get("main") is None
    runtime = await registry.replace(local("main", adopt_dir(tmp_path, runner, origin), sync=FAST))
    assert registry.get("main") is runtime
    await registry.remove("main")
    again = await registry.replace(local("main", runtime.root, sync=FAST))  # AFTER the remove finished: allowed
    assert registry.get("main") is again
    await registry.stop()


async def test_two_concurrent_adds_of_one_clone_vault_never_destroy_the_clone(tmp_path, origin):
    registry = new_registry(tmp_path)
    results = await asyncio.gather(
        registry.add(clone_cfg("main", origin)), registry.add(clone_cfg("main", origin)), return_exceptions=True
    )
    assert sum(isinstance(r, Exception) for r in results) == 1
    assert all(isinstance(r, ValueError) for r in results if isinstance(r, Exception))
    runtime = registry.get("main")
    assert (runtime.root / "a.md").exists() and runtime.index.paths() == ["a.md"]


def test_a_build_already_in_progress_rejects_a_second_build_of_the_slug(tmp_path, runner, origin):
    registry = new_registry(tmp_path)
    started, proceed = threading.Event(), threading.Event()
    original = registry._runner_factory

    def slow_factory(slug):
        started.set()
        proceed.wait(10)
        return original(slug)

    registry._runner_factory = slow_factory
    first = threading.Thread(target=lambda: registry.build(clone_cfg("main", origin)))
    first.start()
    started.wait(5)
    with pytest.raises(ValueError, match="already being loaded"):
        registry.build(clone_cfg("main", origin))
    proceed.set()
    first.join(30)


def test_failed_loads_are_remembered_for_the_dashboard_and_cleared_on_success(tmp_path, runner, origin):
    registry = new_registry(tmp_path)
    with pytest.raises(SourceError):
        registry.add_blocking(local("main", tmp_path / "vaults" / "missing"))
    assert "볼트 디렉터리가 없습니다" in registry.failures()["main"]
    assert registry.runtimes() == []
    registry.add_blocking(local("main", adopt_dir(tmp_path, runner, origin)))
    assert "main" not in registry.failures()


def test_overlapping_vault_roots_are_rejected(tmp_path, runner, origin):
    registry = new_registry(tmp_path)
    outer = adopt_dir(tmp_path, runner, origin, "outer")
    registry.add_blocking(local("outer", outer))
    nested = outer / "inner"
    nested.mkdir()
    with pytest.raises(ValueError, match="overlap"):
        registry.add_blocking(local("inner", nested))
    with pytest.raises(ValueError):
        registry.add_blocking(local("again", outer))


async def test_one_failing_stop_does_not_skip_the_others(tmp_path, runner, origin, caplog):
    registry = new_registry(tmp_path)
    registry.add_blocking(local("one", adopt_dir(tmp_path, runner, origin, "one"), sync=FAST))
    registry.add_blocking(local("two", adopt_dir(tmp_path, runner, origin, "two"), sync=FAST))
    await registry.start()

    async def boom() -> None:
        raise RuntimeError("stop failed")

    registry.get("one").stop = boom  # type: ignore[method-assign]
    await registry.stop()
    assert registry.get("two").task.done()


# ---- clone staging ------------------------------------------------------------------------------------
def test_a_clone_that_loses_the_race_leaves_the_winners_directory_alone(tmp_path, origin):
    registry = new_registry(tmp_path)
    dest = tmp_path / "data" / "vaults" / "main"
    real_factory = registry._runner_factory

    def racing_factory(slug):
        runner = real_factory(slug)
        original_run = runner.run

        def run(repo, *args, **kwargs):
            result = original_run(repo, *args, **kwargs)
            if args and args[0] == "clone" and not dest.exists():  # another builder finishes first
                (dest / ".git").mkdir(parents=True)
                (dest / "winner.md").write_text(PUBLIC + "i won\n")
            return result

        runner.run = run  # type: ignore[method-assign]
        return runner

    registry._runner_factory = racing_factory
    registry.add_blocking(clone_cfg("main", origin))
    assert (dest / "winner.md").read_text().endswith("i won\n")
    assert not list((tmp_path / "data" / "vaults").glob(".clone-*")), "staging directories are cleaned up"


def test_a_failed_clone_cleans_its_staging_dir_and_touches_nothing_else(tmp_path, origin):
    registry = new_registry(tmp_path)
    keep = tmp_path / "data" / "vaults" / "other"
    keep.mkdir(parents=True)
    (keep / "precious.md").write_text("keep")
    with pytest.raises(SourceError):
        registry.add_blocking(clone_cfg("main", tmp_path / "missing.git"))
    assert (keep / "precious.md").exists()
    assert not list((tmp_path / "data" / "vaults").glob(".clone-*"))


def test_a_symlinked_clone_destination_is_refused(tmp_path, origin):
    registry = new_registry(tmp_path)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (tmp_path / "data" / "vaults").mkdir(parents=True)
    (tmp_path / "data" / "vaults" / "main").symlink_to(target)
    with pytest.raises(SourceError):
        registry.add_blocking(clone_cfg("main", origin))
    assert not list(target.iterdir())


# ---- truncated git output must never silently hide changes ---------------------------------------------
def test_oversized_git_output_is_an_error_not_a_silent_truncation(tmp_path, runner, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    runner.run(repo, "init", "-q")
    for i in range(30):
        (repo / f"file-{i}.md").write_text("x")
    monkeypatch.setattr(gitcmd, "MAX_OUTPUT_CHARS", 50)
    with pytest.raises(GitError, match="size limit"):
        runner.run(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")


def test_an_incomplete_diff_triggers_a_full_rescan_instead_of_a_stale_index(tmp_path, runner, origin):
    _path, repo, index, worker = make_worker(tmp_path, runner, origin)
    plugin = clone(tmp_path, runner, origin, "plugin")
    commit_push(runner, plugin, "unpublish-me.md", PUBLIC + "x\n")
    worker.sync_once()
    assert "unpublish-me.md" in index.paths()
    runner.run(plugin, "rm", "-q", "--", "unpublish-me.md")
    runner.run(plugin, *IDENT, "commit", "-qm", "remove", "--no-verify")
    runner.run(plugin, "push", "-q", "origin", "main")

    def too_big(*_a, **_k):
        raise GitError("git output exceeded the size limit")

    repo.diff_names = too_big  # type: ignore[method-assign]
    worker.sync_once()
    assert "unpublish-me.md" not in index.paths(), "the removed note must not stay published"


def test_external_mode_falls_back_to_a_rescan_when_the_old_head_is_unreachable(tmp_path, runner, origin):
    _path, repo, index, worker = make_worker(tmp_path, runner, origin, settings=SyncSettings(sync_owner="external"))
    plugin = clone(tmp_path, runner, origin, "plugin")
    commit_push(runner, plugin, "ext.md", PUBLIC + "x\n")
    runner.run(repo.path, *IDENT, "pull", "-q", "--ff-only", "origin", "main")
    worker._last_head = "0" * 40  # history was rewritten / gc'ed: diff cannot work
    assert worker.sync_once().outcome == "synced"
    assert "ext.md" in index.paths() and worker._last_head != "0" * 40


# ---- mass deletion guard ---------------------------------------------------------------------------------
def big_vault(tmp_path, runner):
    origin = make_origin(tmp_path, runner, {**{f"keep{i}.md": f"{i}\n" for i in range(5)}, **{f"notes/n{i}.md": f"{i}\n" for i in range(20)}})
    return origin


def test_committing_the_deletion_of_most_of_a_vault_is_refused(tmp_path, runner):
    origin = big_vault(tmp_path, runner)
    path = clone(tmp_path, runner, origin, "srv")
    repo = GitRepo(runner, path, branch="main", sleep=lambda _s: None)
    for child in (path / "notes").iterdir():
        child.unlink()
    (path / "notes").rmdir()
    before = runner.run(path, "rev-parse", "HEAD").stdout
    with pytest.raises(MassDeleteError):
        repo.commit_paths(["notes"], "oops: a failed mount looks like deleting everything")
    assert runner.run(path, "rev-parse", "HEAD").stdout == before
    assert runner.run(path, "diff", "--cached", "--name-only").stdout.strip() == "", "nothing may stay staged"


def test_normal_deletions_and_small_vaults_are_not_blocked(tmp_path, runner):
    origin = big_vault(tmp_path, runner)
    path = clone(tmp_path, runner, origin, "srv")
    repo = GitRepo(runner, path, branch="main", sleep=lambda _s: None)
    (path / "notes" / "n0.md").unlink()
    assert repo.commit_paths(["notes/n0.md"], "delete one") is not None
    (tmp_path / "t").mkdir()
    tiny = make_origin(tmp_path / "t", runner, {"x.md": "x\n", "y.md": "y\n"})
    small = clone(tmp_path, runner, tiny, "small")
    small_repo = GitRepo(runner, small, branch="main", sleep=lambda _s: None)
    (small / "x.md").unlink()
    (small / "y.md").unlink()
    assert small_repo.commit_paths(["x.md", "y.md"], "tiny vault housekeeping") is not None


# ---- external edits: uncommitted Obsidian saves must reach the index ---------------------------------------
@pytest.mark.parametrize("owner", ["server", "external"])
def test_uncommitted_working_tree_edits_are_reindexed_and_reverts_too(tmp_path, runner, origin, owner):
    path, _repo, index, worker = make_worker(tmp_path, runner, origin, settings=SyncSettings(sync_owner=owner))
    assert "hello" not in index.get("a.md").text
    (path / "a.md").write_text(PUBLIC + "edited in Obsidian, not committed\n")
    worker.sync_once()
    assert "edited in Obsidian" in index.get("a.md").text
    (path / "fresh.md").write_text(PUBLIC + "brand new, untracked\n")
    worker.sync_once()
    assert "fresh.md" in index.paths()
    runner.run(path, "checkout", "--", "a.md")  # the user reverts
    (path / "fresh.md").unlink()
    worker.sync_once()
    assert "edited in Obsidian" not in index.get("a.md").text and "fresh.md" not in index.paths()


def test_an_unchanged_dirty_file_does_not_republish_a_snapshot_every_cycle(tmp_path, runner, origin):
    path, _repo, index, worker = make_worker(tmp_path, runner, origin)
    (path / "a.md").write_text(PUBLIC + "dirty\n")
    worker.sync_once()
    version = index.version
    for _ in range(3):
        worker.sync_once()
    assert index.version == version
    (path / "a.md").write_text(PUBLIC + "dirty, and still being typed\n")
    worker.sync_once()
    assert index.version != version and "still being typed" in index.get("a.md").text


# ---- status visibility, hot reload, executor, signalling -----------------------------------------------------
def test_a_crash_is_visible_in_the_status(tmp_path, runner, origin):
    _path, _repo, _index, worker = make_worker(tmp_path, runner, origin)
    worker.record_failure("sync worker crashed unexpectedly")
    assert worker.status().state == "error" and "crashed" in worker.status().last_error


class RecordingWorker:
    def __init__(self, fail: bool = False) -> None:
        self.threads: list[str] = []
        self.failures: list[str] = []
        self.fail = fail

    def sync_once(self) -> SyncReport:
        self.threads.append(threading.current_thread().name)
        if self.fail:
            raise RuntimeError("boom")
        return SyncReport("synced")

    def record_failure(self, message: str) -> None:
        self.failures.append(message)


async def test_loop_uses_the_supplied_executor_and_reports_crashes():
    from concurrent.futures import ThreadPoolExecutor

    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="vault-sync")
    worker = RecordingWorker(fail=True)
    loop = SyncLoop(worker, SyncSettings(pull_interval=0.05), executor=pool, max_backoff=0.1)
    task = asyncio.create_task(loop.run())
    await asyncio.sleep(0.4)
    await loop.stop()
    await asyncio.wait_for(task, 5)
    pool.shutdown()
    assert worker.threads and all(name.startswith("vault-sync") for name in worker.threads)
    assert worker.failures and "crashed" in worker.failures[0]


def test_signalling_a_loop_that_has_already_exited_is_harmless():
    worker = RecordingWorker()
    loop = SyncLoop(worker, SyncSettings(pull_interval=3600))

    async def run_briefly() -> None:
        task = asyncio.create_task(loop.run())
        await asyncio.sleep(0.05)
        await loop.stop()
        await task

    asyncio.run(run_briefly())  # the event loop is closed afterwards
    loop.notify_commit()
    loop.kick()


async def test_settings_can_be_reconfigured_without_rebuilding_the_index(tmp_path, runner, origin):
    registry = new_registry(tmp_path)
    runtime = registry.add_blocking(local("main", adopt_dir(tmp_path, runner, origin), sync=SyncSettings(pull_interval=3600)))
    await registry.start()
    index, snapshot_before = runtime.index, runtime.index.snapshot()
    registry.reconfigure("main", SyncSettings(pull_interval=0.1, push_debounce=0.05))
    assert runtime.index is index and runtime.index.snapshot() is snapshot_before
    assert runtime.worker.settings.pull_interval == 0.1 and runtime.loop.settings.pull_interval == 0.1
    assert runtime.config.sync.pull_interval == 0.1
    await registry.stop()
    with pytest.raises(KeyError):
        registry.reconfigure("nope", SyncSettings())


# ---- log hygiene ----------------------------------------------------------------------------------------------
def test_control_characters_from_a_hostile_remote_are_stripped_before_logging():
    hostile = "remote: ok\x1b[2J\x1b[31mFAKE LOG LINE\r\n2026-01-01 INFO forged\x00 entry"
    cleaned = redact(hostile)
    assert "\x1b" not in cleaned and "\x00" not in cleaned and "\r" not in cleaned
    assert "FAKE LOG LINE" in cleaned  # text is kept, only control characters go


# ---- CLI ----------------------------------------------------------------------------------------------------------
def test_cli_exits_with_a_message_instead_of_a_traceback_on_source_errors(tmp_path, monkeypatch):
    from obsidian_share import cli

    vault = tmp_path / "vaults" / "demo"
    vault.mkdir(parents=True)
    args = build_parser().parse_args(["serve", "--vault", str(vault), "--sync", "--data-dir", str(tmp_path / "data")])

    def boom(self, config):
        raise SourceError("the vault path is outside the allowed directories")

    monkeypatch.setattr(cli.VaultRegistry, "add_blocking", boom)
    with pytest.raises(SystemExit) as info:
        build_registry(args)
    assert "outside the allowed directories" in str(info.value)
    assert os.fspath(tmp_path) not in str(info.value)
