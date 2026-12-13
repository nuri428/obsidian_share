"""An LLM wiki publishes ONLY its folder: not through frontmatter, not through images, not through search."""

import pytest

from obsidian_share.render.context import context_for
from obsidian_share.render.markdown import render_markdown
from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.profiles import LLM_WIKI, ProfileError, validate_wiki_dir

FILES = {
    "wiki/index.md": "# Index\n",
    "wiki/page.md": (
        "# Page\nSee [details](../raw/acme-layoffs-2027.md) and [more][r].\n"
        "![ok](img/ok.png) ![scan](../raw/scan.png) ![ref][s]\n\n[r]: ../raw/merger-plan.md\n[s]: ../raw/scan2.png\n"
    ),
    "raw/pub.md": "---\npublish: true\n---\n# Digital garden export\n",
    "raw/acme-layoffs-2027.md": "# Private\n",
}


@pytest.fixture
def snap(tmp_path):
    for rel, text in FILES.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    for rel in ("wiki/img/ok.png", "raw/scan.png", "raw/scan2.png"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(b"\x89PNG")
    return VaultIndex.build(tmp_path, LLM_WIKI.default_rules()).snapshot()


def test_frontmatter_publish_true_outside_the_wiki_folder_does_not_publish(snap):
    record = snap.get("raw/pub.md")
    assert record is not None and not record.visibility.public and "outside the published folder wiki/" in record.visibility.reason
    assert snap.get("wiki/page.md").visibility.public
    assert "raw/pub.md" not in {r.path for r in snap.records(public_only=True)}
    assert all("raw/pub.md" != n["id"] for n in snap.graph(public_only=True)["nodes"])


def test_a_wiki_page_cannot_publish_an_attachment_outside_the_folder_by_embedding_it(snap):
    assert snap.public_assets() == frozenset({"wiki/img/ok.png"})


def test_an_existing_unserved_image_renders_exactly_like_a_missing_one(snap):
    ctx = context_for(snap, public_only=True)
    html = render_markdown("![x](../raw/scan.png) ![y](../raw/nothing.png) ![ok](img/ok.png)", ctx, current_path="wiki/page.md").html
    assert 'src="/assets/wiki/img/ok.png"' in html
    assert "raw/scan.png" not in html and "/assets/raw" not in html
    assert html.count("<img") == 1, "only the served image becomes an <img>; the others are plain alt text, whether they exist or not"
    full = render_markdown("![x](../raw/scan.png)", context_for(snap, public_only=False), current_path="wiki/page.md").html
    assert "/assets/raw/scan.png" in full, "the unfiltered (owner) context still resolves it"


def test_public_search_neither_matches_nor_quotes_what_the_page_renders_away(snap):
    for hidden in ("acme-layoffs", "raw/acme", "merger-plan", "scan2.png"):
        assert snap.search(hidden, public_only=True) == [], hidden
    snippets = " ".join(hit["snippet"] for hit in snap.search("see", public_only=True))
    assert "../raw" not in snippets and "merger" not in snippets and "details" in snippets
    owner = snap.search("merger-plan", public_only=False)
    assert [hit["path"] for hit in owner] == ["wiki/page.md"], "the owner (MCP) still finds it by destination"


@pytest.mark.parametrize("raw", ["raw", "Raw", "raw/wiki", "SCHEMA.md", "schema.md"])
def test_the_wiki_folder_cannot_be_the_private_source_folder_or_collide_with_the_schema(raw):
    with pytest.raises(ProfileError):
        validate_wiki_dir(raw)


def test_a_nested_folder_named_raw_is_fine():
    assert validate_wiki_dir("knowledge/raw") == "knowledge/raw"


def test_editing_the_rules_in_the_console_cannot_drop_or_move_the_publication_boundary():
    from obsidian_share.admin.forms import parse_rules
    from tests.unit.test_glob_and_forms_hardening import form_for

    current = LLM_WIKI.default_rules(wiki_dir="wiki", private_tags=("private",))
    edited = parse_rules(form_for(current, include_globs="**\nraw/**", public_tags="public"), current=current, is_admin=True)
    assert edited.scope == "wiki/", "include globs and tags are editable, the folder boundary is not"
    assert edited.include_globs == ("**", "raw/**")


def test_a_rules_edit_that_adds_a_broad_include_still_publishes_only_inside_the_folder(tmp_path):
    rules = LLM_WIKI.default_rules()
    from dataclasses import replace

    broad = replace(rules, include_globs=("**",), public_tags=("public",))
    (tmp_path / "raw").mkdir()
    (tmp_path / "raw" / "t.md").write_text("# T\n#public\n", encoding="utf-8")
    (tmp_path / "wiki").mkdir()
    (tmp_path / "wiki" / "t.md").write_text("# T\n", encoding="utf-8")
    snap = VaultIndex.build(tmp_path, broad).snapshot()
    assert [r.path for r in snap.records(public_only=True)] == ["wiki/t.md"]
