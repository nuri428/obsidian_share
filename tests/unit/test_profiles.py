"""Vault kinds and their profiles: defaults only, never a way around the core's privacy guards (stage 12)."""

import tempfile
from pathlib import Path

import pytest

from obsidian_share.vault.config import VaultConfig
from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.parser import parse_note
from obsidian_share.vault.profiles import (
    KINDS,
    LLM_WIKI,
    OBSIDIAN,
    ProfileError,
    profile_for,
    validate_wiki_dir,
)
from obsidian_share.vault.visibility import PublishRules, evaluate


def test_the_two_kinds_and_a_safe_lookup():
    assert KINDS == ("obsidian", "llm_wiki")
    assert profile_for("obsidian") is OBSIDIAN and profile_for("llm_wiki") is LLM_WIKI
    with pytest.raises(ProfileError):
        profile_for("notion")


def test_an_obsidian_vault_gets_exactly_the_defaults_it_always_had():
    assert OBSIDIAN.default_rules() == PublishRules()
    assert OBSIDIAN.scaffold() == {}
    assert OBSIDIAN.landing_path() is None


def test_an_llm_wiki_is_private_by_default_and_publishes_only_its_wiki_folder():
    rules = LLM_WIKI.default_rules(wiki_dir="wiki", private_tags=("private",))
    assert rules.default_policy == "opt_in"
    assert rules.include_globs == ("wiki/**",)
    assert rules.public_tags == () and rules.private_tags == ("private",)
    assert rules.frontmatter_keys == ("publish",) and ".obsidian/**" in rules.exclude_globs


def _visibility(rules: PublishRules, path: str, text: str = "# T\n") -> bool:
    return evaluate(path, parse_note(text), rules).public


def test_the_wiki_folder_is_public_everything_else_is_private_and_a_private_tag_wins_inside_the_folder():
    rules = LLM_WIKI.default_rules(wiki_dir="wiki", private_tags=("private", "internal", "비공개"))
    assert _visibility(rules, "wiki/concepts/attention.md")
    assert not _visibility(rules, "raw/paper.md") and not _visibility(rules, "notes/idea.md") and not _visibility(rules, "SCHEMA.md")
    for tag in ("private", "internal", "비공개"):
        assert not _visibility(rules, "wiki/secret.md", f"---\ntags: [{tag}]\n---\n# S\n"), tag
        assert not _visibility(rules, "wiki/secret.md", f"# S\n#{tag}\n"), tag
    assert not _visibility(rules, "wiki/x.md", "---\npublish: false\n---\n# X\n"), "an explicit veto still wins"
    for outside in ("notes/chosen.md", "raw/paper.md", "SCHEMA.md", "wiki2/x.md"):
        assert not _visibility(rules, outside, "---\npublish: true\n---\n# C\n"), f"{outside}: nothing outside the folder is public, whatever the frontmatter says"
    assert not _visibility(rules, "raw/t.md", "# T\n#public #publish\n")
    assert not _visibility(rules, "wiki/x.md", "%% #internal %%\n# X\n"), "a private marker inside a comment still counts"


def test_a_custom_wiki_folder_moves_the_public_area():
    rules = LLM_WIKI.default_rules(wiki_dir="지식/위키", private_tags=("private",))
    assert rules.include_globs == ("지식/위키/**",)
    assert _visibility(rules, "지식/위키/a.md") and not _visibility(rules, "wiki/a.md")


@pytest.mark.parametrize("raw,clean", [("wiki", "wiki"), ("wiki/", "wiki"), (" wiki ", "wiki"), ("knowledge/base", "knowledge/base"), ("위키", "위키"), ("a-b_c", "a-b_c")])
def test_valid_wiki_folders_are_normalised(raw, clean):
    assert validate_wiki_dir(raw) == clean


@pytest.mark.parametrize("raw", ["", "  ", "/", "/abs", "..", "a/../b", ".git", ".obsidian", "wiki/.git", "x" * 101, "a\nb", "a\x00b", "wiki*", "wiki?", "a//b/..", "."])
def test_hostile_or_malformed_wiki_folders_are_refused(raw):
    with pytest.raises(ProfileError):
        validate_wiki_dir(raw)


def test_the_vault_config_validates_kind_and_folder():
    base = {"slug": "w", "name": "W", "source_type": "local", "local_path": Path("/x")}
    assert VaultConfig(**base).kind == "obsidian" and VaultConfig(**base).wiki_dir == "wiki"
    assert VaultConfig(**base, kind="llm_wiki", wiki_dir="kb").wiki_dir == "kb"
    with pytest.raises(ValueError):
        VaultConfig(**base, kind="bogus")
    with pytest.raises(ValueError):
        VaultConfig(**base, kind="llm_wiki", wiki_dir="../etc")


# --- the starter template ----------------------------------------------------------------------------------------
def test_the_scaffold_has_the_wiki_files_and_only_those_files_are_public():
    files = LLM_WIKI.scaffold(wiki_dir="wiki", private_tags=("private", "internal"))
    assert set(files) == {"wiki/index.md", "wiki/log.md", "SCHEMA.md", "raw/README.md"}
    rules = LLM_WIKI.default_rules(wiki_dir="wiki", private_tags=("private", "internal"))
    public = {path for path, text in files.items() if _visibility(rules, path, text)}
    assert public == {"wiki/index.md", "wiki/log.md"}, "the schema and the sources folder stay private"


def test_the_scaffold_is_valid_notes_whose_links_all_resolve():
    files = LLM_WIKI.scaffold(wiki_dir="wiki", private_tags=("private",))
    with tempfile.TemporaryDirectory() as tmp:
        for rel, text in files.items():
            assert not parse_note(text).bad_frontmatter, rel
            target = Path(tmp) / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        snap = VaultIndex.build(Path(tmp), LLM_WIKI.default_rules()).snapshot()
        assert {p for p in snap.paths()} == set(files)
        assert [p for p in files if snap.unresolved(p)] == [], "no broken links in the template"
        assert snap.backlinks("wiki/log.md") != [] and snap.outlinks("wiki/index.md") != []


def test_the_schema_tells_the_agent_the_folder_the_private_tags_and_the_publishing_rule():
    schema = LLM_WIKI.scaffold(wiki_dir="지식", private_tags=("private", "internal"))["SCHEMA.md"]
    for needle in ("지식/", "`private`", "`internal`", "confirm_public", "obsidian_lint", "obsidian_recent_changes", "sources"):
        assert needle in schema, needle
    assert "wiki/" not in schema.replace("지식/", ""), "no leftover default folder name"


def test_the_landing_page_is_the_wiki_index():
    assert LLM_WIKI.landing_path(wiki_dir="kb") == "kb/index.md"
