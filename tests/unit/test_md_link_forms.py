"""The index reads links the way the renderer does, and move_note keeps them working (review findings)."""

import pytest

from obsidian_share.mcp.notes import mask_code, rewrite_markdown_links
from obsidian_share.vault.parser import parse_note


def links(text: str) -> list[tuple[str, bool]]:
    return [(link.target, link.embed) for link in parse_note(text).links if link.relative]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("[the long\ntext](t/target.md)", [("t/target.md", False)]),
        ("[a [b] c](t/target.md)", [("t/target.md", False)]),
        ("[![alt](img/pic2.png)](t/target.md)", [("img/pic2.png", True), ("t/target.md", False)]),
        ("[the target][t]\n\n[t]: t/target.md", [("t/target.md", False)]),
        ("[x](t/target.md (title))", [("t/target.md", False)]),
        ("[t](a(b).md)", [("a(b).md", False)]),
        ("![the long\nalt](img/pic.png)", [("img/pic.png", True)]),
        ("![i][s]\n\n[s]: img/s.png", [("img/s.png", True)]),
        ("[x](<with space.md>)", [("with space.md", False)]),
    ],
)
def test_every_link_form_the_renderer_follows_is_indexed(text, expected):
    assert links(text) == expected


@pytest.mark.parametrize(
    "text",
    ["`[x](t/a.md)`", "```\n[x](t/a.md)\n```", "    [x](t/a.md)", "\\[x](t/a.md)", "~~~\n[x](t/a.md)\n~~~", "[x](https://e.com/a.md)"],
)
def test_links_in_code_escaped_or_external_are_not_vault_links(text):
    assert links(text) == []


def test_a_huge_or_bracket_storm_note_is_still_indexed_quickly_by_the_fallback():
    import time

    started = time.perf_counter()
    note = parse_note("[[[[" * 100_000 + "\n[ok](t/a.md)")
    assert time.perf_counter() - started < 1.5
    assert ("t/a.md", False) in [(l.target, l.embed) for l in note.links if l.relative], "the bounded regex still reads the real link"
    assert note.public_text == "", "past the limit nothing of the page is searchable in public (fails closed)"


def test_soft_breaks_in_link_text_are_a_space_and_other_syntaxes_follow_the_renderer():
    (link,) = [l for l in parse_note("[a\nb](x.md)").links if l.relative]
    assert link.alias == "a b"
    assert links("$[a](x.md)$") == [], "inside dollar math it is math, not a link"
    assert links("| h |\n|---|\n| [x](t/a.md) |") == [("t/a.md", False)], "tables"
    assert links("text[^1]\n\n[^1]: see [x](t/a.md)") == [("t/a.md", False)], "footnote definitions"
    assert links("![i][r]\n\n[r]: img/a.png") == [("img/a.png", True)]


# --- rewriting -----------------------------------------------------------------------------------------------------------
def rewrite(text: str, src="t/target.md", dst="moved/target2.md", at="wiki/l.md") -> str:
    known = {src, "t/other.md", "img/pic.png"}
    return rewrite_markdown_links(text, old_path=at, new_path=at, moved={src: dst}, exists=lambda p: p if p in known else None)


def test_text_containing_a_code_span_is_still_a_link():
    assert rewrite("see [`target()`](../t/target.md) here", at="wiki/l.md") == "see [`target()`](../moved/target2.md) here"


def test_reference_definitions_and_nested_images_are_rewritten():
    assert rewrite("[x][t]\n\n[t]: ../t/target.md \"T\"\n", at="wiki/l.md") == "[x][t]\n\n[t]: ../moved/target2.md \"T\"\n"
    assert rewrite("[![a](../img/pic.png)](../t/target.md)", dst="t/renamed.md") == "[![a](../img/pic.png)](../t/renamed.md)"


def test_wrapped_text_parenthesised_title_and_parentheses_in_the_destination_are_handled():
    assert rewrite("[wrapped\ntext](../t/target.md)") == "[wrapped\ntext](../moved/target2.md)"
    assert rewrite("[x](../t/target.md (title))") == "[x](../moved/target2.md (title))"


def test_code_is_never_edited_even_with_tilde_runs_and_nested_fences():
    for text in ["~~~\n[x](../t/target.md)\n~~~", "````\n```\n[x](../t/target.md)\n```\n````", "`[x](../t/target.md)`", "``a ` b [x](../t/target.md)``"]:
        assert rewrite(text) == text, text
    mixed = "about ~~~ approx [x](../t/target.md) and ~~~ more"
    assert rewrite(mixed) == mixed.replace("../t/target.md", "../moved/target2.md"), "mid-line ~~~ is not a fence"


def test_a_closing_fence_must_be_as_long_as_the_opener_and_an_unclosed_fence_runs_to_the_end():
    text = "````\n```\n[x](../t/target.md)\n````\n[y](../t/target.md)\n"
    assert rewrite(text) == "````\n```\n[x](../t/target.md)\n````\n[y](../moved/target2.md)\n"
    unclosed = "```\n[x](../t/target.md)\n"
    assert rewrite(unclosed) == unclosed


@pytest.mark.parametrize(
    "dst,expected",
    [
        ("b/what?.md", "[x](../b/what%3F.md)"),
        ("c#/t.md", "[x](../c%23/t.md)"),
        ("b/100%41.md", "[x](../b/100%2541.md)"),
        ("b/a>b.md", "[x](../b/a%3Eb.md)"),
        ("b/with space.md", "[x](../b/with%20space.md)"),
        ("b/p(a).md", "[x](../b/p%28a%29.md)"),
    ],
)
def test_destinations_are_escaped_so_the_link_still_means_the_same_file(dst, expected):
    out = rewrite("[x](../t/target.md)", dst=dst)
    assert out == expected


def test_the_written_destination_round_trips_through_the_parser():
    from obsidian_share.vault.links import candidates, parse_target

    for dst in ["b/what?.md", "c#/t.md", "b/100%41.md", "b/a>b.md", "b/with space.md", "b/p(a).md"]:
        out = rewrite("[x](../t/target.md)", dst=dst, at="wiki/l.md")
        assert out.startswith("[x](") and out.endswith(")")
        target = parse_target(out[len("[x](") : -1])  # what a reader of the file would parse out of the text
        assert target is not None and candidates("wiki/l.md", target)[0] == dst, (dst, out)


def test_query_and_fragment_survive_a_rewrite():
    assert rewrite("[q](../t/target.md?x=1#Target)") == "[q](../moved/target2.md?x=1#Target)"


def test_mask_code_keeps_the_length_and_newlines():
    text = "a `b` c\n```\nx\n```\nend"
    masked = mask_code(text)
    assert len(masked) == len(text) and masked.count("\n") == text.count("\n") and "x" not in masked and masked.endswith("end")


# --- code the renderer shows as code is never edited ----------------------------------------------------------------------------
@pytest.mark.parametrize(
    "text",
    [
        "para\n\n    [x](../t/target.md)\n",                                  # indented code block
        "para\n\n\t[x](../t/target.md)\n",
        "> ~~~\n> [x](../t/target.md)\n> ~~~\n",                              # fence inside a blockquote
        "- item\n\n    ```\n    [x](../t/target.md)\n\n    ```\n",         # fence inside a list item, blank line inside
        "```\n``` not a closer\n[x](../t/target.md)\n```\n",                  # a closer has nothing after the fence
        "[^1]: [x](../t/target.md) the footnote text mentions target.md\n",    # not a reference definition... and see below
    ],
)
def test_more_code_shapes_are_left_alone(text):
    out = rewrite(text)
    if text.startswith("[^1]"):
        assert out == text.replace("](../t/target.md)", "](../moved/target2.md)"), "a real link inside a footnote IS rewritten"
        assert rewrite("[^1]: ../t/target.md was renamed\n") == "[^1]: ../t/target.md was renamed\n", "a footnote is not a reference definition"
    else:
        assert out == text, text


def test_a_code_span_cannot_cross_a_paragraph_and_a_fence_opener_cannot_have_a_backtick_in_its_info():
    assert rewrite("`a\n\n[x](../t/target.md)\n\nb`") == "`a\n\n[x](../moved/target2.md)\n\nb`"
    assert rewrite("```a`b\n[x](../t/target.md)\n") == "```a`b\n[x](../moved/target2.md)\n", "not a fence: the link is live"


def test_a_reference_definition_of_an_attachment_follows_the_note_that_holds_it():
    text = "![i][r]\n\n[r]: ../img/pic.png\n"
    out = rewrite_markdown_links(text, old_path="wiki/l.md", new_path="wiki/sub/l.md", moved={}, exists=lambda p: p if p == "img/pic.png" else None)
    assert out == "![i][r]\n\n[r]: ../../img/pic.png\n"


@pytest.mark.parametrize("dst", ["wiki/Meeting: plan.md", "wiki/re:view.md", "a/Q&A.md", "a/Q&amp;A.md", "a/tab\tname.md", "a/ctl\x01.md"])
def test_destinations_that_would_read_as_a_scheme_an_entity_or_control_text_survive_the_real_parser(dst):
    from obsidian_share.vault.links import candidates, parse_target
    from obsidian_share.vault.mdextract import extract_markdown_links

    out = rewrite("[x](../t/target.md)", dst=dst, at="wiki/l.md")
    (raw,) = extract_markdown_links(out)  # the Markdown parser, not a slice of the text
    target = parse_target(raw.href)
    assert target is not None and candidates("wiki/l.md", target)[0] == dst, (dst, out)


# --- code and non-links the renderer shows as such are never edited (final review) -----------------------------------------------
@pytest.mark.parametrize(
    "text",
    [
        "1. ```md\n   [x](../t/target.md)\n   ```\n",                    # fence on a list marker line
        "- ```md\n  [x](../t/target.md)\n  ```\n",
        "> - ```\n>   [x](../t/target.md)\n>   ```\n",
        "# H\n    [x](../t/target.md)\n",                                   # indented code right after a heading
        "```\ncode\n```\n    [x](../t/target.md)\n",                        # ... after a closed fence
        "---\n    [x](../t/target.md)\n",                                   # ... after a rule
        ">     [x](../t/target.md)\n",                                       # indented code inside a blockquote
        "> p\n>\n>     [x](../t/target.md)\n",
        "-     [x](../t/target.md)\n",                                       # ... on a list marker
        "```\n    ```\n[x](../t/target.md)\n```\n",                         # a 4-space-indented line is not a closer
        "- a ` b\n- c ` [x](../t/target.md) ` e\n",                         # code spans do not pair across list items
        "$[x](../t/target.md)$\n",
        "$$\n[x](../t/target.md)\n$$\n",
        "\\[x](../t/target.md)\n",                                           # escaped: text
        "[[w]](../t/target.md)\n",                                          # a wikilink followed by text
        "para\n[l]: ../t/target.md\n",                                      # a definition cannot interrupt a paragraph
    ],
)
def test_nothing_the_renderer_shows_as_code_or_text_is_rewritten(text):
    assert rewrite(text) == text, text


@pytest.mark.parametrize(
    "text,expected",
    [
        ("1. ```sh\n   ls\n   ```\n\nreal [t](../t/target.md)\n", "1. ```sh\n   ls\n   ```\n\nreal [t](../moved/target2.md)\n"),
        ("text\n    [x](../t/target.md)\n", "text\n    [x](../moved/target2.md)\n"),          # a lazy continuation line is not code
        ("- a\n    - [x](../t/target.md)\n", "- a\n    - [x](../moved/target2.md)\n"),        # a nested list item is not code
        ("# H\n\n[l]: ../t/target.md\n", "# H\n\n[l]: ../moved/target2.md\n"),
        ("[see [[W]] here](../t/target.md)\n", "[see [[W]] here](../moved/target2.md)\n"),
        ("$5 and $6 [x](../t/target.md)\n", "$5 and $6 [x](../moved/target2.md)\n"),
    ],
)
def test_real_links_beside_code_like_text_are_still_rewritten(text, expected):
    assert rewrite(text) == expected


def test_a_pdf_the_moved_note_links_to_follows_the_note():
    out = rewrite_markdown_links(
        "[pdf](doc.pdf) and [n](other.md)", old_path="a/s.md", new_path="b/c/s.md", moved={},
        exists=lambda p: p if p in {"a/doc.pdf", "a/other.md"} else None,
    )
    assert out == "[pdf](../../a/doc.pdf) and [n](../../a/other.md)"
    same_place = rewrite_markdown_links("[pdf](doc.pdf)", old_path="a/l.md", new_path="a/l.md", moved={"a/s.md": "a/t.md"}, exists=lambda p: p if p == "a/doc.pdf" else None)
    assert same_place == "[pdf](doc.pdf)", "a linking note that does not move leaves non-note links alone"
