"""Regression tests for findings from the stage-3 security review."""

import time
from pathlib import Path

import pytest

from obsidian_share.render.markdown import RenderContext, render_markdown, slugify
from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.parser import parse_note
from obsidian_share.vault.paths import PathError
from obsidian_share.vault.visibility import PublishRules
from obsidian_share.web.site import SiteSettings


def write(root: Path, rel: str, text: str | bytes) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text if isinstance(text, bytes) else text.encode())


# --- 1. symlinks must never pull files from outside the vault ---------------------------
def test_symlinked_note_outside_vault_is_not_indexed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("---\npublish: true\n---\nTOP SECRET")
    vault = tmp_path / "vault"
    write(vault, "ok.md", "---\npublish: true\n---\nfine")
    (vault / "leak.md").symlink_to(outside / "secret.md")
    (vault / "linked-dir").symlink_to(outside)
    index = VaultIndex.build(vault, PublishRules())
    assert index.paths() == ["ok.md"]
    assert "TOP SECRET" not in " ".join(r.text for r in index.records())


def test_symlinked_note_added_later_is_not_loaded(tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("TOP SECRET")
    vault = tmp_path / "vault"
    vault.mkdir()
    index = VaultIndex.build(vault, PublishRules(default_policy="opt_out"))
    (vault / "late.md").symlink_to(outside)
    index.update_file("late.md")
    assert index.get("late.md") is None


def test_symlinked_asset_is_not_served(tmp_path):
    outside = tmp_path / "secret.png"
    outside.write_bytes(b"x")
    vault = tmp_path / "vault"
    write(vault, "n.md", "---\npublish: true\n---\n![[secret.png]]")
    (vault / "secret.png").symlink_to(outside)
    index = VaultIndex.build(vault, PublishRules())
    assert index.resolve_asset("secret.png") is None
    assert index.public_assets() == frozenset()


# --- 3. private link must look exactly like a missing link ------------------------------
def test_private_wikilink_is_indistinguishable_from_missing():
    ctx = RenderContext(
        resolve_note=lambda t: "Salary.md" if t == "Salary" else None,
        is_public=lambda p: False,
        public_only=True,
    )
    private = render_markdown("[[Salary]]", ctx).html
    missing = render_markdown("[[Nope]]", ctx).html
    assert private.replace("Salary", "X") == missing.replace("Nope", "X")


# --- 4. assets obey the exclude globs ---------------------------------------------------
def test_excluded_folder_assets_are_never_public(tmp_path):
    write(tmp_path, "n.md", "---\npublish: true\n---\n![[a.png]] ![[secret.png]]")
    write(tmp_path, "attachments/a.png", b"x")
    write(tmp_path, "private/secret.png", b"x")
    rules = PublishRules(exclude_globs=("private/**",))
    index = VaultIndex.build(tmp_path, rules)
    assert index.public_assets() == frozenset({"attachments/a.png"})


# --- 5. unicode digits in embed width ---------------------------------------------------
@pytest.mark.parametrize("alias", ["²", "٣", "9" * 5000])
def test_embed_width_alias_never_crashes(alias):
    ctx = RenderContext(resolve_asset=lambda n: "a.png")
    out = render_markdown(f"![[a.png|{alias}]]", ctx).html
    assert "<img" in out and "width=" not in out


def test_embed_width_ascii_digits_still_work():
    ctx = RenderContext(resolve_asset=lambda n: "a.png")
    assert 'width="300"' in render_markdown("![[a.png|300]]", ctx).html


# --- 7. algorithmic DoS -----------------------------------------------------------------
def test_parser_is_linear_on_long_word_runs():
    started = time.perf_counter()
    parse_note("a" * 60_000)
    assert time.perf_counter() - started < 0.5


def test_search_snippet_is_linear_on_bracket_runs(tmp_path):
    write(tmp_path, "n.md", "needle " + "[[" * 20_000)
    index = VaultIndex.build(tmp_path, PublishRules(default_policy="opt_out"))
    started = time.perf_counter()
    index.search("needle", public_only=True)
    assert time.perf_counter() - started < 0.5


def test_transclusion_fanout_is_capped():
    notes = {"Big.md": "BIGBODY"}
    ctx = RenderContext(
        resolve_note=lambda t: "Big.md" if t == "Big" else None,
        read_note=notes.get,
        is_public=lambda p: True,
    )
    out = render_markdown("\n\n".join(["![[Big]]"] * 200), ctx).html
    assert 1 <= out.count("BIGBODY") <= 20


def test_oversized_note_is_not_fully_loaded(tmp_path):
    write(tmp_path, "huge.md", "---\npublish: true\n---\n" + "x" * 3_000_000)
    index = VaultIndex.build(tmp_path, PublishRules())
    assert len(index.get("huge.md").text) < 1_000_000


# --- low-severity items -----------------------------------------------------------------
def test_deleting_a_note_bumps_version(tmp_path):
    write(tmp_path, "a.md", "x")
    index = VaultIndex.build(tmp_path, PublishRules())
    before = index.version
    (tmp_path / "a.md").unlink()
    index.update_file("a.md")
    assert index.version > before and index.get("a.md") is None


def test_public_fingerprint_ignores_private_edits(tmp_path):
    write(tmp_path, "pub.md", "---\npublish: true\n---\nhello")
    write(tmp_path, "priv.md", "---\npublish: false\n---\nsecret")
    index = VaultIndex.build(tmp_path, PublishRules())
    before = index.public_fingerprint()
    write(tmp_path, "priv.md", "---\npublish: false\n---\nedited")
    index.update_file("priv.md")
    assert index.public_fingerprint() == before
    write(tmp_path, "pub.md", "---\npublish: true\n---\nchanged")
    index.update_file("pub.md")
    assert index.public_fingerprint() != before


@pytest.mark.parametrize("heading", ["graph", "local-graph", "search-input", "sidebar", "mode-toggle"])
def test_heading_slugs_never_collide_with_reserved_dom_ids(heading):
    assert slugify(heading) not in {"graph", "local-graph", "search-input", "search-results",
                                    "sidebar", "mode-toggle", "sidebar-toggle"}


def test_accent_color_rejects_trailing_newline():
    assert SiteSettings(accent_color="#ff0000\n").safe_accent == "#7c3aed"


@pytest.mark.parametrize("url", ["javascript:alert(1)", "//evil.example/x.png", "data:image/png;base64,AA"])
def test_logo_url_only_allows_static_or_https(url):
    assert SiteSettings(logo_url=url).safe_logo_url == ""


def test_logo_url_allows_safe_values():
    assert SiteSettings(logo_url="/static/logo.png").safe_logo_url == "/static/logo.png"
    assert SiteSettings(logo_url="https://cdn.example.com/l.png").safe_logo_url == "https://cdn.example.com/l.png"


def test_resolution_is_not_quadratic(tmp_path):
    for i in range(400):
        write(tmp_path, f"n{i}.md", "---\npublish: true\n---\n" + " ".join(f"[[n{(i + j) % 400}]]" for j in range(1, 6)))
    index = VaultIndex.build(tmp_path, PublishRules())
    started = time.perf_counter()
    index.graph(public_only=True)
    index.backlinks("n0.md", public_only=True)
    assert time.perf_counter() - started < 1.0


def test_public_note_is_not_shadowed_by_private_note_of_same_name(tmp_path):
    write(tmp_path, "Idea.md", "---\npublish: false\n---\nprivate root note")
    write(tmp_path, "pub/Idea.md", "---\npublish: true\n---\npublic note")
    index = VaultIndex.build(tmp_path, PublishRules())
    assert index.resolve_link("Idea") == "Idea.md"
    assert index.resolve_link("Idea", public_only=True) == "pub/Idea.md"


def test_update_file_rejects_unsafe_paths(tmp_path):
    index = VaultIndex.build(tmp_path, PublishRules())
    for bad in ("../x.md", ".git/config.md", "notes.txt", "/abs.md"):
        with pytest.raises(PathError):
            index.update_file(bad)


def test_indices_never_share_a_version(tmp_path):
    first = VaultIndex.build(tmp_path, PublishRules())
    second = VaultIndex.build(tmp_path, PublishRules())
    assert first.version != second.version


def test_snippet_keeps_snake_case():
    from obsidian_share.vault.snippet import make_snippet

    assert "snake_case" in make_snippet("a snake_case name and _emph_ text", "snake_case")
