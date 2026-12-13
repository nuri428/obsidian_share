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


def test_a_huge_or_bracket_storm_note_still_indexes_quickly_with_the_fallback():
    import time

    started = time.perf_counter()
    note = parse_note("[[[[" * 100_000 + "\n[ok](t/a.md)")
    assert time.perf_counter() - started < 1.5
    assert ("t/a.md", False) in links("[ok](t/a.md)") and note is not None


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
