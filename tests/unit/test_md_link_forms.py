"""The index reads links the way the renderer does, and move_note keeps them working (review findings)."""

import pytest

from obsidian_share.mcp.notes import rewrite_markdown_links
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
    assert time.perf_counter() - started < 5.0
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


# --- code the renderer shows as code is never edited ----------------------------------------------------------------------------
@pytest.mark.parametrize(
    "text",
    [
        "para\n\n    [x](../t/target.md)\n",                                  # indented code block
        "para\n\n\t[x](../t/target.md)\n",
        "> ~~~\n> [x](../t/target.md)\n> ~~~\n",                              # fence inside a blockquote
        "- item\n\n    ```\n    [x](../t/target.md)\n\n    ```\n",         # fence inside a list item, blank line inside
        "```\n``` not a closer\n[x](../t/target.md)\n```\n",                  # a closer has nothing after the fence
        "[^1]: [x](../t/target.md) the footnote text mentions target.md\n",    # an UNREFERENCED footnote is never rendered: not a link
    ],
)
def test_more_code_shapes_are_left_alone(text):
    assert rewrite(text) == text, text


def test_a_referenced_footnote_holds_real_links_but_a_footnote_is_not_a_reference_definition():
    text = "see[^1]\n\n[^1]: [x](../t/target.md) and ../t/target.md was renamed\n"
    assert rewrite(text) == text.replace("(../t/target.md)", "(../moved/target2.md)")
    assert rewrite("see[^1]\n\n[^1]: ../t/target.md was renamed\n") == "see[^1]\n\n[^1]: ../t/target.md was renamed\n"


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
        "[see [[W]] here](../t/target.md)\n",                              # a wikilink inside the label: not a link for the renderer
        "# H\n\n[unused]: ../t/target.md\n",                                 # a definition nothing refers to is never shown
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
        ("# H\n\n[l]: ../t/target.md\n\nsee [l]\n", "# H\n\n[l]: ../moved/target2.md\n\nsee [l]\n"),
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


# --- the third review's shapes: edits are PROVEN with the renderer's parser ------------------------------------------------------
REAL = "real [t](src.md)\n\n"


def moved_to_arch(text: str, *, at: str = "notes/n.md") -> str:
    return rewrite_markdown_links(
        text, old_path=at, new_path=at, moved={"notes/src.md": "arch/dst.md"},
        exists=lambda p: p if p in {"notes/src.md", "notes/other.md"} else None,
    )


SHAPES_THAT_ARE_NOT_LINKS = [
    " \tcp [e](src.md)",                    # space + tab: indented code
    ">\n    [e](src.md)",                    # code after an empty quote line
    "![[other]]\n    [e](src.md)",           # ... after a block embed
    "[k]: http://x\n    [e](src.md)",        # ... after a reference definition
    "*\t\t[e](src.md)",                      # inside a list item, tab after the marker
    "1.\n       [e](src.md)",                # ... after an empty list item
    "* * *\n    [e](src.md)",                # ... after a rule written with spaces
    "\t```\n```\n[e](src.md)",               # an indented ``` is not a fence: the next one is, unclosed
    "> ```\n```\n[e](src.md)",               # a quoted fence ends with the quote
    "`a\n    - [e](src.md)`",                # a code span across a lazy line
    "$a [e](src.md) $",                      # math: a space before the closing $ is allowed
    "$[e](src.md)$2",                        # ... and a digit after it
    "$a\n[e](src.md)$",                      # ... and a line break
    "$[e](src.md)$$",
    "<!-- c -->\n    [e](src.md)",           # the comment is removed first: indented code
    "[a\\](src.md)",                         # an escaped bracket
    "[[[w]]](src.md)",
    "^[note](src.md)",                       # not an inline footnote that holds a link: the destination is part of the footnote text
    "# [\n](src.md)",
    "=\n[0]:src.md",
    "[1]:[](src.md)",
    "%% [e](src.md) %%",                     # a comment
    "```\n[e](src.md)\n```",
    "~~~\n[e](src.md)\n~~~",
]


@pytest.mark.parametrize("shape", SHAPES_THAT_ARE_NOT_LINKS)
def test_only_the_real_link_is_edited_whatever_code_like_text_follows(shape):
    text = REAL + shape + "\n"
    assert moved_to_arch(text) == text.replace("[t](src.md)", "[t](../arch/dst.md)", 1), repr(shape)


def test_front_matter_text_that_looks_like_a_link_is_not_edited():
    text = "---\nsee: \"[t](src.md)\"\n---\nreal [t](src.md)\n"
    assert moved_to_arch(text) == text.replace("real [t](src.md)", "real [t](../arch/dst.md)")


@pytest.mark.parametrize(
    "text",
    [
        "1. step one\n\n    see [the spec](doc.pdf)\n",                      # a list continuation, not code
        "- a\n\n    - b [the spec](doc.pdf)\n",
        "> - a\n>\n>     [the spec](doc.pdf)\n",
    ],
)
def test_links_inside_loose_list_items_are_followed_not_mistaken_for_code(text):
    out = rewrite_markdown_links(text, old_path="notes/n.md", new_path="arch/n.md", moved={}, exists=lambda p: p if p == "notes/doc.pdf" else None)
    assert out == text.replace("](doc.pdf)", "](../notes/doc.pdf)")
    linked = "- a\n\n    - b [t](src.md)\n"
    assert moved_to_arch(linked) == linked.replace("(src.md)", "(../arch/dst.md)")


def test_a_note_too_big_for_the_parser_is_left_alone_not_guessed_at():
    text = "real [t](src.md)\n" + "[" * 20_100 + "\n"
    assert moved_to_arch(text) == text


def test_crlf_notes_are_rewritten_like_lf_notes():
    for text in ("---\r\n[r]: src.md\r\n\r\nsee [x][r]\r\n", "tick ` here\r\n\r\n[t](src.md)\r\n\r\nand ` there\r\n"):
        assert moved_to_arch(text) == text.replace("src.md", "../arch/dst.md"), repr(text)


def test_an_edit_that_would_change_a_second_link_or_lose_one_is_never_applied():
    """Two links to the moved note: each is edited once; the verification sees both changes and keeps both."""
    text = "[a](src.md) and [b](src.md) and [c][r]\n\n[r]: src.md\n"
    assert moved_to_arch(text) == text.replace("src.md", "../arch/dst.md")


def test_a_definition_that_changes_two_links_does_not_vouch_for_an_edit_inside_code():
    """The all-at-once check counts changed links: a reference definition used twice must not hide that a
    second edit, inside a code block, changed nothing."""
    text = "[a][r] and [b][r]\n\n[r]: src.md\n\n```\n[x](src.md)\n```\n"
    assert moved_to_arch(text) == text.replace("[r]: src.md", "[r]: ../arch/dst.md")


def test_an_edit_whose_result_would_mean_another_file_is_dropped(monkeypatch):
    from obsidian_share.mcp import notes

    monkeypatch.setattr(notes, "relative_href", lambda source, dest: "../notes/other.md")  # resolves, but to the WRONG file
    text = "real [t](src.md)\n"
    assert moved_to_arch(text) == text, "the proof compares what each changed link meant before and after"


def test_an_edit_that_would_add_or_remove_a_link_is_dropped(monkeypatch):
    from obsidian_share.mcp import notes

    monkeypatch.setattr(notes, "_written_destination", lambda href, raw: "x) and [b](y")  # breaks the link syntax
    text = "real [t](src.md)\n"
    assert moved_to_arch(text) == text


def test_many_links_and_one_reference_definition_cost_a_few_parses_not_one_per_link(monkeypatch):
    from obsidian_share.mcp import notes

    calls = {"n": 0}
    real = notes.markdown_hrefs

    def counting(text):
        calls["n"] += 1
        return real(text)

    monkeypatch.setattr(notes, "markdown_hrefs", counting)
    text = "".join(f"[l{i}](src.md) " for i in range(400)) + "\n\n[r]: src.md\n\nsee [r]\n"
    out = moved_to_arch(text)
    assert out == text.replace("src.md", "../arch/dst.md")
    assert calls["n"] < 40, f"{calls['n']} full parses for 401 edits: bisection, not one per edit"


def test_when_the_verification_budget_runs_out_nothing_is_edited_wrongly(monkeypatch):
    from obsidian_share.mcp import notes

    monkeypatch.setattr(notes, "MAX_VERIFICATION_PARSES", 4)
    text = "".join(f"[l{i}](src.md)\n\n```\n[c{i}](src.md)\n```\n\n" for i in range(30))
    out = moved_to_arch(text)
    for i in range(30):  # every real link is either rewritten or left exactly as it was: never mangled
        assert f"[l{i}](src.md)" in out or f"[l{i}](../arch/dst.md)" in out, i
    assert any(f"[l{i}](src.md)" in out for i in range(30)), "an exhausted budget leaves links unedited (move_note then reports them)"
    monkeypatch.undo()
    full = moved_to_arch(text)
    assert all(f"[l{i}](../arch/dst.md)" in full for i in range(30)), "with the normal budget they are all rewritten"
    assert all(f"[c{i}](src.md)" in out for i in range(30)), "code is never edited, whatever the budget"


# --- wikilink rewriting is proven with the renderer's reading too (0.1.0 review) --------------------------------------------------------
def rename_old_to_new(text: str) -> str:
    from obsidian_share.mcp.notes import rewrite_wikilinks

    return rewrite_wikilinks(text, source="Old.md", resolves=lambda raw: "Old.md" if raw.strip() == "Old" else None, new_target=lambda raw: "New")


def test_only_wikilinks_the_page_shows_are_rewritten_and_everything_else_stays_byte_for_byte():
    literal = "---\ntitle: about [[Old]]\n---\n"
    untouched = [
        literal + "body\n",
        "    [[Old]] in an indented code sample\n",
        "```\n[[Old]]\n```\n",
        "`[[Old]]` in a span\n",
        "%% [[Old]] in a comment %%\n",
        "<!-- [[Old]] in an html comment -->\n",
        "\\[[Old]] escaped\n",
    ]
    for text in untouched:
        assert rename_old_to_new(text) == text, repr(text)
    real = "see [[Old]] and ![[Old]] and [[Old#Head|label]]\n"
    assert rename_old_to_new(literal + real) == literal + "see [[New]] and ![[New]] and [[New#Head|label]]\n"


def test_wikilinks_of_a_note_too_big_for_the_parser_are_left_alone():
    from obsidian_share.vault.parser import MAX_TOKEN_PARSE_CHARS

    text = "see [[Old]]\n" + "x " * (MAX_TOKEN_PARSE_CHARS // 2 + 5)
    assert rename_old_to_new(text) == text
