"""An LLM wiki publishes ONLY its folder: not through frontmatter, not through images, not through search."""

import re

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
    hits = snap.search("intro", public_only=True)
    assert [h["path"] for h in hits] == ["wiki/page.md"], "the visible text is still searchable (an empty public_text would pass the checks below)"
    snippets = " ".join(hit["snippet"] for hit in hits)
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


def test_a_note_too_large_for_the_parser_is_searchable_by_path_only_in_public(tmp_path):
    from obsidian_share.vault.parser import MAX_TOKEN_PARSE_CHARS

    snap = _wiki(tmp_path, "# Huge title\n" + "bodyword " * (MAX_TOKEN_PARSE_CHARS // 9 + 10) + "\n[x](../raw/quokka-salary.md)\n")
    assert snap.search("bodyword", public_only=True) == [], "fails closed: the page text is not read, so not searchable"
    assert snap.search("huge", public_only=True) == [], "and its heading is not trusted as a title either"
    assert [h["path"] for h in snap.search("page", public_only=True)] == ["wiki/page.md"], "the path still finds it"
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


# --- what the page shows, in every place it is shown (final review) ------------------------------------------------------------------
def _toc(snap, body: str):
    ctx = context_for(snap, public_only=True)
    return render_markdown(body, ctx, current_path="wiki/page.md")


def test_a_block_embed_ends_the_paragraph_so_the_definition_after_it_is_hidden_and_the_link_is_indexed(tmp_path):
    snap = _wiki(tmp_path, "# Page\nSee [the memo][r].\n\n![[other]]\n[r]: ../raw/quokka-salary.md\n")
    assert snap.search("quokka", public_only=True) == [], "the page does not show the destination, so neither does its search text"
    assert snap.backlinks("raw/quokka-salary.md") == ["wiki/page.md"], "the link behind the definition is indexed"


def test_the_extractor_and_the_renderer_agree_on_the_block_embed_grammar():
    from obsidian_share.render import markdown as renderer
    from obsidian_share.vault import mdextract

    assert mdextract._BLOCK_EMBED.pattern == renderer._BLOCK_EMBED.pattern
    assert mdextract.IMAGE_EXTENSIONS == renderer.IMAGE_EXTENSIONS
    assert mdextract._WIKILINK.pattern == renderer._INLINE_LINK.pattern


@pytest.mark.parametrize(
    "alt_source",
    [
        "see [the memo](../raw/quokka-salary.md)",
        "see [[quokka-salary|the plan]]",
        "see [x][r] and *emph* and `code`\n\n[r]: ../raw/quokka-salary.md",
    ],
)
@pytest.mark.parametrize("image", ["../raw/secret.png", "../raw/nothing.png"])
def test_image_alt_text_shows_only_its_visible_words_everywhere(tmp_path, alt_source, image):
    body = f"# Page\n![{alt_source.splitlines()[0]}]({image})\n" + ("\n" + alt_source.split("\n\n", 1)[1] if "\n\n" in alt_source else "")
    snap = _wiki(tmp_path, body)
    html = _toc(snap, body).html
    assert "quokka" not in html and "../raw" not in html, html
    assert snap.search("quokka", public_only=True) == []
    assert snap.search("see", public_only=True), "the visible alt words are searchable"


def test_headings_that_are_only_links_never_expose_their_source_in_the_toc_or_ids(tmp_path):
    snap = _wiki(tmp_path, "# Page\n")
    result = _toc(snap, "## [[quokka-salary|Next steps]]\n\n## [](../raw/quokka-salary.md)\n\n## [shown](../raw/quokka-salary.md) and more\n")
    texts = [item.text for item in result.toc]
    assert texts == ["Next steps", "", "shown and more"], texts
    assert all("quokka" not in item.id and "raw" not in item.id for item in result.toc) and "quokka" not in result.html


def test_a_title_that_is_a_link_is_its_visible_text_everywhere_a_title_is_shown(tmp_path):
    snap = _wiki(tmp_path, "# [Overview](../raw/quokka-salary.md) and [[zebra|more]]\ntext\n")
    record = snap.get("wiki/page.md")
    assert record is not None and record.title == "Overview and more"
    assert snap.search("quokka", public_only=True) == [] and snap.search("raw/", public_only=True) == []
    assert all("quokka" not in str(node) for node in snap.graph(public_only=True)["nodes"])


def test_a_note_too_big_for_the_parser_is_titled_by_its_file_name_never_by_raw_markdown():
    from obsidian_share.vault.parser import MAX_TOKEN_PARSE_CHARS, parse_note

    filler = "word " * (MAX_TOKEN_PARSE_CHARS // 5 + 10)
    for heading in (
        "[a [b] c](../raw/secret-plan.md)", "[x\\]y](../raw/secret-plan.md)", "[[secret-plan|the plan]] and [m](../raw/z.md)",
        "[see](raw/Plans_(2027)_secret.md)",
    ):
        note = parse_note(f"# {heading}\n{filler}")
        assert note.h1_text is None and note.title("page") == "page", heading


@pytest.mark.parametrize(
    "text",
    [
        "# P\n## notes #private\n",
        "---\nTags: [private]\n---\n# P\n",
        "---\nTAGS: private\n---\n# P\n",
        "---\ntags: private internal\n---\n# P\n",
        "---\ntags: '#private #x'\n---\n# P\n",
        "---\ntags: [[private]]\n---\n# P\n",
        "---\ntags: ['a, private']\n---\n# P\n",
        "---\nTag: private\n---\n# P\n",
        "# P\nsee [x](p.md \"#private\") here\n",
        "# P\nsee [[Other #private|x]] here\n",
    ],
)
def test_every_shape_a_private_tag_can_take_hides_the_page(text):
    from obsidian_share.vault.parser import parse_note
    from obsidian_share.vault.visibility import evaluate

    rules = LLM_WIKI.default_rules()
    assert not evaluate("wiki/p.md", parse_note(text), rules).public, text
    assert evaluate("wiki/p.md", parse_note("# P\nplain\n"), rules).public


def test_nfd_and_nfc_spellings_of_a_tag_are_the_same_tag():
    import unicodedata

    from obsidian_share.vault.parser import parse_note
    from obsidian_share.vault.visibility import evaluate

    nfc, nfd = "비공개", unicodedata.normalize("NFD", "비공개")
    assert nfc != nfd
    for configured, written in ((nfc, nfd), (nfd, nfc)):
        rules = LLM_WIKI.default_rules(private_tags=(configured,))
        for text in (f"# P\n#{written}\n", f"---\ntags: [{written}]\n---\n# P\n"):
            assert not evaluate("wiki/p.md", parse_note(text), rules).public, (configured, text)


def test_a_hashtag_inside_a_link_title_or_wikilink_target_is_not_shown_as_a_tag_of_the_page():
    from obsidian_share.vault.parser import parse_note

    note = parse_note("# P\n[x](p.md \"#Layoffs\") and [[Other #Ocelot|y]] and #real\n")
    assert note.tags == frozenset({"real"}), "the page shows neither; only #real is a tag"
    assert {"Layoffs", "Ocelot"} <= note.comment_tags, "but they still count as private signals"


def test_a_public_tag_written_in_a_loose_shape_never_publishes():
    from obsidian_share.vault.parser import parse_note
    from obsidian_share.vault.visibility import PublishRules, evaluate

    rules = PublishRules(default_policy="opt_in", public_tags=("public",), private_tags=("private",))
    for text in ("---\ntags: my public notes\n---\n# P\n", "---\ntags: ['a, public']\n---\n# P\n", "# P\n[x](p.md \"#public\")\n"):
        assert not evaluate("a.md", parse_note(text), rules).public, text
    assert evaluate("a.md", parse_note("---\ntags: [public]\n---\n# P\n"), rules).public


def test_a_wikilink_in_a_table_cell_with_an_escaped_pipe_points_at_its_target():
    from obsidian_share.mcp.notes import rewrite_wikilinks
    from obsidian_share.vault.parser import parse_note

    (link,) = parse_note("| a |\n|---|\n| [[t\\|alias]] |\n").links
    assert (link.target, link.alias) == ("t", "alias")
    out = rewrite_wikilinks("| [[t\\|alias]] |", source="t.md", resolves=lambda raw: "t.md" if raw == "t" else None, new_target=lambda raw: "new")
    assert out == "| [[new\\|alias]] |"


def test_a_bare_embed_that_matches_nothing_does_not_scan_every_attachment(tmp_path, monkeypatch):
    from obsidian_share.vault.index import IndexSnapshot

    files = {f"wiki/n{i}.md": "# N\n![[Some Note]] ![[missing.png]]\n" for i in range(300)}
    files.update({f"wiki/img/p{i}.png": "x" for i in range(100)})
    for rel, text in {"wiki/index.md": "# I\n", **files}.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    snap = VaultIndex.build(tmp_path, LLM_WIKI.default_rules()).snapshot()
    calls = 0
    real = IndexSnapshot._servable

    def counting(self, asset):
        nonlocal calls
        calls += 1
        return real(self, asset)

    monkeypatch.setattr(IndexSnapshot, "_servable", counting)
    snap.public_assets()
    assert calls < 2000, f"{calls} checks: the table of servable names is built once per snapshot"


def test_with_two_servable_copies_the_shallowest_wins_and_visible_words_in_code_are_searchable(tmp_path):
    for rel, text in {
        "wiki/page.md": "# P\n![[pic.png]]\n\n    indentedcodeword\n\ntext `inlinecodeword` end\n",
        "wiki/pic.png": "x", "wiki/a/b/pic.png": "y", "raw/pic.png": "z",
    }.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    snap = VaultIndex.build(tmp_path, LLM_WIKI.default_rules()).snapshot()
    assert snap.public_assets() == frozenset({"wiki/pic.png"})
    for word in ("indentedcodeword", "inlinecodeword"):
        assert [h["path"] for h in snap.search(word, public_only=True)] == ["wiki/page.md"], word


def test_the_title_is_read_from_the_rendered_heading_not_from_its_source_line():
    from obsidian_share.vault.parser import parse_note

    assert parse_note("# *Emphasised* `code` title\n").title("x") == "Emphasised code title"
    assert parse_note("Setext title\n============\n").title("x") == "Setext title", "a setext heading is a level-1 heading too"
    assert parse_note("```\n# not a heading\n```\n").title("fallback") == "fallback"


def test_tags_are_stored_in_one_unicode_form():
    import unicodedata

    from obsidian_share.vault.parser import parse_note

    nfd = unicodedata.normalize("NFD", "비공개")
    assert parse_note(f"# P\n#{nfd}\n").tags == frozenset({"비공개"})
    assert parse_note(f"---\ntags: [{nfd}]\n---\n# P\n").tags == frozenset({"비공개"})


# --- tags are what the page SHOWS outside code (third round) ------------------------------------------------------------------------
SHAPES_THAT_CONFUSE_A_REGEX_ABOUT_CODE = [
    "```pip install x``` installs it.\n",                       # a line starting with ``` that is an inline span
    "Some text\n    ```\n",                                       # an indented ``` line
    "- step\n  ```\n  code\n- next\n",                            # a fence the list item ends
    "\\`#private\\` and more\n",                                  # escaped backticks
    "it's 5` wide\n`#private` here\n",                           # backtick parity across lines
    "`` ` `` and ```not a fence``` end\n",
]


def _shown_as_paragraph_text(body: str, snap_dir) -> bool:
    rules = LLM_WIKI.default_rules()
    (snap_dir / "wiki").mkdir(exist_ok=True)
    (snap_dir / "wiki" / "probe.md").write_text(body, encoding="utf-8")
    snap = VaultIndex.build(snap_dir, rules).snapshot()
    html = render_markdown(snap.get("wiki/probe.md").parsed.body, context_for(snap, public_only=True), current_path="wiki/probe.md").html
    return "SECRETBODY #private" in re.sub(r"<(?!/?p>)[^>]*>", "", "".join(re.findall(r"<p>.*?</p>", html, re.DOTALL))), snap.get("wiki/probe.md").visibility.public


@pytest.mark.parametrize("shape", SHAPES_THAT_CONFUSE_A_REGEX_ABOUT_CODE)
def test_a_private_tag_the_page_prints_as_text_hides_the_page_whatever_precedes_it(tmp_path, shape):
    shown, public = _shown_as_paragraph_text(f"# T\n{shape}\nSECRETBODY #private\n", tmp_path)
    assert shown, "premise: the renderer prints the tag as ordinary text"
    assert not public, shape


def test_a_fuzzed_tag_after_code_like_fragments_is_never_published_when_the_page_shows_it(tmp_path):
    import random

    rng = random.Random(1202)
    pieces = [*SHAPES_THAT_CONFUSE_A_REGEX_ABOUT_CODE, "\n", "    indented\n", "> quote\n", "- item\n", "1. one\n", "~~~\ncode\n~~~\n", "`a`\n", "text\n", "$x$\n", "$$\n#private\n$$\n"]
    checked = 0
    for case in range(250):
        body = "# T\n" + "".join(rng.choice(pieces) for _ in range(rng.randint(0, 4))) + "\n\nSECRETBODY #private\n"
        shown, public = _shown_as_paragraph_text(body, tmp_path)
        if shown:
            checked += 1
            assert not public, (case, body)
    assert checked > 50, "the generator must actually produce cases where the page shows the tag"


@pytest.mark.parametrize(
    "body",
    [
        "# Diary\nPRIVATEDIARY\n\nHow to publish a note:\n\n    add #public to it\n",
        "# D\n- ```#public\n  x\n  ```\n",
        "# D\n$$\n(#public)\n$$\n",
        "# D\nuse `a\n#public` to publish\n",
        "# D\n```\nuse #public\n```\n",
    ],
)
def test_a_public_tag_inside_code_or_math_never_publishes_a_note(body):
    from obsidian_share.vault.parser import parse_note
    from obsidian_share.vault.visibility import PublishRules, evaluate

    rules = PublishRules(default_policy="opt_in", public_tags=("public",), private_tags=("private",))
    assert not evaluate("diary.md", parse_note(body), rules).public, body


@pytest.mark.parametrize(
    "front",
    ["tags: {private: true}", "tags:\n  - name: private", "tags: private; x", "tags: private;x", "tags: x;private", "tags: private.", "tags: [ {a: private} ]"],
)
def test_more_frontmatter_shapes_of_a_private_tag(front):
    from obsidian_share.vault.parser import parse_note
    from obsidian_share.vault.visibility import evaluate

    assert not evaluate("wiki/p.md", parse_note(f"---\n{front}\n---\n# P\n"), LLM_WIKI.default_rules()).public, front


def test_decomposed_hashtags_are_the_same_tags_in_the_body():
    import unicodedata

    from obsidian_share.vault.parser import parse_note
    from obsidian_share.vault.visibility import evaluate

    for word in ("café", "プライベート", "비공개"):
        nfd = unicodedata.normalize("NFD", word)
        rules = LLM_WIKI.default_rules(private_tags=(word,))
        assert not evaluate("wiki/p.md", parse_note(f"# P\nSECRET #{nfd}\n"), rules).public, word


def test_a_comment_after_something_that_looks_like_a_fence_is_still_stripped_from_the_page_and_its_search_text():
    from obsidian_share.vault.parser import parse_note

    for body in (
        "# C1\nType ``` ``` ``` to open a fence.\n\n%% MARGINSECRET do not publish %%\n\n```py\nprint(1)\n```\n",
        "# C2\n- item\n  ```\n  x\n- next\n\n<!-- MARGINSECRET -->\n\n```py\ny\n```\n",
        "# C3\nsome `inline %% not a comment %%` code and %% MARGINSECRET %% and more\n",
    ):
        note = parse_note(body)
        assert "MARGINSECRET" not in note.body and "MARGINSECRET" not in note.public_text, body
    kept = parse_note("# C\n```\n%% a comment-looking line in a code block %%\n```\n")
    assert "comment-looking" in kept.body and "comment-looking" in kept.public_text, "inside a real code block it is just text"


@pytest.mark.parametrize(
    "text",
    [
        "# P\n[m]: ../raw/a.md \"#acquisition notes\"\n\n[m]\n",
        "# P\n[memo](../raw/a.md\n\"#merger\")\n",
        "# P\n[x](../raw/a(1).md \"#t\")\n",
        "# P\n[[secret-plan\n#layoffs|the memo]]\n",
        "# P\ntext[^n]\n\n[^n]: referenced #shown\n\n[^unused]: never referenced #ghosttag\n",
    ],
)
def test_a_hashtag_the_page_never_shows_is_not_a_tag_of_the_page(text):
    from obsidian_share.vault.parser import parse_note

    shown = parse_note(text).tags
    assert not ({"acquisition", "merger", "t", "layoffs", "ghosttag"} & shown), (text, shown)
    assert "shown" in parse_note(text).tags or "shown" not in text


def test_a_block_embed_of_a_private_note_shows_only_what_the_author_wrote_for_it(tmp_path):
    snap = _wiki(tmp_path, "# Page\n")
    ctx = context_for(snap, public_only=True)
    aliased = render_markdown("![[secret-plan|see this]]", ctx, current_path="wiki/page.md").html
    assert "see this" in aliased and "secret-plan" not in aliased
    assert "plain-name" in render_markdown("![[plain-name]]", ctx, current_path="wiki/page.md").html


def test_the_alt_of_an_unserved_image_keeps_its_escaped_characters_and_matches_the_search_text(tmp_path):
    body = "# Page\n![snake\\_case \\*star\\* &amp; more](missing.png)\n\n## ![a\\*b &amp; c](missing.png)\n"
    snap = _wiki(tmp_path, body)
    result = _toc(snap, body)
    assert "snake_case *star* &amp; more" in result.html or "snake_case *star* & more" in result.html
    assert [item.text for item in result.toc] == ["Page", "a*b & c"]
    assert [h["path"] for h in snap.search("snake_case", public_only=True)] == ["wiki/page.md"]


def test_a_labelled_display_math_block_is_searchable_text(tmp_path):
    snap = _wiki(tmp_path, "# Page\n$$\nlabelledmathword\n$$ (eq1)\n")
    assert [h["path"] for h in snap.search("labelledmathword", public_only=True)] == ["wiki/page.md"]


def test_a_trailing_backslash_in_a_wikilink_is_only_an_escaped_pipe_when_there_is_an_alias():
    from obsidian_share.vault.parser import parse_note

    (plain,) = parse_note("[[a\\]]").links
    assert plain.target == "a\\", "no alias: the backslash belongs to the name"
    (aliased,) = parse_note("[[a\\|b]]").links
    assert (aliased.target, aliased.alias) == ("a", "b")


# --- found by the Codex review ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "body,secret",
    [
        ("# T\n%%\n\n    SECRET1\n\n%%\nafter\n", "SECRET1"),                    # an indented block INSIDE a comment
        ("# T\n<!--\n\n    SECRET2\n\n-->\nafter\n", "SECRET2"),
        ("# T\n%%\n```\nSECRET3\n```\n%%\nafter\n", "SECRET3"),                # a fenced block inside a comment
        ("# T\n%% one\n\n    code\n\nSECRET4 %%\nafter\n", "SECRET4"),
    ],
)
def test_a_comment_that_runs_through_a_code_block_is_removed_whole(body, secret):
    from obsidian_share.vault.parser import parse_note

    note = parse_note(body)
    assert secret not in note.body and secret not in note.public_text and "after" in note.public_text


def test_a_comment_marker_inside_code_does_not_open_a_comment():
    from obsidian_share.vault.parser import parse_note

    for body in ("# T\n```\n%% not a comment\n```\nstays visible\n%% a real one %%\n", "# T\n`%%` stays visible\n%% a real one %%\n", "# T\n    %% indented code\nstays visible\n\n%% a real one %%\n"):
        note = parse_note(body)
        assert "stays visible" in note.public_text and "a real one" not in note.public_text, body


@pytest.mark.parametrize(
    "text,public_word",
    [
        ("# T\n#pub`x`lic here\n", "public"),         # inline code between the halves
        ("# T\n#pub$x$lic here\n", "public"),         # inline math
        ("# T\n#pub*lic* here\n", "public"),          # emphasis
        ("# T\n#pub[x](a.md)lic here\n", "public"),   # a link
        ("# T\n#pub[[x|lic]] here\n", "public"),      # a wikilink label after the first half
        ("# T\n#pu[[a|bl]]ic here\n", "public"),      # ... in the middle
        ("# T\n[[x|#pub]]lic here\n", "public"),      # ... before the second half
    ],
)
def test_a_tag_is_never_glued_together_across_markup_to_make_a_public_tag(text, public_word):
    from obsidian_share.vault.parser import parse_note
    from obsidian_share.vault.visibility import PublishRules, evaluate

    note = parse_note(text)
    assert public_word not in note.tags
    assert not evaluate("a.md", note, PublishRules(default_policy="opt_in", public_tags=("public",), private_tags=("private",))).public


@pytest.mark.parametrize("text", ["# T\n#priv*ate* here\n", "# T\n#priv`x`ate here\n", "# T\n#private`x`more here\n", "# T\n#priv$x$ate here\n"])
def test_a_private_tag_is_found_whether_or_not_markup_cuts_the_word(text):
    from obsidian_share.vault.parser import parse_note
    from obsidian_share.vault.visibility import PublishRules, evaluate

    rules = PublishRules(default_policy="opt_out", public_tags=(), private_tags=("private",))
    assert not evaluate("a.md", parse_note(text), rules).public, text


def test_a_comment_whose_closing_marker_sits_inside_a_code_block_still_hides_what_it_enclosed():
    from obsidian_share.vault.parser import parse_note

    note = parse_note("# T\n%% hidden SECRET5\n\n```\n%%\n```\nafter\n")
    assert "SECRET5" not in note.body and "SECRET5" not in note.public_text


def test_a_tag_written_in_a_wikilink_label_is_still_a_tag_and_a_private_one_hides_the_page():
    from obsidian_share.vault.parser import parse_note
    from obsidian_share.vault.visibility import PublishRules, evaluate

    assert "real" in parse_note("# T\nsee [[x|#real]] here\n").tags
    rules = PublishRules(default_policy="opt_out", public_tags=(), private_tags=("private",))
    assert not evaluate("a.md", parse_note("# T\n[[x|#private]] and text\n"), rules).public
    assert not evaluate("a.md", parse_note("# T\n#priv[[x|ate]] and text\n"), rules).public, "the joined reading still hides it"


# --- the 0.1.0 release review (Codex) ---------------------------------------------------------------------------------------------------
PUBLIC_BUT_PRIVATE_MARKER_HIDDEN_IN_MARKUP = [
    "#public\n![#private](missing.png)\n",         # the alt of an image
    "#public\n![[Other|#private]]\n",              # the label of a block embed
    "#public\n![x](a.png \"#private\")\n",          # the title of an image
    "#public\n[[Other #private|x]]\n",             # a hidden tag-shaped part of a wikilink target
]


@pytest.mark.parametrize("text", PUBLIC_BUT_PRIVATE_MARKER_HIDDEN_IN_MARKUP)
def test_a_private_marker_hidden_in_markup_still_hides_a_note_that_says_public(text):
    from obsidian_share.vault.parser import parse_note
    from obsidian_share.vault.visibility import PublishRules, evaluate

    rules = PublishRules(default_policy="opt_in", public_tags=("public",), private_tags=("private",))
    assert not evaluate("a.md", parse_note(text), rules).public, text


def test_without_the_parser_nothing_in_the_body_can_publish_a_note_or_an_attachment(tmp_path):
    from obsidian_share.vault.parser import MAX_TOKEN_PARSE_CHARS, parse_note
    from obsidian_share.vault.visibility import PublishRules, evaluate

    filler = "x " * (MAX_TOKEN_PARSE_CHARS // 2 + 5)
    rules = PublishRules(default_policy="opt_in", public_tags=("public",), private_tags=("private",))
    assert not evaluate("a.md", parse_note("# T\n\n    add #public to it\n\n" + filler), rules).public
    assert not evaluate("a.md", parse_note("# T\n#public\n" + filler), rules).public, "even a real body tag cannot publish without the parser"
    assert evaluate("a.md", parse_note("---\ntags: [public]\n---\n# T\n" + filler), rules).public, "front matter still can"
    assert not evaluate("a.md", parse_note("---\ntags: [public]\n---\n# T\n#private\n" + filler), rules).public, "and a private tag still hides"
    (tmp_path / "wiki").mkdir()
    (tmp_path / "wiki" / "p.md").write_text("# P\n\n    ![sample](secret.png)\n\n![[hidden.png]]\n\n" + filler, encoding="utf-8")
    for name in ("secret.png", "hidden.png"):
        (tmp_path / "wiki" / name).write_bytes(b"x")
    snap = VaultIndex.build(tmp_path, LLM_WIKI.default_rules()).snapshot()
    assert snap.public_assets() == frozenset(), "an embed read by regex never publishes a file"


def test_an_embed_inside_a_code_sample_never_publishes_an_attachment_even_in_a_normal_note(tmp_path):
    for rel, text in {
        "wiki/p.md": "# P\n\nHow to embed a picture:\n\n    ![[secret.png]]\n\n- item\n\n  ```\n  ![[hidden.png]]\n  ```\n\n`![[inline.png]]`\n",
        "wiki/secret.png": "x", "wiki/hidden.png": "x", "wiki/inline.png": "x", "wiki/real.png": "x",
        "wiki/q.md": "# Q\n\n![[real.png]]\n",
    }.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    snap = VaultIndex.build(tmp_path, LLM_WIKI.default_rules()).snapshot()
    assert snap.public_assets() == frozenset({"wiki/real.png"})
    assert [(link.target, link.embed) for link in snap.get("wiki/p.md").parsed.links] == []


@pytest.mark.parametrize("tag", ["2026", "a/b/c/d/e/f/g/h/i", "0", "123/456"])
def test_a_configured_tag_the_body_parser_cannot_find_is_refused(tag):
    from obsidian_share.admin.forms import FormError, parse_tags

    with pytest.raises(FormError):
        parse_tags(tag, "비공개 태그")


@pytest.mark.parametrize("tag", ["private", "비공개", "team/internal", "v2026", "a1"])
def test_a_configured_tag_the_body_parser_finds_is_accepted_and_really_hides_a_note(tag):
    from obsidian_share.admin.forms import parse_tags
    from obsidian_share.vault.parser import parse_note
    from obsidian_share.vault.visibility import PublishRules, evaluate

    assert parse_tags(tag, "x") == [tag]
    rules = PublishRules(default_policy="opt_out", private_tags=(tag,))
    assert not evaluate("a.md", parse_note(f"# T\nbody #{tag}\n"), rules).public


def test_every_tag_the_form_accepts_round_trips_through_the_body_parser():
    """The property behind the two tests above, tried on many shapes."""
    from obsidian_share.admin.forms import FormError, parse_tags
    from obsidian_share.vault.parser import parse_note

    samples = ["a", "A1", "1a", "12", "x/y", "x/1", "1/x", "a-b", "a_b", "-a", "a-", "_", "é", "日本語", "a/" * 12 + "z", "z" * 200, "9" * 20 + "a"]
    for tag in samples:
        try:
            accepted = parse_tags(tag, "x")
        except FormError:
            continue
        assert tag in parse_note(f"# T\nbody #{tag}\n").tags or tag in {t for t in parse_note(f"# T\nbody #{tag}\n").tags}, tag
        assert accepted == [tag]


def test_a_private_marker_in_the_label_of_a_link_to_a_url_still_hides_a_note_the_parser_could_not_read():
    """Past the parser's limits a regex reads the body: the URL in `[[https://example.com|#private]]` swallowed the
    label (and its tag) as one 'URL' there, so a note that was private stayed private only while it was small."""
    from obsidian_share.vault.parser import MAX_TOKEN_PARSE_BRACKETS, parse_note
    from obsidian_share.vault.visibility import PublishRules, evaluate

    rules = PublishRules(default_policy="opt_in", private_tags=("private",))
    big = "```\n" + "[" * (MAX_TOKEN_PARSE_BRACKETS + 1) + "\n```\n"
    for body in (f"---\npublish: true\n---\n# T\n[[https://example.com|#private]]\n{big}", "---\npublish: true\n---\n# T\n[[https://example.com|#private]]\n"):
        assert not evaluate("a.md", parse_note(body), rules).public, body[-30:]
    assert evaluate("a.md", parse_note(f"---\npublish: true\n---\n# T\n[[https://example.com|nothing]]\n{big}"), rules).public, "no marker, no veto"
