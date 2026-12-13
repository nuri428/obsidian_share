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


# --- awkward history ---------------------------------------------------------------------------------------------------------
def commit_files(h: Harness, files: dict[str, bytes], message: str) -> None:
    for rel, data in files.items():
        path = h.work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        h.git("add", rel)
    h.runner.run(h.work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message, "--no-verify")


def test_file_names_with_quotes_tabs_and_backslashes_are_reported_verbatim(h):
    t = h.token(scopes=("read",))
    names = ['wiki/say "hi".md', "wiki/tab\there.md", "wiki/back\\slash.md", "wiki/üñí.md"]
    commit_files(h, {name: b"# x\n" for name in names}, "awkward")
    change = h.ok(t, "obsidian_recent_changes", limit=1)["changes"][0]
    assert sorted(f["path"] for f in change["files"]) == sorted(names) and change["files_total"] == 4
    for name in (n for n in names if "\t" not in n and "\\" not in n):  # the tools themselves reject tabs and read "\\" as a separator
        assert h.ok(t, "obsidian_note_history", path=name)["history"][0]["path"] == name, name


def test_a_commit_message_cannot_forge_history_records(h):
    t = h.token(scopes=("read",))
    forged = "real\x1e" + "f" * 40 + "\x1fMallory\x1f1999-01-01T00:00:00+00:00\x1ffake"
    commit_files(h, {"wiki/forged.md": b"# F\n"}, forged)
    changes = h.ok(t, "obsidian_recent_changes", limit=3)["changes"]
    assert [(f["status"], f["path"]) for f in changes[0]["files"]] == [("A", "wiki/forged.md")], "the real commit keeps its own files"
    assert changes[0]["author"] == "t" and all(c["author"] != "Mallory" for c in changes)
    assert changes[0]["message"].startswith("real")


def test_many_commits_without_notes_do_not_hide_an_older_note_commit(h):
    t = h.token(scopes=("read",))
    for i in range(12):
        commit_files(h, {f"wiki/img{i}.png": bytes([i])}, f"image {i}")
    out = h.ok(t, "obsidian_recent_changes", limit=1)
    assert [c["message"] for c in out["changes"]] == ["seed"], "the note commit is found behind the image-only ones"
    assert out["complete"] is True


# --- the write guard of a wiki, status, caps --------------------------------------------------------------------------------
def test_writing_under_the_wiki_folder_needs_confirm_public_but_other_folders_and_private_pages_do_not(h):
    t = h.token()
    refusal = h.fail(t, "obsidian_create_note", path="wiki/p.md", content="# P\n")
    assert "PUBLISH" in refusal and "confirm_public=true" in refusal and "#private" in refusal
    assert not (h.work / "wiki/p.md").exists(), "refused: nothing was written"
    h.ok(t, "obsidian_create_note", path="notes/q.md", content="# Q\n")
    h.ok(t, "obsidian_create_note", path="wiki/hid.md", content="---\ntags: [internal]\n---\n# Hidden\n")
    assert "PUBLISH" in h.fail(t, "obsidian_move_note", src="notes/q.md", dst="wiki/q.md", confirm_public=False)
    assert h.ok(t, "obsidian_move_note", src="notes/q.md", dst="wiki/q.md", confirm_public=True)["moved_from"] == "notes/q.md"


def test_recent_changes_marks_a_page_hidden_by_a_private_tag_as_not_public(h):
    t = h.token()
    h.ok(t, "obsidian_create_note", path="wiki/hid.md", content="---\ntags: [internal]\n---\n# Hidden\n")
    h.ok(t, "obsidian_create_note", path="wiki/shown.md", content="# Shown\n", confirm_public=True)
    files = {f["path"]: f["public"] for c in h.ok(t, "obsidian_recent_changes", limit=2)["changes"] for f in c["files"]}
    assert files == {"wiki/hid.md": False, "wiki/shown.md": True}


def test_a_huge_commit_lists_only_the_first_files_but_reports_the_true_total(h):
    t = h.token(scopes=("read",))
    commit_files(h, {f"wiki/bulk{i:03}.md": b"# b\n" for i in range(55)}, "bulk import")
    change = h.ok(t, "obsidian_recent_changes", limit=1)["changes"][0]
    assert len(change["files"]) == 50 and change["files_total"] == 55


def test_the_limit_of_every_list_is_honoured_by_lint(h):
    t = h.token()
    h.ok(t, "obsidian_create_note", path="wiki/links.md", content="---\ntags: [internal]\n---\n# L\n[a](gone1.md) [b](gone2.md) [c](gone3.md)\n")
    out = h.ok(t, "obsidian_lint", limit=2)
    assert len(out["broken_links"]) == 2 and out["counts"]["broken_links"] == 4 and out["truncated"] is True
    assert h.ok(t, "obsidian_lint", limit=10)["truncated"] is False


def test_vault_status_tells_an_agent_where_and_what_the_website_publishes(h):
    status = h.ok(h.token(scopes=("read",)), "obsidian_vault_status")
    assert (status["kind"], status["wiki_dir"]) == ("llm_wiki", "wiki")
    assert status["publication"] == {"public_folder": "wiki", "private_tags": ["private", "internal"], "public_tags": []}
    vaults = h.ok(h.token(scopes=("read",), name="r2"), "obsidian_list_vaults")["vaults"]
    assert (vaults[0]["kind"], vaults[0]["wiki_dir"]) == ("llm_wiki", "wiki")


def test_a_custom_wiki_folder_drives_lint_status_and_the_write_guard(tmp_path):
    seed = {"kb/wiki/index.md": "# Index\n[a](a.md)\n", "kb/wiki/a.md": "---\nsources: [x]\n---\n# A\n", "wiki/elsewhere.md": "# E\n", "raw/x.md": "# raw\n"}
    harness = Harness(tmp_path, seed=seed, vault_form={"kind": "llm_wiki", "wiki_dir": "kb/wiki", "private_tags": "private"})
    with harness.client:
        t = harness.token()
        assert harness.ok(t, "obsidian_vault_status")["publication"]["public_folder"] == "kb/wiki"
        lint = harness.ok(t, "obsidian_lint")
        assert lint["scope"] == "kb/wiki/" and lint["missing_sources"] == [] and lint["orphans"] == []
        assert "PUBLISH" in harness.fail(t, "obsidian_create_note", path="kb/wiki/new.md", content="# N\n")
        harness.ok(t, "obsidian_create_note", path="wiki/plain.md", content="# P\n")  # the DEFAULT folder is just a folder here
        assert harness.con.client().get("/n/kb/wiki/a").status_code == 200
        assert harness.con.client().get("/n/wiki/elsewhere").status_code == 404


def test_a_search_that_gives_up_says_so_instead_of_pretending_there_was_nothing(h, monkeypatch):
    from obsidian_share.sync.repo import GitRepo

    t = h.token(scopes=("read",))
    for i in range(12):
        commit_files(h, {f"wiki/img{i}.png": bytes([i])}, f"image {i}")
    monkeypatch.setattr(GitRepo, "MAX_SCANNED_COMMITS", 5)
    monkeypatch.setattr(GitRepo, "_LOG_PAGE", 2)
    out = h.ok(t, "obsidian_recent_changes", limit=1)
    assert out["changes"] == [] and out["complete"] is False, "the note commit is older than the scan cap: not 'no changes'"


def test_an_author_name_cannot_shift_the_fields_of_the_history(h):
    import os
    import subprocess

    t = h.token(scopes=("read",))
    (h.work / "wiki/forge.md").write_text("# F\n", encoding="utf-8")
    h.git("add", "wiki/forge.md")
    evil = "Eve\x1f1999-01-01T00:00:00+00:00\x1fFORGED SUBJECT"
    env = {**os.environ, "GIT_AUTHOR_NAME": evil, "GIT_COMMITTER_NAME": "c", "GIT_AUTHOR_EMAIL": "e@e", "GIT_COMMITTER_EMAIL": "c@c"}
    subprocess.run(["git", "-C", str(h.work), "commit", "-qm", "real subject", "--no-verify"], env=env, check=True)
    change = h.ok(t, "obsidian_recent_changes", limit=1)["changes"][0]
    assert change["message"] == "real subject" and change["date"].startswith("20") and change["author"] == evil


def test_a_vault_whose_repository_would_refuse_every_write_is_not_reported_as_writable(h):
    t = h.token(scopes=("read",))
    assert h.ok(t, "obsidian_vault_status")["writable"] is True
    h.git("checkout", "--detach")  # a detached HEAD: the server must not commit there
    status = h.ok(t, "obsidian_vault_status")
    assert status["writable"] is False and status["read_only_reason"], status
    assert h.ok(t, "obsidian_list_vaults")["vaults"][0]["writable"] is False
