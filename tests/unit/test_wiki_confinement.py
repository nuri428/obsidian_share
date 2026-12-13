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


# --- public search reads the text the page shows, nothing else ------------------------------------------------------------------
def _wiki(tmp_path, body: str):
    for rel, text in {"wiki/page.md": body, "raw/quokka-salary.md": "# Zebra Merger Plan\n", "raw/secret.png": "x"}.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    return VaultIndex.build(tmp_path, LLM_WIKI.default_rules()).snapshot()


HIDING_FORMS = [
    "[details](../raw/quokka-salary.md)",
    "[a [b] c](../raw/quokka-salary.md)",
    "[the\nplan](../raw/quokka-salary.md)",
    "[a \\] b](../raw/quokka-salary.md)",
    "[p](\n../raw/quokka-salary.md)",
    "[![alt](img/ok.png)](../raw/quokka-salary.md)",
    "[details](../raw/quokka-salary.md (the title))",
    "> [r]: ../raw/quokka-salary.md",
    "- item\n\n    [r]: ../raw/quokka-salary.md",
    "[r]:\n../raw/quokka-salary.md",
    "[r\nx]: ../raw/quokka-salary.md",
    "[x][r]\n\n[r]: ../raw/quokka-salary.md \"quokka-salary\"",
    "[[raw/quokka-salary|numbers]]",
    "[[Zebra Merger Plan|the plan]]",
    "![[raw/quokka-salary|numbers]]",
    "[a very long link text " + "x" * 400 + "](../raw/quokka-salary.md)",
]


@pytest.mark.parametrize("body", HIDING_FORMS)
def test_public_search_cannot_find_or_quote_what_a_page_renders_away(tmp_path, body):
    snap = _wiki(tmp_path, f"# Page\nintro words\n\n{body}\n")
    for needle in ("quokka", "salary", "raw/", "zebra", "merger"):
        assert snap.search(needle, public_only=True) == [], (needle, body)
    snippets = " ".join(hit["snippet"] for hit in snap.search("intro", public_only=True))
    assert "quokka" not in snippets and "../raw" not in snippets
    owner = {h["path"] for h in snap.search("quokka", public_only=False)}
    assert "raw/quokka-salary.md" in owner, "the owner (MCP) sees the whole vault"
    if "[[" not in body:
        assert "wiki/page.md" in owner, "and finds the page that links there by the destination text"


def test_public_search_does_find_the_visible_text_of_links_aliases_footnotes_code_and_tables(tmp_path):
    body = (
        "# Page\n[linktext](../raw/quokka-salary.md) [[Zebra Merger Plan|visiblealias]]\n\n"
        "Footnote ref[^1] and inline^[inlinefootnoteword].\n\n[^1]: footnotevisibleword here\n\n"
        "```\ncodevisibleword\n```\n\n| a | b |\n|---|---|\n| tablevisibleword | c |\n\n$mathvisibleword$\n"
    )
    snap = _wiki(tmp_path, body)
    for word in ("linktext", "visiblealias", "footnotevisibleword", "inlinefootnoteword", "codevisibleword", "tablevisibleword", "mathvisibleword"):
        assert [h["path"] for h in snap.search(word, public_only=True)] == ["wiki/page.md"], word


def test_a_note_too_large_to_read_with_the_parser_is_searchable_by_title_only_in_public(tmp_path):
    from obsidian_share.vault.parser import MAX_TOKEN_PARSE_CHARS

    snap = _wiki(tmp_path, "# Huge title\n" + "bodyword " * (MAX_TOKEN_PARSE_CHARS // 9 + 10) + "\n[x](../raw/quokka-salary.md)\n")
    assert snap.search("bodyword", public_only=True) == [], "fails closed: the page text is not read, so not searchable"
    assert [h["path"] for h in snap.search("huge", public_only=True)] == ["wiki/page.md"]
    assert [h["path"] for h in snap.search("bodyword", public_only=False)] == ["wiki/page.md"], "the owner still sees everything"


def test_an_extractor_follows_the_renderer_around_wikilinks(tmp_path):
    from obsidian_share.vault.parser import parse_note

    for body in ("[[Note]](x.md)", "[[[a]]](x.md)", "[see [[W]] here](x.md)", "![[a]](../secret/plan.png)"):
        assert [l.target for l in parse_note(body).links if l.relative] == [], body
    assert [l.target for l in parse_note("[[r]]\n\n[r]: x.md").links if l.relative] == []
    assert [l.target for l in parse_note("[x](x.md) and [[Note]]").links if l.relative] == ["x.md"]


def test_a_link_inside_an_inline_footnote_does_not_leak_its_destination_into_the_page(tmp_path):
    snap = _wiki(tmp_path, "# Page\ntext^[see [details](../raw/quokka-salary.md) ![scan](../raw/secret.png)] more\n")
    html = render_markdown("text^[see [details](../raw/quokka-salary.md) ![scan](../raw/secret.png)] more", context_for(snap, public_only=True), current_path="wiki/page.md").html
    assert "quokka" not in html and "secret.png" not in html and "<img" not in html and "href=" not in html.replace('href="#', "")
