"""The note parser runs under the index write lock: no single note may make it slow (review finding)."""

import time

import pytest

from obsidian_share.vault.parser import MAX_TAG_DEPTH, MAX_TAG_LENGTH, heading_title, parse_note

CASES = {
    "heading with a 200k space run": "# a" + " " * 200_000 + "x\nbody\n",
    "heading with closing-hash soup": "# a" + " #" * 100_000 + "x\n",
    "one 2MB heading": "# " + "w " * 1_000_000,
    "nested tag of 1M characters": "#" + "a/" * 500_000,
    "many nested tags": " ".join("#" + "a/" * 50 for _ in range(5_000)),
    "unclosed wikilinks": "[[a" * 300_000,
    "wikilink hash run": "[[" + "a#" * 300_000,
    "fence storm": "```\n" * 200_000,
    "url run": "a://" * 300_000,
}


@pytest.mark.parametrize("name", CASES)
def test_adversarial_notes_parse_quickly(name):
    started = time.perf_counter()
    parse_note(CASES[name]).title("fallback")
    assert time.perf_counter() - started < 2.5, name


def test_titles_still_come_from_the_first_h1_and_trim_closing_hashes():
    assert parse_note("intro\n# Hello world ##\nx\n").title("f") == "Hello world"
    assert parse_note("# C#\nx\n").title("f") == "C#"
    assert parse_note("## not h1\n").title("f") == "f"
    assert parse_note("#\n# \n").title("f") == "f"
    assert heading_title("Plan ##  ") == "Plan"


def test_overlong_or_too_deep_tags_are_ignored_but_normal_nested_tags_expand():
    assert parse_note("#project/alpha/beta").tags == {"project", "project/alpha", "project/alpha/beta"}
    assert parse_note("#" + "a" * (MAX_TAG_LENGTH + 1)).tags == frozenset()
    assert parse_note("#" + "/".join("a" * 3 for _ in range(MAX_TAG_DEPTH + 1))).tags == frozenset()
    assert parse_note("---\ntags: [" + "x" * 500 + ", ok]\n---\n").tags == {"ok"}
