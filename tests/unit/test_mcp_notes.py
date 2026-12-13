"""Disk-edit helpers behind the MCP write tools (stage 6)."""

import hashlib
import os
import stat
import time

import pytest

from obsidian_share.mcp.notes import (
    NoteWriteError,
    append_text,
    atomic_write,
    encode_like,
    read_for_edit,
    rewrite_wikilinks,
    set_frontmatter_flag,
)

BOM = b"\xef\xbb\xbf"


# --- encoding fidelity ----------------------------------------------------------------------------
def test_new_notes_are_utf8_lf():
    assert encode_like(None, "한글\n둘째") == "한글\n둘째".encode()


def test_a_bom_and_crlf_in_the_original_survive_an_edit():
    original = BOM + "# 제목\r\n본문\r\n".encode()
    out = encode_like(original, "# 제목\n새 본문\n")
    assert out == BOM + "# 제목\r\n새 본문\r\n".encode()


def test_lf_files_stay_lf_and_mixed_text_is_normalised_to_the_dominant_style():
    assert encode_like(b"a\nb\n", "x\r\ny\n") == b"x\ny\n"
    assert encode_like(b"a\r\nb\r\nc\n", "x\ny\n") == b"x\r\ny\r\n", "mostly CRLF stays CRLF"


# --- atomic write -----------------------------------------------------------------------------------
def test_atomic_write_creates_parents_and_leaves_no_temp_files(tmp_path):
    atomic_write(tmp_path, "폴더/하위/노트.md", "내용".encode())
    assert (tmp_path / "폴더/하위/노트.md").read_text(encoding="utf-8") == "내용"
    assert [p.name for p in (tmp_path / "폴더/하위").iterdir()] == ["노트.md"]


def test_atomic_write_keeps_the_mode_of_an_existing_file(tmp_path):
    note = tmp_path / "n.md"
    note.write_text("old")
    os.chmod(note, 0o600)
    atomic_write(tmp_path, "n.md", b"new")
    assert stat.S_IMODE(note.stat().st_mode) == 0o600 and note.read_text() == "new"


@pytest.mark.parametrize("bad", ["../escape.md", "/abs.md", ".git/config.md", ".obsidian/x.md", "a/../../b.md"])
def test_atomic_write_refuses_paths_outside_the_vault(tmp_path, bad):
    with pytest.raises(NoteWriteError):
        atomic_write(tmp_path, bad, b"x")
    assert list(tmp_path.rglob("*.md")) == []


def test_atomic_write_refuses_to_write_through_a_symlink(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "link.md").symlink_to(outside)
    with pytest.raises(NoteWriteError):
        atomic_write(vault, "link.md", b"pwn")
    assert outside.read_text() == "secret"


# --- reading for edit ---------------------------------------------------------------------------------
def test_read_for_edit_returns_normalised_text_and_the_disk_sha(tmp_path):
    raw = BOM + "안녕\r\n둘째\r\n".encode()
    (tmp_path / "a.md").write_bytes(raw)
    read, text = read_for_edit(tmp_path, "a.md")
    assert text == "안녕\n둘째\n", "LF and no BOM for editing; encode_like restores both"
    assert read.sha == hashlib.sha256(raw).hexdigest() and read.data == raw


def test_read_for_edit_refuses_missing_oversize_and_binary_notes(tmp_path, monkeypatch):
    with pytest.raises(NoteWriteError, match="not found"):
        read_for_edit(tmp_path, "nope.md")
    (tmp_path / "bin.md").write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(NoteWriteError, match="UTF-8"):
        read_for_edit(tmp_path, "bin.md")
    monkeypatch.setattr("obsidian_share.mcp.notes.MAX_NOTE_BYTES", 10)
    (tmp_path / "big.md").write_bytes(b"x" * 50)
    with pytest.raises(NoteWriteError, match="too large"):
        read_for_edit(tmp_path, "big.md")


# --- frontmatter flag ---------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "before,after",
    [
        ("# T\nbody\n", "---\npublish: true\n---\n# T\nbody\n"),
        ("---\ntitle: X\n---\nbody\n", "---\ntitle: X\npublish: true\n---\nbody\n"),
        ("---\npublish: false\ntitle: X\n---\nbody\n", "---\npublish: true\ntitle: X\n---\nbody\n"),
        ("---\nPublish: no\n---\nb\n", "---\nPublish: no\npublish: true\n---\nb\n"),
        ("---\r\ntitle: X\r\n---\r\nbody\r\n", "---\r\ntitle: X\r\npublish: true\r\n---\r\nbody\r\n"),
        ("---\n---\nbody\n", "---\npublish: true\n---\nbody\n"),
    ],
)
def test_set_frontmatter_flag(before, after):
    assert set_frontmatter_flag(before, "publish", True) == after


def test_set_frontmatter_flag_false_and_only_touches_the_top_level_key():
    text = "---\nmeta:\n  publish: true\ntags: [a]\n---\nbody publish: true\n"
    out = set_frontmatter_flag(text, "publish", False)
    assert "  publish: true" in out and "\npublish: false\n" in out and out.endswith("body publish: true\n")


def test_a_dash_line_inside_the_body_is_not_mistaken_for_frontmatter():
    text = "intro\n---\nnot frontmatter\n---\n"
    assert set_frontmatter_flag(text, "publish", True).startswith("---\npublish: true\n---\nintro\n---")


# --- append ---------------------------------------------------------------------------------------------
def test_append_adds_a_separating_newline_exactly_once():
    assert append_text("a\n", "b") == "a\nb\n"
    assert append_text("a", "b") == "a\nb\n"
    assert append_text("a\n", "b\n") == "a\nb\n"
    assert append_text("", "b") == "b\n"


def test_append_under_a_heading_lands_at_the_end_of_that_section():
    text = "# T\n\n## Todo\n- a\n\n## Done\n- z\n"
    assert append_text(text, "- b", heading="Todo") == "# T\n\n## Todo\n- a\n- b\n\n## Done\n- z\n"
    assert append_text(text, "- y", heading="Done") == "# T\n\n## Todo\n- a\n\n## Done\n- z\n- y\n"


def test_append_under_a_parent_heading_goes_after_its_subsections():
    text = "## A\nx\n### A1\ny\n## B\nz\n"
    assert append_text(text, "new", heading="A") == "## A\nx\n### A1\ny\nnew\n## B\nz\n"


def test_append_ignores_headings_inside_code_fences_and_reports_a_missing_heading():
    text = "```\n## Fake\n```\n## Real\nx\n"
    assert append_text(text, "n", heading="Real").endswith("x\nn\n")
    with pytest.raises(NoteWriteError, match="Fake"):
        append_text(text, "n", heading="Fake")


# --- link rewriting ---------------------------------------------------------------------------------------
def rewrite(text, resolves_to="old/Note.md", target="new/Renamed"):
    return rewrite_wikilinks(
        text, source="old/Note.md", new_target=lambda raw: target,
        resolves=lambda raw: resolves_to if raw in {"Note", "old/Note"} else None,
    )


def test_rewrite_keeps_alias_heading_and_embed_markers():
    text = "[[Note]] [[Note|별칭]] [[Note#Sec]] [[Note#Sec|x]] ![[Note]] [[Other]]"
    assert rewrite(text) == "[[new/Renamed]] [[new/Renamed|별칭]] [[new/Renamed#Sec]] [[new/Renamed#Sec|x]] ![[new/Renamed]] [[Other]]"


def test_rewrite_leaves_code_blocks_and_inline_code_alone():
    text = "`[[Note]]` and [[Note]]\n```\n[[Note]]\n```\n"
    assert rewrite(text) == "`[[Note]]` and [[new/Renamed]]\n```\n[[Note]]\n```\n"


# --- review findings: adversarial input must never stall the process ---------------------------------------
def timed(fn, *args, **kwargs):
    started = time.perf_counter()
    result = fn(*args, **kwargs)
    return result, time.perf_counter() - started


@pytest.mark.parametrize("size", [50_000, 2_000_000])
def test_heading_search_is_linear_on_adversarial_lines(size):
    text = "# a" + " " * size + "x\n## " + "#" * 1000 + "\nbody\n"
    _, took = timed(lambda: append_text(text, "n", heading="a" + " " * size + "x"))
    assert took < 1.5, f"{took:.1f}s"


@pytest.mark.parametrize("payload", ["[[a" * 100_000, "[[" + "a#" * 100_000, "![[" + "|" * 200_000 + "x", "[[a|" + "[" * 200_000])
def test_wikilink_rewriting_is_linear_on_adversarial_text(payload):
    out, took = timed(rewrite_wikilinks, payload, source="x.md", resolves=lambda raw: None, new_target=lambda raw: raw)
    assert out == payload and took < 1.5, f"{took:.1f}s"


def test_closing_hashes_are_trimmed_from_headings_without_regex_backtracking():
    text = "## Plan ##\nx\n## Done\ny\n"
    assert append_text(text, "n", heading="Plan") == "## Plan ##\nx\nn\n## Done\ny\n"
    assert append_text("## C#\nx\n", "n", heading="C#") == "## C#\nx\nn\n", "a # that is part of the title stays"


def test_every_leading_bom_is_dropped_so_the_guard_and_the_index_agree():
    assert encode_like(None, "\ufeff\ufeffhello") == b"hello"
    assert encode_like(b"\xef\xbb\xbfold", "\ufeff\ufeffnew") == b"\xef\xbb\xbfnew"


def test_all_duplicate_frontmatter_keys_are_rewritten():
    text = "---\npublish: true\ntitle: x\npublish: yes\n---\nb\n"
    assert set_frontmatter_flag(text, "publish", False) == "---\npublish: false\ntitle: x\npublish: false\n---\nb\n"


def test_heading_errors_can_hide_the_notes_contents():
    with pytest.raises(NoteWriteError) as hidden:
        append_text("# Secret title\n", "n", heading="Nope", list_headings=False)
    assert "Secret title" not in str(hidden.value)


def test_zero_width_characters_cannot_disguise_a_blocked_folder():
    from obsidian_share.vault.paths import PathError, normalize_rel

    for sneaky in [".git\u200b/x.md", ".g\u200bit/x.md", ".obsidian\u2060/x.md", "a/.\u200dgit/config.md"]:
        with pytest.raises(PathError):
            normalize_rel(sneaky)


def test_a_symlink_that_points_inside_the_vault_is_not_written_through(tmp_path):
    (tmp_path / "real.md").write_text("original")
    (tmp_path / "link.md").symlink_to(tmp_path / "real.md")
    with pytest.raises(NoteWriteError, match="symbolic link"):
        atomic_write(tmp_path, "link.md", b"overwritten")
    assert (tmp_path / "real.md").read_text() == "original"
    assert (tmp_path / "link.md").is_symlink()


def test_a_symlinked_parent_directory_is_not_written_through(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "dir").symlink_to(tmp_path / "real", target_is_directory=True)
    with pytest.raises(NoteWriteError):
        atomic_write(tmp_path, "dir/new.md", b"x")
    assert list((tmp_path / "real").iterdir()) == []
