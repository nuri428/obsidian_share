"""obsidian_recent_changes, obsidian_note_history and obsidian_lint over real git history (stage 12, step 4)."""

import pytest

from tests.integration.test_mcp_server import Harness

WIKI_FORM = {"kind": "llm_wiki", "wiki_dir": "wiki", "private_tags": "private, internal"}
SEED = {
    "wiki/index.md": "# Index\n[A](a.md) [C](c.md) [S](secret.md)\n",
    "wiki/log.md": "# Log\n[index](index.md)\n",
    "wiki/a.md": "---\nsources: [raw/x.md]\n---\n# A\n[missing](missing.md)\n",
    "wiki/c.md": "# C\nno sources\n",
    "wiki/secret.md": "---\nsources: [s]\ntags: [internal]\n---\n# Secret\n",
    "notes/outside.md": "# Outside\n",
}


@pytest.fixture
def h(tmp_path):
    harness = Harness(tmp_path, seed=SEED, vault_form=WIKI_FORM)
    with harness.client:
        yield harness


def three_writes(h: Harness, t: str) -> None:
    h.ok(t, "obsidian_create_note", path="wiki/new.md", content="# New\n[a](a.md)\n", confirm_public=True)
    note = h.ok(t, "obsidian_read_note", path="wiki/a.md")
    h.ok(t, "obsidian_update_note", path="wiki/a.md", content="---\nsources: [raw/x.md]\n---\n# A\nedited\n", expected_sha=note["sha"], confirm_public=False)
    h.ok(t, "obsidian_delete_note", path="wiki/c.md")


# --- recent changes ----------------------------------------------------------------------------------------------------
def test_recent_changes_lists_mcp_commits_newest_first_with_author_status_and_visibility(h):
    t = h.token(name="wiki bot")
    three_writes(h, t)
    out = h.ok(t, "obsidian_recent_changes", limit=3)
    assert [c["message"] for c in out["changes"]] == ["mcp: delete wiki/c.md", "mcp: update wiki/a.md", "mcp: create wiki/new.md"]
    assert all(c["author"] == "wiki bot via MCP" for c in out["changes"])
    deleted, updated, created = out["changes"]
    assert deleted["files"] == [{"status": "D", "path": "wiki/c.md", "public": None}], "a deleted page has no visibility any more"
    assert updated["files"] == [{"status": "M", "path": "wiki/a.md", "public": True}]
    assert created["files"] == [{"status": "A", "path": "wiki/new.md", "public": True}]
    assert len(created["commit"]) == 40 and created["date"].startswith("20") and "T" in created["date"]


def test_the_limit_the_folder_filter_and_non_markdown_files_are_respected(h):
    t = h.token()
    three_writes(h, t)
    (h.work / "wiki" / "image.png").write_bytes(b"png")
    h.git("add", "wiki/image.png")
    h.runner.run(h.work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "only an image", "--no-verify")
    assert [c["message"] for c in h.ok(t, "obsidian_recent_changes", limit=2)["changes"]] == ["mcp: delete wiki/c.md", "mcp: update wiki/a.md"], "the image-only commit has no note to report"
    only_notes = h.ok(t, "obsidian_recent_changes", limit=50, folder="notes")["changes"]
    assert [f["path"] for c in only_notes for f in c["files"]] == ["notes/outside.md"], "only the seed commit touched notes/"
    assert len(h.ok(t, "obsidian_recent_changes", limit=100)["changes"]) == 4, "the seed commit and the 3 writes; the image-only commit has no note"
    for bad_limit in (0, 101, -1):
        assert h.call(t, "obsidian_recent_changes", limit=bad_limit)["isError"] is True, bad_limit


def test_hostile_folder_arguments_are_refused_and_git_pathspec_syntax_is_just_a_name(h):
    t = h.token(scopes=("read",))
    for folder in ["../x", "/etc", ".git", "a\nb", "wiki/../../x"]:
        assert h.call(t, "obsidian_recent_changes", folder=folder)["isError"] is True, folder
        assert "Invalid folder" in h.fail(t, "obsidian_recent_changes", folder=folder), "a clear, actionable message, not an internal error"
    for magic in (":(glob)**", ":!wiki", ":(top)wiki", "*"):
        assert h.ok(t, "obsidian_recent_changes", folder=magic)["changes"] == [], f"{magic!r} must not be interpreted by git"


# --- history of one note -------------------------------------------------------------------------------------------------
def test_note_history_follows_a_rename_and_works_for_a_deleted_note(h):
    t = h.token(name="bot")
    three_writes(h, t)
    h.ok(t, "obsidian_move_note", src="wiki/a.md", dst="wiki/renamed.md", confirm_public=True)
    history = h.ok(t, "obsidian_note_history", path="wiki/renamed.md")["history"]
    assert [(e["change"], e["message"]) for e in history][:2] == [("R", "mcp: move wiki/a.md to wiki/renamed.md"), ("M", "mcp: update wiki/a.md")], history
    assert history[0]["renamed_from"] == "wiki/a.md"
    assert history[-1]["change"] == "A" and history[-1]["message"] == "seed"
    gone = h.ok(t, "obsidian_note_history", path="wiki/c.md")["history"]
    assert [e["change"] for e in gone] == ["D", "A"], "the history of a deleted page is still available"


def test_history_of_a_path_that_never_existed_is_empty_not_an_error(h):
    assert h.ok(h.token(scopes=("read",)), "obsidian_note_history", path="wiki/never.md")["history"] == []


def test_history_arguments_are_validated(h):
    t = h.token(scopes=("read",))
    for bad in ["../x.md", "notes.txt", ".git/config.md", "a\nb.md", ""]:
        assert h.call(t, "obsidian_note_history", path=bad).get("isError"), bad


# --- vaults without git ------------------------------------------------------------------------------------------------------
def test_a_vault_that_is_not_a_git_repository_has_no_history_but_can_still_be_linted(h):
    plain = h.con.vaults_root / "plain"
    plain.mkdir()
    (plain / "a.md").write_text("# A\n[x](gone.md)\n", encoding="utf-8")
    assert h.con.create("plain", path=plain).status_code == 303
    t = h.token(scopes=("read",), vaults=("plain",))
    for tool, args in (("obsidian_recent_changes", {}), ("obsidian_note_history", {"path": "a.md"})):
        assert "no git history" in h.fail(t, tool, **args)
    assert h.ok(t, "obsidian_lint")["broken_links"] == [{"path": "a.md", "target": "gone.md"}]


# --- lint over MCP --------------------------------------------------------------------------------------------------------------
def test_lint_reports_the_wiki_problems_and_which_pages_the_private_tags_hide(h):
    out = h.ok(h.token(scopes=("read",)), "obsidian_lint")
    assert out["kind"] == "llm_wiki" and out["scope"] == "wiki/"
    assert out["broken_links"] == [{"path": "wiki/a.md", "target": "missing.md"}]
    assert out["missing_sources"] == ["wiki/c.md"]
    assert out["hidden_by_rules"] == [{"path": "wiki/secret.md", "reason": "private tag #internal"}]
    assert out["public_links_to_private"] == [{"path": "wiki/index.md", "target": "wiki/secret.md"}]
    assert out["orphans"] == []
    assert out["counts"]["broken_links"] == 1 and out["truncated"] is False


def test_lint_needs_the_read_scope_and_a_limit_is_enforced(h):
    assert "read" in h.fail(h.token(scopes=("write",), name="w"), "obsidian_lint")
    t = h.token(scopes=("read",), name="r")
    assert h.ok(t, "obsidian_lint", limit=1)["broken_links"] == [{"path": "wiki/a.md", "target": "missing.md"}]
    for bad_limit in (0, 501):
        assert h.call(t, "obsidian_lint", limit=bad_limit)["isError"] is True, bad_limit


def test_an_obsidian_vault_is_linted_over_the_whole_vault_without_the_wiki_checks(tmp_path):
    harness = Harness(tmp_path, seed=SEED)
    with harness.client:
        out = harness.ok(harness.token(scopes=("read",)), "obsidian_lint")
        assert out["kind"] == "obsidian" and out["scope"] == "" and "missing_sources" not in out and "hidden_by_rules" not in out
        assert {"path": "wiki/a.md", "target": "missing.md"} in out["broken_links"]
