"""Standard Markdown links through the MCP tools: reading, graph, and move_note (stage 12)."""

import contextlib

import pytest

from tests.integration.test_mcp_server import Harness

SEED = {
    "wiki/index.md": "---\npublish: true\n---\n# Index\n[Attention](concepts/attention.md) [Ada](../people/ada.md) [Gone](concepts/missing.md)\n",
    "wiki/concepts/attention.md": "---\npublish: true\n---\n# Attention\nback [home](../index.md) and ![flow](../img/flow.png) ![no](../img/nope.png) [o](../other.md#Intro)\n",
    "wiki/other.md": "---\npublish: true\n---\n# Other\n[a](concepts/attention.md#Heads) and [[attention]]\n",
    "wiki/draft-linker.md": "# Draft linker\n[a](concepts/attention.md)\n",
    "people/ada.md": "---\ntags: [private]\n---\n# Ada\n[wiki](../wiki/index.md)\n",
    "wiki/img/flow.png": "not really a png",
}


@pytest.fixture
def h(tmp_path):
    harness = Harness(tmp_path, seed=SEED)
    with harness.client:
        yield harness


def test_reading_a_note_reports_standard_links_in_both_directions(h):
    t = h.token(scopes=("read",))
    index = h.ok(t, "obsidian_read_note", path="wiki/index.md")
    assert index["outlinks"] == ["wiki/concepts/attention.md", "people/ada.md"]
    assert index["unresolved_links"] == ["concepts/missing.md"]
    attention = h.ok(t, "obsidian_read_note", path="wiki/concepts/attention.md")
    assert attention["backlinks"] == ["wiki/draft-linker.md", "wiki/index.md", "wiki/other.md"]
    assert attention["unresolved_links"] == ["../img/nope.png"], "an existing image is fine, a missing one is reported"
    assert "wiki/index.md" in attention["outlinks"] and "wiki/other.md" in attention["outlinks"]


def test_the_link_graph_uses_standard_links_and_has_no_ghost_for_an_existing_image(h):
    graph = h.ok(h.token(scopes=("read",)), "obsidian_get_links", path="wiki/concepts/attention.md", depth=1)
    ids = {n["id"] for n in graph["nodes"]}
    assert {"wiki/index.md", "wiki/other.md", "wiki/concepts/attention.md"} <= ids
    assert not any("flow.png" in n["id"] for n in graph["nodes"])


def test_the_public_website_follows_standard_links_but_not_into_private_notes(h):
    page = h.con.client().get("/n/wiki/index").text
    assert 'href="/n/wiki/concepts/attention"' in page
    assert "people/ada" not in page and "/n/people" not in page, "the private note's path is not revealed"
    assert '<span class="wikilink broken">Ada</span>' in page, "only the text the author wrote remains, as for any missing note"
    assert '<span class="wikilink broken">Gone</span>' in page, "and it is indistinguishable from a link to a note that does not exist"
    assert h.con.client().get("/assets/wiki/img/flow.png").status_code == 200, "an image embedded by a public note is public"


def test_moving_a_note_rewrites_standard_links_everywhere_in_one_commit(h):
    t = h.token()
    before = int(h.git("rev-list", "--count", "HEAD"))
    out = h.ok(t, "obsidian_move_note", src="wiki/concepts/attention.md", dst="wiki/archive/2026/attention-heads.md")
    assert out["moved_from"] == "wiki/concepts/attention.md"
    assert out["links_updated"] == ["wiki/draft-linker.md", "wiki/index.md", "wiki/other.md"]
    assert int(h.git("rev-list", "--count", "HEAD")) == before + 1, "a single commit"

    index = h.read("wiki/index.md").decode()
    assert "[Attention](archive/2026/attention-heads.md)" in index and "[Gone](concepts/missing.md)" in index
    other = h.read("wiki/other.md").decode()
    assert "[a](archive/2026/attention-heads.md#Heads)" in other, "the fragment survives"
    assert "[[attention-heads]]" in other, "the wikilink is rewritten as before"
    moved = h.read("wiki/archive/2026/attention-heads.md").decode()
    assert "[home](../../index.md)" in moved and "![flow](../../img/flow.png)" in moved
    assert "![no](../img/nope.png)" in moved, "a link that was already broken is left as it was"
    assert "[o](../../other.md#Intro)" in moved

    t_read = h.token(scopes=("read",), name="r")
    after = h.ok(t_read, "obsidian_read_note", path="wiki/archive/2026/attention-heads.md")
    assert after["backlinks"] == ["wiki/draft-linker.md", "wiki/index.md", "wiki/other.md"]
    assert after["unresolved_links"] == ["../img/nope.png"], "an already broken link is carried over untouched"
    graph = h.ok(t_read, "obsidian_get_links", path="wiki/index.md", depth=1)
    assert "ghost:concepts/attention.md" not in str(graph), "the old name no longer dangles"


def test_a_note_with_uncommitted_edits_is_not_touched_by_a_move_even_when_it_links_with_standard_links(h):
    t = h.token()
    (h.work / "wiki/draft-linker.md").write_text("# Draft linker\nMY EDIT [a](concepts/attention.md)\n", encoding="utf-8")
    h.con.registry.get("main").index.update_files(["wiki/draft-linker.md"])
    out = h.ok(t, "obsidian_move_note", src="wiki/concepts/attention.md", dst="wiki/concepts/renamed.md")
    assert out["links_skipped_uncommitted"] == ["wiki/draft-linker.md"]
    assert h.read("wiki/draft-linker.md") == b"# Draft linker\nMY EDIT [a](concepts/attention.md)\n"


def test_a_refused_commit_puts_every_rewritten_link_and_the_moved_note_back(h, monkeypatch):
    from obsidian_share.sync.gitcmd import GitError

    t = h.token()
    snapshot = {p: h.read(p) for p in ("wiki/index.md", "wiki/other.md", "wiki/concepts/attention.md")}
    runtime = h.con.registry.get("main")
    monkeypatch.setattr(runtime.worker.repo, "commit_paths", lambda *a, **k: (_ for _ in ()).throw(GitError("refused", detail="x")))
    h.fail(t, "obsidian_move_note", src="wiki/concepts/attention.md", dst="wiki/archive/2026/attention-heads.md")
    assert {p: h.read(p) for p in snapshot} == snapshot
    assert not (h.work / "wiki/archive").exists() or not any((h.work / "wiki/archive").rglob("*.md"))
    assert h.git("status", "--porcelain") == ""


def test_moving_into_a_different_folder_keeps_root_fallback_links_alive(h):
    t = h.token()
    (h.work / "wiki/rootish.md").write_text("# Rootish\n[ada](people/ada.md)\n", encoding="utf-8")
    h.git("add", "wiki/rootish.md")
    h.runner.run(h.work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "r", "--no-verify")
    h.con.registry.get("main").index.update_files(["wiki/rootish.md"])
    assert h.ok(h.token(scopes=("read",), name="r"), "obsidian_read_note", path="wiki/rootish.md")["outlinks"] == ["people/ada.md"]
    h.ok(t, "obsidian_move_note", src="wiki/rootish.md", dst="wiki/a/b/rootish.md")
    assert "[ada](../../../people/ada.md)" in h.read("wiki/a/b/rootish.md").decode()


def test_a_link_form_the_rewriter_cannot_edit_is_reported_not_silently_broken(tmp_path):
    seed = {
        "wiki/my_note.md": "# Mine\n",
        "wiki/escaped.md": "see [it](my\\_note.md) and [plain](my_note.md)\n",  # backslash escape: a link to the file for the renderer
        "wiki/refs.md": "[x][r]\n\n[r]: my_note.md\n",
        "wiki/wrapped.md": "[a long\nlink text](my_note.md)\n",
        "wiki/coded.md": "[`my_note()`](my_note.md)\n",
    }
    harness = Harness(tmp_path, seed=seed)
    with harness.client:
        t = harness.token(scopes=("read", "write"))
        out = harness.ok(t, "obsidian_move_note", src="wiki/my_note.md", dst="wiki/moved/my_note.md", confirm_public=True)
        assert out["links_updated"] == ["wiki/coded.md", "wiki/escaped.md", "wiki/refs.md", "wiki/wrapped.md"], "reference definitions, wrapped text and code in the text are rewritten"
        assert "[plain](moved/my_note.md)" in harness.ok(t, "obsidian_read_note", path="wiki/escaped.md")["content"], "its editable link was fixed, only the escaped one remains"
        assert out["links_not_updated"] == ["wiki/escaped.md"] and "by hand" in out["warning"]
        assert harness.ok(t, "obsidian_read_note", path="wiki/refs.md")["content"].endswith("[r]: moved/my_note.md\n")
        assert "[`my_note()`](moved/my_note.md)" in harness.ok(t, "obsidian_read_note", path="wiki/coded.md")["content"]


@contextlib.contextmanager
def moved(root, seed, src, dst, *, dirty: dict[str, str] | None = None):
    root.mkdir(parents=True, exist_ok=True)
    harness = Harness(root, seed=seed)
    with harness.client:
        t = harness.token(scopes=("read", "write"))
        for rel, text in (dirty or {}).items():
            (harness.work / rel).write_text(text, encoding="utf-8")  # uncommitted work
        yield harness, t, harness.ok(t, "obsidian_move_note", src=src, dst=dst, confirm_public=True)


def test_the_moved_notes_own_links_are_checked_too(tmp_path):
    seed = {"a/n.md": "[ok](other.md) and [deep [b [c]]](other.md)\n", "a/other.md": "# Other\n"}
    with moved(tmp_path, seed, "a/n.md", "b/n.md") as (harness, t, out):
        assert out["links_not_updated"] == ["b/n.md"] and "by hand" in out["warning"], "a nested-bracket link in the moved note cannot be rewritten"
        assert "[ok](../a/other.md)" in harness.ok(t, "obsidian_read_note", path="b/n.md")["content"], "the one that can be, was"


def test_moving_a_note_into_the_folder_of_its_linkers_is_not_reported_as_a_failure(tmp_path):
    seed = {"x.md": "# X\n", "wiki/l.md": "[t](../x.md)\n", "wiki/m.md": "[t](x.md)\n"}
    with moved(tmp_path, seed, "x.md", "wiki/x.md") as (harness, t, out):
        assert "links_not_updated" not in out and "warning" not in out, out
        assert harness.ok(t, "obsidian_read_note", path="wiki/x.md")["backlinks"] == ["wiki/l.md", "wiki/m.md"]


@pytest.mark.parametrize("dst", ["wiki/re:view.md", "wiki/Q&A.md"])
def test_a_name_with_a_colon_or_an_ampersand_keeps_its_links_working(tmp_path, dst):
    seed = {"wiki/t.md": "# T\n", "wiki/l.md": "[x](t.md)\n"}
    with moved(tmp_path, seed, "wiki/t.md", dst) as (harness, t, out):
        assert out["links_updated"] == ["wiki/l.md"] and "links_not_updated" not in out
        assert harness.ok(t, "obsidian_read_note", path=dst)["backlinks"] == ["wiki/l.md"]


def test_a_note_with_uncommitted_work_is_listed_as_skipped_not_as_unrewritable(tmp_path):
    seed = {"wiki/t.md": "# T\n", "wiki/l.md": "[a](t.md) [deep [b [c]]](t.md)\n"}
    dirty = {"wiki/l.md": "[a](t.md) [deep [b [c]]](t.md)\nuncommitted\n"}
    with moved(tmp_path, seed, "wiki/t.md", "wiki/u.md", dirty=dirty) as (_harness, _t, out):
        assert out["links_skipped_uncommitted"] == ["wiki/l.md"] and "links_not_updated" not in out


def test_a_link_that_now_resolves_to_the_moved_note_instead_of_another_file_is_reported(tmp_path):
    seed = {"note.md": "# Root note\n", "s.md": "# S\n", "x/l.md": "[a](note.md)\n"}
    with moved(tmp_path, seed, "s.md", "x/note.md") as (_harness, _t, out):
        assert out["links_not_updated"] == ["x/l.md"], "x/l.md meant the root note.md; from its own folder it now finds the moved one"
        assert "by hand" in out["warning"]


def test_a_link_that_was_already_broken_is_not_blamed_on_the_move(tmp_path):
    seed = {"wiki/t.md": "# T\n", "wiki/l.md": "[ok](t.md) [dead](nowhere.md)\n"}
    with moved(tmp_path, seed, "wiki/t.md", "wiki/u.md") as (_harness, _t, out):
        assert out["links_updated"] == ["wiki/l.md"] and "links_not_updated" not in out


def test_a_pdf_and_a_table_wikilink_follow_the_note(tmp_path):
    seed = {"a/s.md": "[pdf](doc.pdf)\n", "a/doc.pdf": "pdf", "z/s.md": "# another s\n", "a/t.md": "| h |\n|---|\n| [[s\\|alias]] |\n"}
    with moved(tmp_path, seed, "a/s.md", "b/c/s.md") as (harness, t, out):
        assert out["links_updated"] == ["a/t.md"] and "links_not_updated" not in out
        assert "[pdf](../../a/doc.pdf)" in harness.ok(t, "obsidian_read_note", path="b/c/s.md")["content"]
        assert harness.ok(t, "obsidian_read_note", path="a/t.md")["content"].endswith("| [[b/c/s\\|alias]] |\n")
