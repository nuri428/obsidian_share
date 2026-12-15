"""Deployment artefacts stay consistent with the code (stage 8): plugin, compose, Caddy, env example."""

import asyncio
import json
import re
import tomllib
from pathlib import Path

import pytest
import yaml

from obsidian_share.core.config import AppSettings
from obsidian_share.mcp.server import build_mcp

ROOT = Path(__file__).resolve().parents[2]


def tool_names() -> set[str]:
    mcp = build_mcp(None, None, None)  # type: ignore[arg-type]
    return {tool.name for tool in asyncio.run(mcp.list_tools())}


# --- plugin ------------------------------------------------------------------------------------------------
def test_plugin_manifest_and_mcp_config():
    manifest = json.loads((ROOT / "plugin/.claude-plugin/plugin.json").read_text())
    assert manifest["name"] == "obsidian-vault" and manifest["version"] and manifest["description"]
    server = json.loads((ROOT / "plugin/.mcp.json").read_text())["mcpServers"]["obsidian"]
    assert server["type"] == "http" and server["url"] == "${OBSIDIAN_SHARE_URL}/mcp"
    assert server["headers"]["Authorization"] == "Bearer ${OBSIDIAN_SHARE_TOKEN}"
    assert "osk_" not in json.dumps(server), "no token is ever committed"


def test_the_skill_mentions_every_tool_and_only_real_ones():
    skill = (ROOT / "plugin/skills/obsidian-vault/SKILL.md").read_text()
    head = skill.split("---")[1]
    assert re.search(r"^name: obsidian-vault$", head, re.MULTILINE) and re.search(r"^description: .{60,}", head, re.MULTILINE)
    mentioned = set(re.findall(r"\bobsidian_[a-z_]+\b", skill))
    real = tool_names()
    assert mentioned <= real, f"the skill names tools that do not exist: {mentioned - real}"
    assert real == {"obsidian_" + n for n in ["list_vaults", "list_notes", "read_note", "search_notes", "get_links", "vault_status", "sync", "create_note", "update_note", "append_to_note", "set_visibility", "move_note", "delete_note", "recent_changes", "note_history", "lint"]}
    for must in ("confirm_public", "expected_sha", "has_more", "next_cursor", "Conflict"):
        assert must in skill, must


def test_codex_examples_use_a_bearer_env_var_and_mention_real_tools():
    config = tomllib.loads((ROOT / "plugin/codex/config.toml.example").read_text())["mcp_servers"]["obsidian"]
    assert config["url"].endswith("/mcp") and config["bearer_token_env_var"] == "OBSIDIAN_SHARE_TOKEN"
    snippet = (ROOT / "plugin/codex/AGENTS.md.snippet").read_text()
    assert set(re.findall(r"\bobsidian_[a-z_]+\b", snippet)) <= tool_names()


# --- compose / docker / caddy ---------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def compose():
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text())


def test_the_app_is_only_reachable_through_caddy_and_runs_hardened(compose):
    app, caddy = compose["services"]["app"], compose["services"]["caddy"]
    assert "ports" not in app and "expose" not in app
    assert app["cap_drop"] == ["ALL"] and set(app["cap_add"]) == {"CHOWN", "SETUID", "SETGID", "DAC_READ_SEARCH"}
    assert "no-new-privileges:true" in app["security_opt"] and "no-new-privileges:true" in caddy["security_opt"]
    assert caddy["cap_drop"] == ["ALL"] and caddy["cap_add"] == ["NET_BIND_SERVICE"]
    assert app["env_file"] == ".env"
    assert app["environment"]["TRUSTED_PROXIES"] == "172.30.0.2", "trust Caddy's address only, not the whole bridge"
    assert app["mem_limit"] and app["pids_limit"], "an unbounded container turns one bad note into a host-wide OOM"
    assert caddy["networks"]["app-net"]["ipv4_address"] == "172.30.0.2"


def test_the_app_can_be_stopped_cleanly_and_is_told_the_address_caddy_serves(compose):
    app = compose["services"]["app"]
    assert app["init"] is True, "a real PID 1 reaps git's helpers and forwards SIGTERM"
    assert int(str(app["stop_grace_period"]).rstrip("s")) >= 30, "longer than the app's own shutdown (about 12 s), shorter than a hung deploy"
    assert app["environment"]["BASE_URL"] == "https://${DOMAIN:?set DOMAIN in .env}", "BASE_URL follows DOMAIN: they cannot disagree"
    assert str(app["healthcheck"]["start_period"]) in {"60s", "90s", "120s"}, "vaults load before the server listens"
    assert "uv:0.9.18" in (ROOT / "Dockerfile").read_text(), "the build tool is pinned to a patch version"
    subnet = compose["networks"]["app-net"]["ipam"]["config"][0]["subnet"]
    assert subnet == "172.30.0.0/24" and app["networks"]["app-net"]["ipv4_address"].startswith("172.30.0.")


def test_the_vault_mount_and_data_volume(compose):
    volumes = compose["services"]["app"]["volumes"]
    assert "app-data:/data" in volumes and any(v.endswith(":/vaults/main") for v in volumes)
    assert compose["services"]["app"]["environment"]["VAULT_PATH"] == "/vaults/main"
    assert not any("secrets" in str(v) for v in volumes), "secrets are mounted by Docker, never bind-mounted"


def test_the_pat_override_matches_the_credential_lookup():
    override = yaml.safe_load((ROOT / "docker-compose.pat.yml").read_text())
    assert override["services"]["app"]["secrets"] == ["git_pat_main"], "file name is git_pat_<slug>"
    assert "git_pat_main" in override["secrets"]


def test_caddyfile_terminates_tls_for_the_domain_and_limits_bodies():
    caddy = (ROOT / "Caddyfile").read_text()
    assert "{$DOMAIN}" in caddy and "reverse_proxy app:8000" in caddy
    assert "Strict-Transport-Security" in caddy and re.search(r"max_size\s+\d+MB", caddy)
    assert "trusted_proxies" not in caddy.replace("#", ""), "Caddy must overwrite client X-Forwarded-For"


def test_the_image_is_built_safely():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "COPY .env" not in dockerfile and "ENV SECRET_KEY" not in dockerfile and "SETUP_TOKEN" not in dockerfile
    assert 'ENTRYPOINT ["docker-entrypoint.sh"]' in dockerfile and "gosu" in dockerfile and "git " in dockerfile
    assert '"--port", "8000"' in dockerfile and "--workers" not in dockerfile
    entry = (ROOT / "docker-entrypoint.sh").read_text()
    assert "PUID" in entry and "refusing" in entry and "exec gosu app" in entry and "chown -R" in entry and "/vaults" not in entry.replace("# ", "").split("chown")[1]
    assert (ROOT / "docker-entrypoint.sh").stat().st_mode & 0o111, "entrypoint must be executable"
    ignore = (ROOT / ".dockerignore").read_text().split()
    for secret in (".env", "secrets", "data", ".git", "*.db"):
        assert secret in ignore, secret


def test_env_example_documents_every_setting_and_ships_no_secret():
    text = (ROOT / ".env.example").read_text()
    keys = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", text, re.MULTILINE))
    settings = {name.upper() for name in AppSettings.model_fields}
    assert {"SECRET_KEY", "BASE_URL", "SETUP_TOKEN", "DOMAIN", "HOST_VAULT_DIR", "PUID", "PGID"} <= keys
    assert (settings - {"DATA_DIR", "VAULTS_ROOT", "VAULT_PATH", "TRUSTED_PROXIES"}) <= keys, "a setting is undocumented"
    for line in text.splitlines():
        if line.startswith(("SECRET_KEY=", "SETUP_TOKEN=", "GIT_PAT=")):
            assert line.split("=", 1)[1] == "", f"{line.split('=')[0]} must be empty in the example"


def test_gitignore_keeps_secrets_out_of_the_repo():
    ignored = (ROOT / ".gitignore").read_text().split()
    assert ".env" in ignored and "secrets/" in ignored and "data/" in ignored


@pytest.mark.parametrize("puid,pgid,ok", [("1000", "1000", True), ("0", "1000", False), ("1000", "0", False), ("abc", "1000", False), ("", "", True), ("1000;id", "1000", False), ("007", "1000", True), ("00", "1000", False), ("1000", "000", False)])
def test_the_entrypoint_refuses_root_and_junk_ids(tmp_path, puid, pgid, ok):
    """Run the real script with fake groupmod/usermod/gosu/stat/chown/id so only its decisions are exercised."""
    import os
    import subprocess

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fakes = {
        "id": 'echo 0', "groupmod": "true", "usermod": "true", "chown": "true",
        "stat": f"echo {puid or 1000}", "gosu": 'shift; echo "RAN:$*"',
    }
    for name, body in fakes.items():
        script = bin_dir / name
        script.write_text(f"#!/bin/sh\n{body}\n")
        script.chmod(0o755)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}"}
    if puid or pgid:
        env |= {"PUID": puid, "PGID": pgid}
    result = subprocess.run(["sh", str(ROOT / "docker-entrypoint.sh"), "echo", "started"], capture_output=True, text=True, env=env, timeout=20, check=False)
    if ok:
        assert result.returncode == 0 and "RAN:echo started" in result.stdout, result
    else:
        assert result.returncode != 0 and "RAN" not in result.stdout and "refusing" in result.stderr, result


def test_the_docs_do_not_promise_a_webhook_that_does_not_exist():
    readme = (ROOT / "README.md").read_text()
    caddy = (ROOT / "Caddyfile").read_text()
    assert "/hooks" not in readme and "/hooks" not in caddy


def test_the_llm_wiki_skill_is_well_formed_and_names_only_real_tools():
    skill = (ROOT / "plugin/skills/llm-wiki/SKILL.md").read_text()
    head = skill.split("---")[1]
    assert re.search(r"^name: llm-wiki$", head, re.MULTILINE) and re.search(r"^description: .{60,}", head, re.MULTILINE)
    mentioned = set(re.findall(r"\bobsidian_[a-z_]+\b", skill))
    assert mentioned <= tool_names(), mentioned - tool_names()
    assert {"obsidian_lint", "obsidian_recent_changes", "obsidian_note_history"} <= mentioned
    for must in ("confirm_public", "expected_sha", "Conflict", "private", "SCHEMA.md", "sources"):
        assert must in skill, must


def _dockerignored(name: str) -> bool:
    """A tiny model of .dockerignore: patterns in order, the last match wins, '!' re-includes."""
    import fnmatch

    ignored = False
    for line in (ROOT / ".dockerignore").read_text().splitlines():
        pattern = line.strip()
        if not pattern or pattern.startswith("#"):
            continue
        negate = pattern.startswith("!")
        if fnmatch.fnmatch(name, pattern.lstrip("!")):
            ignored = not negate
    return ignored


def test_every_file_the_image_build_needs_is_copied_and_not_ignored():
    """The wheel is told to carry LICENSE and THIRD_PARTY_NOTICES.md (pyproject.toml): the build stage copies only
    what the Dockerfile names, and a pattern that matches nothing makes the build backend refuse."""
    docker = (ROOT / "Dockerfile").read_text()
    copied = {name for line in docker.splitlines() if line.startswith("COPY pyproject.toml") for name in line.split()[1:-1]}
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    needed = {"pyproject.toml", "uv.lock", project["readme"], *project["license-files"]}
    assert needed <= copied, f"not copied into the build stage: {needed - copied}"
    assert not [name for name in needed if _dockerignored(name)], f"excluded by .dockerignore: {[n for n in needed if _dockerignored(n)]}"


def test_the_wheel_builds_from_exactly_what_the_image_copies_and_not_without_the_license_files(tmp_path):
    import shutil
    import subprocess

    def build(without: str | None) -> subprocess.CompletedProcess[str]:
        context = tmp_path / (without or "full")
        context.mkdir()
        for name in ("pyproject.toml", "uv.lock", "README.md", "LICENSE", "THIRD_PARTY_NOTICES.md"):
            if name != without:
                shutil.copy(ROOT / name, context / name)
        shutil.copytree(ROOT / "src", context / "src", ignore=shutil.ignore_patterns("__pycache__"))
        return subprocess.run(["uv", "build", "--wheel", "--out-dir", str(context / "dist")], cwd=context, capture_output=True, text=True, timeout=180, check=False)

    assert build(None).returncode == 0
    refused = build("LICENSE")
    assert refused.returncode != 0 and "LICENSE" in (refused.stderr + refused.stdout), "premise: a missing license file breaks the build"
