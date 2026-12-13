"""VaultRegistry / VaultRuntime against real repositories."""

import asyncio
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from obsidian_share.app import create_app
from obsidian_share.core.slug import SlugError
from obsidian_share.sync.gitcmd import GitRunner
from obsidian_share.sync.settings import SyncSettings
from obsidian_share.vault.config import VaultConfig
from obsidian_share.vault.registry import VaultRegistry
from obsidian_share.vault.runtime import ReadOnlyVaultError
from obsidian_share.vault.source import SourceError
from obsidian_share.web.registry_site import RegistrySiteProvider
from obsidian_share.web.site import SiteSettings
from tests.integration.gitfixtures import commit_push, make_origin, make_runner

PUBLIC = "---\npublish: true\n---\n"
FAST = SyncSettings(pull_interval=0.2, push_debounce=0.05)


@pytest.fixture
def runner(tmp_path: Path) -> GitRunner:
    return make_runner(tmp_path)


@pytest.fixture
def origin(tmp_path: Path, runner: GitRunner) -> Path:
    return make_origin(tmp_path, runner, {"a.md": PUBLIC + "hello\n", "folder/b.md": PUBLIC + "b\n"})


@pytest.fixture
def registry(tmp_path: Path) -> VaultRegistry:
    return VaultRegistry(
        data_dir=tmp_path / "data",
        allowed_roots=[tmp_path / "vaults"],
        runner_factory=lambda _slug: make_runner(tmp_path),
        url_validator=lambda url: url,  # tests use file:// remotes
        secrets_dir=tmp_path / "secrets",
        env={},
    )


def adopt_dir(tmp_path: Path, runner: GitRunner, origin: Path, name: str = "main") -> Path:
    dest = tmp_path / "vaults" / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    runner.run(None, "clone", "-q", str(origin), str(dest))
    return dest


def local(slug: str, path: Path, **kw) -> VaultConfig:
    kw.setdefault("name", slug.title())
    return VaultConfig(slug=slug, source_type="local", local_path=path, **kw)


# --- adopting an existing clone ---------------------------------------------------------------
def test_adopts_an_existing_clone_in_place(tmp_path, runner, origin, registry):
    path = adopt_dir(tmp_path, runner, origin)
    runtime = registry.add_blocking(local("main", path, git_url=str(origin)))
    assert runtime.root == path and runtime.sync_enabled and runtime.read_only_reason is None
    assert runtime.index.paths() == ["a.md", "folder/b.md"]
    assert runtime.repo is not None and runtime.worker is not None
    assert registry.get("main") is runtime and registry.default_slug == "main"


def test_adoption_does_not_modify_the_repository(tmp_path, runner, origin, registry):
    path = adopt_dir(tmp_path, runner, origin)
    before = runner.run(path, "status", "--porcelain=v1").stdout, runner.run(path, "rev-parse", "HEAD").stdout
    registry.add_blocking(local("main", path))
    after = runner.run(path, "status", "--porcelain=v1").stdout, runner.run(path, "rev-parse", "HEAD").stdout
    assert before == after


def test_blocked_adoption_still_serves_notes_but_is_read_only(tmp_path, runner, origin, registry):
    path = adopt_dir(tmp_path, runner, origin)
    config = path / ".git" / "config"
    config.write_text(config.read_text() + f'[filter "evil"]\n\tclean = touch {tmp_path}/PWNED\n')
    runtime = registry.add_blocking(local("main", path))
    assert runtime.index.paths() == ["a.md", "folder/b.md"], "reading files runs no git, so it is safe"
    assert not runtime.sync_enabled and runtime.worker is None
    assert "filter.evil.clean" in runtime.read_only_reason
    with pytest.raises(ReadOnlyVaultError):
        runtime.commit(["a.md"], "x")
    assert not list(tmp_path.glob("PWNED*"))


def test_a_plain_directory_is_served_read_only(tmp_path, registry):
    path = tmp_path / "vaults" / "plain"
    path.mkdir(parents=True)
    (path / "n.md").write_text(PUBLIC + "x\n")
    runtime = registry.add_blocking(local("plain", path))
    assert runtime.index.paths() == ["n.md"] and not runtime.sync_enabled
    assert "git 저장소가 아닙니다" in runtime.read_only_reason


def test_remote_mismatch_is_read_only_and_never_overwritten(tmp_path, runner, origin, registry):
    path = adopt_dir(tmp_path, runner, origin)
    runtime = registry.add_blocking(local("main", path, git_url="https://github.com/other/repo.git"))
    assert not runtime.sync_enabled and "원격 URL이 설정된 값과 다릅니다" in runtime.read_only_reason
    assert (path / "a.md").exists()


@pytest.mark.parametrize("where", ["outside", "symlink"])
def test_paths_outside_roots_or_through_symlinks_are_refused(tmp_path, registry, where):
    (tmp_path / "vaults").mkdir()
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "n.md").write_text("x")
    path = target
    if where == "symlink":
        path = tmp_path / "vaults" / "link"
        path.symlink_to(target)
    with pytest.raises(SourceError):
        registry.add_blocking(local("main", path))
    assert registry.runtimes() == []


def test_missing_local_path_is_refused(tmp_path, registry):
    with pytest.raises(SourceError):
        registry.add_blocking(local("main", tmp_path / "vaults" / "nope"))


# --- cloning ------------------------------------------------------------------------------------
def clone_config(slug: str, origin: Path, **kw) -> VaultConfig:
    kw.setdefault("name", slug.title())
    return VaultConfig(slug=slug, source_type="clone", git_url=str(origin), **kw)


def test_clones_into_the_data_dir_when_empty(tmp_path, origin, registry):
    runtime = registry.add_blocking(clone_config("main", origin))
    assert runtime.root == tmp_path / "data" / "vaults" / "main"
    assert runtime.index.paths() == ["a.md", "folder/b.md"] and runtime.sync_enabled


def test_existing_clone_with_the_same_remote_is_reused(tmp_path, origin, registry):
    registry.add_blocking(clone_config("main", origin))
    marker = tmp_path / "data" / "vaults" / "main" / "local-only.md"
    marker.write_text(PUBLIC + "keep me\n")
    registry2 = VaultRegistry(
        data_dir=tmp_path / "data", allowed_roots=[tmp_path / "vaults"],
        runner_factory=lambda _s: make_runner(tmp_path), url_validator=lambda u: u, env={},
    )
    runtime = registry2.add_blocking(clone_config("main", origin))
    assert "local-only.md" in runtime.index.paths() and marker.read_text().endswith("keep me\n")


def test_existing_clone_with_a_different_remote_is_not_overwritten(tmp_path, runner, origin, registry):
    registry.add_blocking(clone_config("main", origin))
    other = tmp_path / "other.git"
    other.mkdir()
    runner.run(other, "init", "-q", "--bare")
    again = VaultRegistry(
        data_dir=tmp_path / "data", allowed_roots=[tmp_path / "vaults"],
        runner_factory=lambda _s: make_runner(tmp_path), url_validator=lambda u: u, env={},
    )
    runtime = again.add_blocking(clone_config("main", other))
    assert not runtime.sync_enabled and "원격 URL이 설정된 값과 다릅니다" in runtime.read_only_reason
    assert (tmp_path / "data" / "vaults" / "main" / "a.md").exists()


def test_clone_failure_is_reported_without_leaking_paths_or_urls(tmp_path, registry):
    bad = tmp_path / "does-not-exist.git"
    with pytest.raises(SourceError) as info:
        registry.add_blocking(clone_config("main", bad))
    assert str(tmp_path) not in info.value.public_message
    assert registry.runtimes() == []


def test_clone_validates_the_url_with_the_configured_validator(tmp_path, origin):
    strict = VaultRegistry(
        data_dir=tmp_path / "data", allowed_roots=[tmp_path / "vaults"],
        runner_factory=lambda _s: make_runner(tmp_path), env={},  # default validator: https/ssh only
    )
    with pytest.raises(SourceError):
        strict.add_blocking(clone_config("main", origin))


# --- slugs and bookkeeping -------------------------------------------------------------------------
@pytest.mark.parametrize("slug", ["../x", "admin", "A", ""])
def test_slugs_are_validated(tmp_path, registry, slug):
    with pytest.raises(SlugError):
        registry.add_blocking(local(slug, tmp_path / "vaults" / "x"))


def test_duplicate_slug_is_rejected(tmp_path, runner, origin, registry):
    path = adopt_dir(tmp_path, runner, origin)
    registry.add_blocking(local("main", path))
    with pytest.raises(ValueError):
        registry.add_blocking(local("main", path))


def test_default_slug_prefers_the_configured_one(tmp_path, runner, origin):
    reg = VaultRegistry(
        data_dir=tmp_path / "data", allowed_roots=[tmp_path / "vaults"],
        runner_factory=lambda _s: make_runner(tmp_path), url_validator=lambda u: u, env={}, default_slug="second",
    )
    reg.add_blocking(local("first", adopt_dir(tmp_path, runner, origin, "first")))
    reg.add_blocking(local("second", adopt_dir(tmp_path, runner, origin, "second")))
    assert reg.default_slug == "second"


async def test_replace_swaps_atomically_and_remove_stops_the_loop(tmp_path, runner, origin, registry):
    path = adopt_dir(tmp_path, runner, origin)
    registry.add_blocking(local("main", path, sync=FAST))
    await registry.start()
    first = registry.get("main")
    assert first.task is not None and not first.task.done()
    seen_during_swap: list[object] = []

    async def reader() -> None:
        for _ in range(50):
            seen_during_swap.append(registry.get("main"))
            await asyncio.sleep(0.005)

    reading = asyncio.create_task(reader())
    await registry.replace(local("main", path, sync=FAST, name="Renamed"))
    await reading
    second = registry.get("main")
    assert second is not first and second.config.name == "Renamed"
    assert first.task is None or first.task.done(), "the old loop must be stopped"
    assert second.task is not None and not second.task.done()
    assert all(r is not None for r in seen_during_swap), "readers never see a missing vault"
    await registry.remove("main")
    assert registry.get("main") is None and second.task.done()
    await registry.stop()


async def test_stop_is_idempotent_and_cancels_everything(tmp_path, runner, origin, registry):
    registry.add_blocking(local("main", adopt_dir(tmp_path, runner, origin), sync=FAST))
    await registry.start()
    await registry.stop()
    await registry.stop()
    assert registry.get("main").task is None or registry.get("main").task.done()


# --- provider + app ----------------------------------------------------------------------------------
def test_provider_exposes_enabled_vaults_only(tmp_path, runner, origin, registry):
    registry.add_blocking(local("main", adopt_dir(tmp_path, runner, origin, "main")))
    registry.add_blocking(local("off", adopt_dir(tmp_path, runner, origin, "off"), enabled=False))
    provider = RegistrySiteProvider(registry, lambda: SiteSettings(site_title="T"), multi_vault=True)
    assert [v.slug for v in provider.vaults()] == ["main"]
    assert provider.vault("off") is None and provider.vault("nope") is None
    assert provider.vault(None).slug == "main" and provider.vault("main").index.paths() == ["a.md", "folder/b.md"]
    assert provider.site().site_title == "T" and provider.multi_vault is True


def test_app_serves_registry_vaults_and_runs_loops_in_lifespan(tmp_path, runner, origin, registry):
    path = adopt_dir(tmp_path, runner, origin)
    registry.add_blocking(local("main", path, sync=FAST))
    app = create_app(RegistrySiteProvider(registry, SiteSettings, multi_vault=False), lifespan_hooks=registry)
    plugin = tmp_path / "plugin"
    runner.run(None, "clone", "-q", str(origin), str(plugin))
    with TestClient(app) as client:
        assert client.get("/n/a").status_code == 200
        commit_push(runner, plugin, "fresh.md", PUBLIC + "arrived through git\n")
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and client.get("/n/fresh").status_code != 200:
            time.sleep(0.2)
        assert client.get("/n/fresh").status_code == 200, "the sync loop should have pulled it"
        assert "arrived through git" in client.get("/n/fresh").text
    assert registry.get("main").task is None or registry.get("main").task.done()


# --- writes through the runtime -----------------------------------------------------------------------
async def test_runtime_commit_indexes_immediately_and_pushes_via_the_loop(tmp_path, runner, origin, registry):
    registry.add_blocking(local("main", adopt_dir(tmp_path, runner, origin), sync=FAST))
    await registry.start()
    runtime = registry.get("main")
    (runtime.root / "mcp.md").write_text(PUBLIC + "written by an agent\n")
    sha = await asyncio.to_thread(runtime.commit, ["mcp.md"], "mcp: add")
    assert sha and "mcp.md" in runtime.index.paths()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        pushed = runner.run(origin, "rev-parse", "main").stdout.strip()
        if pushed == sha:
            break
        await asyncio.sleep(0.1)
    assert runner.run(origin, "rev-parse", "main").stdout.strip() == sha
    await registry.stop()


# --- credentials -------------------------------------------------------------------------------------
def test_auth_is_pinned_to_the_remote_host_and_only_for_https(tmp_path, runner, origin):
    reg = VaultRegistry(
        data_dir=tmp_path / "data", allowed_roots=[tmp_path / "vaults"],
        runner_factory=lambda _s: make_runner(tmp_path), url_validator=lambda u: u,
        secrets_dir=tmp_path / "secrets", env={"GIT_PAT_MAIN": "tok", "GIT_PAT": "global", "GIT_PAT_ALLOWED_HOSTS": "github.com"},
    )
    https = reg.auth_for(local("main", tmp_path, git_url="https://GitHub.com/x/y.git"), "https://GitHub.com/x/y.git")
    assert https is not None and https.host == "github.com" and https.credential.token == "tok"
    assert reg.auth_for(local("main", tmp_path), "git@github.com:x/y.git") is None
    assert reg.auth_for(local("main", tmp_path), str(origin)) is None
    other = VaultRegistry(
        data_dir=tmp_path / "data", allowed_roots=[tmp_path], runner_factory=lambda _s: make_runner(tmp_path),
        url_validator=lambda u: u, secrets_dir=tmp_path / "secrets", env={"GIT_PAT": "global"},
    )
    assert other.auth_for(local("main", tmp_path), "https://github.com/x/y.git") is None, "global PAT needs an allowed host"
    allowed = VaultRegistry(
        data_dir=tmp_path / "data", allowed_roots=[tmp_path], runner_factory=lambda _s: make_runner(tmp_path),
        url_validator=lambda u: u, secrets_dir=tmp_path / "secrets",
        env={"GIT_PAT": "global", "GIT_PAT_ALLOWED_HOSTS": "github.com"},
    )
    assert allowed.auth_for(local("main", tmp_path), "https://github.com/x/y.git").credential.token == "global"
