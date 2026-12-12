from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from obsidian_share.app import create_app
from obsidian_share.cli import build_parser, build_provider, build_registry


def make_vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vaults" / "demo"
    vault.mkdir(parents=True)
    (vault / "Home.md").write_text("---\npublish: true\n---\n# Home\nhello\n")
    return vault


def parse(*argv: str):
    return build_parser().parse_args(["serve", *argv])


def test_static_mode_serves_the_directory_without_git(tmp_path):
    args = parse("--vault", str(make_vault(tmp_path)))
    client = TestClient(create_app(build_provider(args)))
    assert client.get("/n/Home").status_code == 200


def test_sync_mode_on_a_plain_directory_is_served_read_only(tmp_path, capsys):
    args = parse("--vault", str(make_vault(tmp_path)), "--sync", "--data-dir", str(tmp_path / "data"))
    registry, provider = build_registry(args)
    runtime = registry.get("main")
    assert runtime is not None and not runtime.sync_enabled
    assert "not a git repository" in capsys.readouterr().err
    with TestClient(create_app(provider, lifespan_hooks=registry)) as client:
        assert client.get("/n/Home").status_code == 200


def test_sync_options_are_parsed(tmp_path):
    args = parse("--vault", str(make_vault(tmp_path)), "--sync", "--sync-owner", "external", "--pull-interval", "5", "--branch", "trunk")
    assert args.sync and args.sync_owner == "external" and args.pull_interval == 5 and args.branch == "trunk"


def test_missing_vault_directory_exits(tmp_path):
    with pytest.raises(SystemExit):
        build_provider(parse("--vault", str(tmp_path / "nope")))
