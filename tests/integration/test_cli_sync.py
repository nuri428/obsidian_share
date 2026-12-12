"""`serve --sync` end to end with a real origin (needs the dev-only local-remote flag)."""

from pathlib import Path

import pytest

from obsidian_share.cli import build_parser, build_registry
from tests.integration.gitfixtures import commit_push, make_origin, make_runner

PUBLIC = "---\npublish: true\n---\n"


@pytest.fixture
def setup(tmp_path: Path):
    runner = make_runner(tmp_path)
    origin = make_origin(tmp_path, runner, {"Welcome.md": PUBLIC + "first\n"})
    vault = tmp_path / "vaults" / "demo"
    vault.parent.mkdir()
    runner.run(None, "clone", "-q", str(origin), str(vault))
    plugin = tmp_path / "plugin"
    runner.run(None, "clone", "-q", str(origin), str(plugin))
    return runner, vault, plugin, tmp_path


def parse(vault: Path, tmp_path: Path, *extra: str):
    return build_parser().parse_args(["serve", "--vault", str(vault), "--sync", "--data-dir", str(tmp_path / "data"), *extra])


def test_local_remotes_are_refused_by_default(setup):
    _runner, vault, _plugin, tmp_path = setup
    registry, _provider = build_registry(parse(vault, tmp_path))
    runtime = registry.get("main")
    assert any(p.code == "bad_remote" for p in runtime.repo.preflight().problems)
    assert runtime.worker.sync_once().outcome == "blocked"


def test_the_dev_flag_allows_a_local_origin_and_syncs(setup):
    runner, vault, plugin, tmp_path = setup
    registry, _provider = build_registry(parse(vault, tmp_path, "--insecure-allow-local-remotes"))
    runtime = registry.get("main")
    assert runtime.repo.preflight().ok
    commit_push(runner, plugin, "Fresh.md", PUBLIC + "pushed from another clone\n")
    assert runtime.worker.sync_once().outcome == "synced"
    assert "Fresh.md" in runtime.index.paths()


def test_the_dev_flag_is_off_by_default_and_warns_when_used(setup, capsys):
    _runner, vault, _plugin, tmp_path = setup
    assert parse(vault, tmp_path).insecure_allow_local_remotes is False
    build_registry(parse(vault, tmp_path, "--insecure-allow-local-remotes"))
    assert "development only" in capsys.readouterr().err
