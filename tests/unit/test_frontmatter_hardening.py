"""Frontmatter is attacker-controlled (any git collaborator): it must be cheap to parse, and anything we
cannot interpret must fail CLOSED (private), never open. Regression tests for the stage 9 reviews."""

import time

import pytest

from obsidian_share.vault.parser import MAX_FRONTMATTER_BYTES, parse_note
from obsidian_share.vault.visibility import PublishRules, evaluate

OPT_OUT = PublishRules(default_policy="opt_out")
INCLUDE_ALL = PublishRules(include_globs=("**",))


def alias_bomb(depth: int = 12) -> str:
    lines = ["a0: &a0 [x,x,x,x,x,x,x,x,x]"]
    lines += [f"a{i}: &a{i} [" + ",".join([f"*a{i - 1}"] * 9) + "]" for i in range(1, depth)]
    return "---\n" + "\n".join(lines) + f"\ntags: [*a{depth - 1}]\n---\nbody\n"


def timed(fn):
    started = time.perf_counter()
    result = fn()
    return result, time.perf_counter() - started


# --- cost -----------------------------------------------------------------------------------------------
def test_an_alias_bomb_is_rejected_instantly_and_the_note_is_private():
    note, took = timed(lambda: parse_note(alias_bomb()))
    assert took < 0.5, f"{took:.1f}s"
    assert note.bad_frontmatter and note.tags == frozenset()
    assert not evaluate("a.md", note, OPT_OUT).public


def test_sexagesimal_numbers_are_plain_text_and_cheap():
    note, took = timed(lambda: parse_note("---\na: 1" + ":1" * 6_000 + "\nb: 12:30\n---\nbody\n"))
    assert took < 0.5, f"{took:.1f}s"
    assert note.frontmatter["b"] == "12:30" and isinstance(note.frontmatter["a"], str)
    capped, took = timed(lambda: parse_note("---\na: 1" + ":1" * 160_000 + "\n---\nbody\n"))
    assert capped.bad_frontmatter and took < 0.5, "beyond the size cap it is not even parsed"


def test_oversized_frontmatter_is_not_parsed():
    huge = "---\n" + "k: v\n" * (MAX_FRONTMATTER_BYTES // 4) + "---\nbody\n"
    note, took = timed(lambda: parse_note(huge))
    assert note.bad_frontmatter and note.frontmatter == {} and took < 0.5


def test_deeply_nested_yaml_is_rejected_not_a_crash():
    note = parse_note("---\nk: " + "[" * 20_000 + "]" * 20_000 + "\n---\nbody\n")
    assert note.bad_frontmatter


# --- fail closed ------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "text",
    [
        "---\ntitle: Salary: 2026\npublish: false\n---\nbody",   # YAML error would have dropped publish: false
        "---\npublish: false\ntags: [private\n---\nbody",         # unterminated flow sequence
        "---\npublish: false\n\tbad: tab\n---\nbody",             # tab indentation
        "---\npublish: false\nno closing fence\nbody",            # unterminated frontmatter
        "---\n- just\n- a list\n---\nbody",                       # frontmatter that is not a mapping
    ],
)
@pytest.mark.parametrize("rules", [OPT_OUT, INCLUDE_ALL], ids=["opt_out", "include-all"])
def test_frontmatter_we_cannot_read_never_publishes_a_note(text, rules):
    note = parse_note(text)
    assert note.bad_frontmatter
    verdict = evaluate("n.md", note, rules)
    assert not verdict.public and "frontmatter" in verdict.reason


@pytest.mark.parametrize("value", ["false", "False", "no", "off", "0", "[false]", "nope", "{a: 1}"])
def test_a_publish_key_that_is_not_explicitly_true_is_private(value):
    note = parse_note(f"---\npublish: {value}\n---\nbody")
    assert not evaluate("n.md", note, OPT_OUT).public


@pytest.mark.parametrize("key", ["Publish", "PUBLISH", "pUbLiSh"])
def test_frontmatter_keys_are_matched_case_insensitively(key):
    note = parse_note(f"---\n{key}: false\n---\nbody")
    assert not evaluate("n.md", note, OPT_OUT).public
    assert evaluate("n.md", parse_note(f"---\n{key}: true\n---\nbody"), PublishRules()).public


def test_an_empty_publish_value_is_no_signal_not_a_veto():
    assert evaluate("n.md", parse_note("---\npublish:\n---\nbody"), OPT_OUT).public


def test_the_good_cases_still_work():
    note = parse_note("---\ntitle: Hello\ndate: 2026-03-02\ntags: [a, b/c]\n---\n# Hi\nbody #t\n")
    assert not note.bad_frontmatter and note.frontmatter["title"] == "Hello"
    assert {"a", "b", "b/c", "t"} <= note.tags
    assert parse_note("no frontmatter at all").frontmatter == {}
    assert not parse_note("no frontmatter at all").bad_frontmatter
    assert parse_note("---\n---\nbody").frontmatter == {}


def test_non_scalar_list_items_are_ignored_for_tags_and_aliases():
    note = parse_note("---\ntags: [ok, [nested, list], {a: b}]\naliases: [fine, [x]]\n---\n")
    assert note.tags == {"ok"} and note.aliases == ("fine",)


# --- comments never reach readers -------------------------------------------------------------------------------
def test_obsidian_and_html_comments_are_removed_from_body_links_tags_and_title():
    note = parse_note("# Visible\nkeep %%secret [[Hidden]] #hidden%% this <!-- also secret #x --> end\n")
    assert "secret" not in note.body and "hidden" not in note.body.lower() and "<!--" not in note.body
    assert note.links == () and "hidden" not in note.tags and "x" not in note.tags
    assert "keep" in note.body and "end" in note.body


def test_comment_markers_inside_code_are_left_alone():
    note = parse_note("`%%not a comment%%`\n```\n%%also not%%\n<!-- nor this -->\n```\n")
    assert "%%not a comment%%" in note.body and "%%also not%%" in note.body and "<!-- nor this -->" in note.body


def test_unterminated_comments_and_comment_storms_are_cheap():
    for payload in ("%%" + "a" * 500_000, "<!--" * 200_000, "%%a" * 200_000, "<!-- x -->" * 100_000):
        _, took = timed(lambda p=payload: parse_note(p))
        assert took < 1.5, (payload[:12], f"{took:.1f}s")


@pytest.mark.parametrize("lead", ["\n", "\n\n", " \n", "\r\n", "\t\n"])
@pytest.mark.parametrize("rules", [OPT_OUT, INCLUDE_ALL], ids=["opt_out", "include-all"])
def test_a_veto_after_leading_blank_lines_still_vetoes(lead, rules):
    """The previous parser tolerated blank lines before the opening fence; losing that would silently drop
    a ``publish: false`` and publish the note under opt_out / include globs."""
    note = parse_note(f"{lead}---\npublish: false\n---\nbody")
    assert note.frontmatter == {"publish": False}
    assert not evaluate("n.md", note, rules).public


# --- a private marker inside a comment is still a veto (comments are stripped from the PAGE, not from the rules) ---
@pytest.mark.parametrize("marker", ["%% #private %%", "<!-- #private -->", "%% #draft %%", "text %%\n#private\n%% text"])
@pytest.mark.parametrize("rules", [OPT_OUT, INCLUDE_ALL], ids=["opt_out", "include-all"])
def test_a_private_tag_hidden_in_a_comment_still_keeps_the_note_private(marker, rules):
    note = parse_note(f"# Title\nbody {marker}\n")
    assert "private" not in note.body and "draft" not in note.body, "the comment itself never reaches the page"
    assert not evaluate("n.md", note, rules).public


def test_a_public_tag_hidden_in_a_comment_does_not_publish_the_note():
    """The asymmetry is deliberate: commenting out `#public` is how an author UNPUBLISHES."""
    note = parse_note("# Title\nbody %% #public %% and <!-- #publish -->\n")
    assert not evaluate("n.md", note, PublishRules()).public


def test_a_visible_public_tag_still_publishes():
    assert evaluate("n.md", parse_note("# Title\n#public\n"), PublishRules()).public


# --- findings of the independent regression review of the first fix set ----------------------------------------------
def test_unclosed_html_comment_openers_are_not_quadratic():
    for payload in ["-->" + "<!--" * 40_000, "-->" + "<!--" * 400_000, "%%" + "a%%" * 1 + "x" * 1_000_000, "<!--" * 400_000 + "-->"]:
        _, took = timed(lambda p=payload: parse_note(p))
        assert took < 1.0, (payload[:8], f"{took:.1f}s")


def test_comment_stripping_still_removes_closed_comments_and_keeps_unclosed_text():
    note = parse_note("keep <!-- gone --> keep2 %% gone2 %% keep3 <!-- open never closed\nstill here\n")
    assert "gone" not in note.body and "keep" in note.body and "keep2" in note.body and "keep3" in note.body
    assert "open never closed" in note.body and "still here" in note.body


@pytest.mark.parametrize("opener", ["----", "-----", "---　", "--- ", "---\x0c", "---  "])
@pytest.mark.parametrize("rules", [OPT_OUT, INCLUDE_ALL], ids=["opt_out", "include-all"])
def test_an_opener_the_old_parser_accepted_never_turns_a_veto_into_a_publication(opener, rules):
    """A near-miss fence (more dashes, a Unicode space typed by a Korean IME) must not silently drop the block
    that says ``publish: false``: it is unreadable, therefore private."""
    note = parse_note(f"{opener}\npublish: false\n{opener}\nbody")
    assert not evaluate("n.md", note, rules).public


def test_a_dots_line_does_not_close_the_block_early():
    note = parse_note("---\npublish: true\n...\ntags: [private]\n---\nbody")
    assert not evaluate("n.md", note, PublishRules()).public
    assert not evaluate("n.md", parse_note("---\npublish: false\n...\ntitle: x\n---\nbody"), OPT_OUT).public


def test_ordinary_numbers_stay_numbers_but_clock_times_stay_text():
    fm = parse_note("---\norder: 3\nratio: 0.5\nhex: 0x1F\nbig: 1_000\ntime: 12:30\nsexa: 1:30:45\nneg: -7\n---\n").frontmatter
    assert fm["order"] == 3 and fm["ratio"] == 0.5 and fm["hex"] == 31 and fm["big"] == 1000 and fm["neg"] == -7
    assert fm["time"] == "12:30" and fm["sexa"] == "1:30:45"


@pytest.mark.parametrize("value,public", [("1", False), ("2", False), ("1.0", False), ('"1"', True), ("true", True), ("yes", True), ('"yes"', True)])
def test_only_explicit_true_publishes_a_bare_number_never_does(value, public):
    assert evaluate("n.md", parse_note(f"---\npublish: {value}\n---\nbody"), PublishRules()).public is public


def test_a_path_too_long_to_match_any_glob_is_private_not_unexcluded():
    from obsidian_share.vault.visibility import MAX_MATCH_PATH

    long_path = "a/" * (MAX_MATCH_PATH // 2 + 10) + "n.md"
    assert not evaluate(long_path, parse_note("---\npublish: true\n---\n"), PublishRules()).public
    assert not evaluate(long_path, parse_note("body"), OPT_OUT).public



# --- final differential fuzz (2.4M notes against the previous implementation) ------------------------------------------------
@pytest.mark.parametrize("text", ['{\n"publish": false\n}\n#public', '{\n"tags": ["private"]\n}\n', '  {\n  "publish": false\n}\n#public'])
@pytest.mark.parametrize("rules", [OPT_OUT, INCLUDE_ALL, PublishRules()], ids=["opt_out", "include-all", "opt_in"])
def test_json_style_frontmatter_the_old_parser_read_is_unreadable_not_ignored(text, rules):
    assert not evaluate("n.md", parse_note(text), rules).public


@pytest.mark.parametrize(
    "text",
    [
        "%%\n~~~\n#private\n%%\n#public",              # a comment swallowing an unclosed fence
        "%% `\n#private\n%%\n#public",
        "<!--\n```\n#private\n-->\n#public",           # a fence opener INSIDE the comment that holds the marker
        "%% ``` %%\n#private\n",
    ],
)
def test_a_private_marker_in_a_comment_wins_however_comments_and_fences_interleave(text):
    for rules in (PublishRules(), OPT_OUT, INCLUDE_ALL):
        assert not evaluate("n.md", parse_note(text), rules).public, (text, rules)


@pytest.mark.parametrize("text", ["%% ``` %%\n~~~\n%% #public %%", "%% ``` %%\n```\n#public\n", "<!-- ` -->\n~~~\n#public"])
def test_a_public_tag_needs_to_be_visible_in_every_reading_of_the_note(text):
    assert not evaluate("n.md", parse_note(text), PublishRules()).public, text


def test_a_plainly_visible_public_tag_next_to_comments_still_publishes():
    assert evaluate("n.md", parse_note("# T\nhello %% note to self %% #public\n"), PublishRules()).public
    assert evaluate("n.md", parse_note("# T\n<!-- c -->\n#public\n"), PublishRules()).public


@pytest.mark.parametrize("line", ["----", "---\u3000", "---\u00a0", "---\x85", "---\u2028", "-----   "])
@pytest.mark.parametrize("rules", [OPT_OUT, INCLUDE_ALL], ids=["opt_out", "include-all"])
def test_a_fence_like_line_INSIDE_the_block_makes_it_unreadable(line, rules):
    note = parse_note(f'---\nx: "\n{line}\n#private\n"\n---\nbody')
    assert note.bad_frontmatter and not evaluate("n.md", note, rules).public


@pytest.mark.parametrize("tag", ["!!int", "!!bool maybe", "!!timestamp abc", "!!float x", "!!set 1", "!!python/object:os.system x"])
def test_exotic_yaml_tags_make_the_block_unreadable_instead_of_crashing_the_indexer(tag):
    note = parse_note(f"---\nx: {tag}\n---\nbody")  # IndexError/KeyError/AttributeError used to escape
    assert note.bad_frontmatter


def test_nested_flow_collections_are_cheap():
    deep, took = timed(lambda: parse_note("---\nx: " + "[" * 3000 + "\n---\n"))
    assert deep.bad_frontmatter and took < 0.2, f"{took:.2f}s"
    wide, took = timed(lambda: parse_note("---\n" + "\n".join(f"k{i}: " + "[" * 320 + "]" * 320 for i in range(98)) + "\n---\n"))
    assert wide.bad_frontmatter and took < 0.5, f"{took:.2f}s"
    ok = parse_note("---\ntags: [a, [b, c], {d: e}]\nx: {a: {b: [1, 2, {c: 3}]}}\n---\n")
    assert not ok.bad_frontmatter and ok.frontmatter["x"] == {"a": {"b": [1, 2, {"c": 3}]}}
