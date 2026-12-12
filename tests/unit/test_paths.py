import unicodedata

import pytest

from obsidian_share.vault.paths import (
    PathError,
    ensure_note_path,
    normalize_rel,
    resolve_in_vault,
)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "/etc/passwd",
        "../secret.md",
        "a/../../secret.md",
        "a/../b.md",
        "a\x00b.md",
        ".git/config",
        ".obsidian/workspace.json",
        ".trash/old.md",
        "notes/.git/config",
        "C:\\windows\\x.md",
    ],
)
def test_normalize_rejects_dangerous_paths(bad):
    with pytest.raises(PathError):
        normalize_rel(bad)


def test_normalize_strips_dot_prefix_and_backslashes():
    assert normalize_rel("./a\\b/c.md") == "a/b/c.md"


def test_normalize_collapses_duplicate_slashes():
    assert normalize_rel("a//b///c.md") == "a/b/c.md"


def test_normalize_converts_nfd_to_nfc():
    nfd = unicodedata.normalize("NFD", "노트/한글.md")
    assert nfd != "노트/한글.md"
    assert normalize_rel(nfd) == "노트/한글.md"


def test_ensure_note_path_requires_md_extension():
    assert ensure_note_path("a/b.md") == "a/b.md"
    with pytest.raises(PathError):
        ensure_note_path("a/b.txt")


def test_resolve_in_vault_stays_inside(tmp_path):
    target = resolve_in_vault(tmp_path, "a/b.md")
    assert target == (tmp_path / "a" / "b.md").resolve()


def test_resolve_in_vault_blocks_symlink_escape(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("x")
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "link").symlink_to(outside)
    with pytest.raises(PathError):
        resolve_in_vault(vault, "link/secret.md")


def test_resolve_in_vault_finds_nfd_file_on_disk(tmp_path):
    nfd_name = unicodedata.normalize("NFD", "한글.md")
    (tmp_path / nfd_name).write_text("hi")
    resolved = resolve_in_vault(tmp_path, "한글.md", must_exist=True)
    assert resolved.read_text() == "hi"
