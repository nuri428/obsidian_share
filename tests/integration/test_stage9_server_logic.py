"""Stage 9 review: server-logic defects found by reading the code and confirmed by reproduction."""

import asyncio
import threading
import time
from datetime import datetime

import pytest
from sqlalchemy import select

from obsidian_share.db.models import AuditLog
from obsidian_share.vault.runtime import ReadOnlyVaultError
from tests.integration.gitfixtures import make_origin
from tests.integration.test_mcp_server import Harness
from tests.integration.test_registry import adopt_dir, local, registry, runner  # noqa: F401 - fixtures


@pytest.fixture
def h(tmp_path):
    harness = Harness(tmp_path)
    with harness.client:
        yield harness


# --- obsidian_vault_status on a vault that HAS synced ------------------------------------------------------
def test_vault_status_works_after_the_first_sync_and_reports_an_iso_timestamp(h):
    runtime = h.con.registry.get("main")
    runtime.worker.sync_once()
    status = h.ok(h.token(scopes=("read",)), "obsidian_vault_status")
    stamp = status["sync"]["last_sync_at"]
    assert isinstance(stamp, str) and datetime.fromisoformat(stamp).tzinfo is not None
    assert abs(datetime.fromisoformat(stamp).timestamp() - time.time()) < 120


# --- obsidian_sync: pull now ---------------------------------------------------------------------------------
def test_obsidian_sync_pulls_now_for_a_read_token_reports_the_state_and_is_audited(h):
    out = h.ok(h.token(scopes=("read",), name="reader"), "obsidian_sync")
    assert out["slug"] == "main" and out["outcome"] in {"synced", "attention", "blocked", "error"}
    assert isinstance(out["pulled"], bool) and out["notes"] >= 0 and out["notes_before"] >= 0
    assert out["sync"]["state"] in {"ok", "attention", "blocked", "error", "idle"}
    status = h.ok(h.token(scopes=("read",)), "obsidian_vault_status")
    assert status["sync"] == out["sync"], "the same shape and the same state as obsidian_vault_status"
    with h.con.state.sessions() as s:
        row = s.scalar(select(AuditLog).where(AuditLog.action == "mcp.vault_synced"))
    assert row.actor == "mcp:reader" and row.detail["outcome"] == out["outcome"]


def test_obsidian_sync_refuses_a_vault_outside_the_token_and_one_without_git(h):
    assert "not found" in h.fail(h.token(vaults=("main",)), "obsidian_sync", vault="nope")
    h.con.registry.get("main").worker = None
    assert "nothing to pull" in h.fail(h.token(), "obsidian_sync")


def test_the_sync_signal_wakes_every_running_loop(h):
    registry = h.con.registry
    runtime = registry.get("main")
    kicked = []
    runtime.kick = lambda: kicked.append(runtime.config.slug)
    runtime.loop = object()  # "a loop is running"
    assert registry.kick_all() == 1 and kicked == ["main"]
    runtime.loop = None
    assert registry.kick_all() == 0, "a vault without a running loop is not counted"


def test_the_admin_dashboard_shows_a_readable_time_after_a_sync(h):
    h.con.registry.get("main").worker.sync_once()
    page = h.con.admin.get("/admin/").text
    assert "UTC" in page and not any(word.isdigit() and len(word) == 10 for word in page.split())


# --- audit detail of move_note ---------------------------------------------------------------------------------
def test_the_audit_row_of_a_move_records_how_many_links_were_rewritten(h):
    t = h.token()
    out = h.ok(t, "obsidian_move_note", src="dup/Target.md", dst="archive/Renamed.md")
    assert out["links_updated"] == ["Linker.md", "홈.md"]
    with h.con.state.sessions() as s:
        row = s.scalar(select(AuditLog).where(AuditLog.action == "mcp.note_moved"))
    assert row.detail["links_updated"] == 2 and row.detail["to"] == "archive/Renamed.md"


# --- the event loop must stay free ------------------------------------------------------------------------------
def test_a_slow_mcp_read_does_not_stall_the_rest_of_the_server(h, monkeypatch):
    from obsidian_share.vault.index import IndexSnapshot

    original = IndexSnapshot.search_with_total

    def slow(self, *args, **kwargs):
        time.sleep(1.0)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(IndexSnapshot, "search_with_total", slow)
    t = h.token(scopes=("read",))
    done = threading.Event()

    def call() -> None:
        h.ok(t, "obsidian_search_notes", query="보물지도")
        done.set()

    worker = threading.Thread(target=call)
    worker.start()
    time.sleep(0.25)
    started = time.perf_counter()
    # the SAME client => the same event loop (every TestClient owns its own loop, which would hide the stall)
    assert h.client.get("/healthz").status_code == 200
    health = time.perf_counter() - started
    worker.join(30)
    assert done.is_set() and health < 0.5, f"/healthz had to wait {health:.2f}s behind an MCP read"


def test_search_asks_the_index_for_the_requested_page_only(h, monkeypatch):
    from obsidian_share.vault.index import IndexSnapshot

    seen: list[int] = []
    original = IndexSnapshot.search_with_total

    def spy(self, query, *, limit, **kwargs):
        seen.append(limit)
        return original(self, query, limit=limit, **kwargs)

    monkeypatch.setattr(IndexSnapshot, "search_with_total", spy)
    t = h.token(scopes=("read",))
    out = h.ok(t, "obsidian_search_notes", query="md", limit=2)  # matches paths of every note
    assert seen == [2], "snippets must be built for the returned page, not for 10,000 hits"
    assert out["count"] == 2 and out["total"] >= 5 and out["has_more"] is True


# --- runtime lifecycle ----------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_committing_through_a_stopped_runtime_is_a_clean_vault_error(registry, runner, tmp_path):  # noqa: F811
    origin = make_origin(tmp_path, runner, {"a.md": "a\n"})
    runtime = await registry.add(local("main", adopt_dir(tmp_path, runner, origin)))
    await registry.start()
    await registry.stop()
    with pytest.raises(ReadOnlyVaultError):
        await runtime.acommit(["a.md"], "m", write=lambda: None)


@pytest.mark.asyncio
async def test_a_commit_that_lands_during_a_hot_reload_is_not_lost_from_the_new_index(registry, runner, tmp_path):  # noqa: F811
    origin = make_origin(tmp_path, runner, {"a.md": "a\n"})
    path = adopt_dir(tmp_path, runner, origin)
    old = await registry.add(local("main", path))
    await registry.start()
    original_build = registry.build

    def build_then_race(config, warnings=()):
        built = original_build(config, warnings)  # the new index is read from disk NOW...
        old.commit(["race.md"], "mcp: race", write=lambda: (path / "race.md").write_text("raced\n"))  # ...then a write lands
        return built

    registry.build = build_then_race  # type: ignore[method-assign]
    try:
        new = await registry.replace(local("main", path))
    finally:
        registry.build = original_build  # type: ignore[method-assign]
    assert new is not old
    assert new.index.snapshot().get("race.md") is not None, "the replacement index must not miss a commit made during the swap"
    await registry.stop()


# --- the ghost-vault window found by the regression review ---------------------------------------------------------
def test_a_vault_deleted_while_its_source_is_being_changed_does_not_linger_as_a_ghost(tmp_path):
    from sqlalchemy import delete

    from obsidian_share.admin.vault_admin import VaultAdmin
    from obsidian_share.db.models import Vault
    from tests.integration.test_admin_vaults import Console

    con = Console(tmp_path)
    assert con.create("main", path=con.make_vault_dir("main")).status_code == 303
    new_home = con.make_vault_dir("moved")
    admin = VaultAdmin(con.state)
    real_replace = con.registry.replace

    async def replace_while_a_delete_lands(config, warnings=()):
        runtime = await real_replace(config, warnings)
        with con.state.sessions() as session:  # the other administrator's delete commits right now
            session.execute(delete(Vault).where(Vault.slug == "main"))
            session.commit()
        return runtime

    con.registry.replace = replace_while_a_delete_lands  # type: ignore[method-assign]

    async def scenario() -> None:
        with pytest.raises(KeyError):
            await admin.update_source(
                "main", name="Renamed", branch="main", git_url=None, local_path=new_home,
                credential=None, clear_credential=False, actor="root", ip="127.0.0.1",
            )

    asyncio.run(scenario())
    assert con.registry.get("main") is None, "no runtime may outlive its database row"
