"""move_note must keep standard Markdown links working: links elsewhere that point at the moved note, and
the relative links INSIDE the moved note (its folder changes, so '../x.md' may now mean something else)."""

import pytest

from obsidian_share.mcp.notes import rewrite_markdown_links

NOTES = {"wiki/a.md", "wiki/concepts/target.md", "wiki/other.md", "wiki/deep/er/leaf.md", "people/ada.md", "Top.md"}
ASSETS = {"wiki/img/flow.png", "wiki/concepts/local.png"}


def exists(path: str) -> str | None:
    lowered = {p.lower(): p for p in NOTES | ASSETS}
    return lowered.get(path.lower())


def rewrite(text: str, *, old: str, new: str | None = None, moved: dict[str, str] | None = None) -> str:
    return rewrite_markdown_links(text, old_path=old, new_path=new or old, moved=moved or {}, exists=exists)


MOVE = {"wiki/concepts/target.md": "wiki/archive/renamed.md"}


def test_a_link_to_the_moved_note_follows_it_from_the_linkers_own_folder():
    assert rewrite("see [t](concepts/target.md)", old="wiki/a.md", moved=MOVE) == "see [t](archive/renamed.md)"
    assert rewrite("see [t](../concepts/target.md)", old="wiki/deep/x.md", moved=MOVE) == "see [t](../archive/renamed.md)"
    assert rewrite("see [t](./concepts/target.md)", old="wiki/a.md", moved=MOVE) == "see [t](archive/renamed.md)"


def test_the_fragment_the_title_the_alt_text_and_the_url_style_are_preserved():
    assert rewrite('[t](concepts/target.md#Multi%20Head "tip")', old="wiki/a.md", moved=MOVE) == '[t](archive/renamed.md#Multi%20Head "tip")'
    assert rewrite("[t](<concepts/target.md>)", old="wiki/a.md", moved=MOVE) == "[t](<archive/renamed.md>)"
    assert rewrite("[t](/wiki/concepts/target.md)", old="wiki/a.md", moved=MOVE) == "[t](/wiki/archive/renamed.md)", "a rooted link stays rooted"


def test_new_paths_are_encoded_the_way_the_old_one_was():
    moved = {"wiki/concepts/target.md": "wiki/한글 폴더/새 이름.md"}
    assert rewrite("[t](concepts/target.md)", old="wiki/a.md", moved=moved) == "[t](한글%20폴더/새%20이름.md)", "a bare destination may not contain spaces"
    assert rewrite("[t](<concepts/target.md>)", old="wiki/a.md", moved=moved) == "[t](<한글 폴더/새 이름.md>)"
    assert rewrite("[t](concepts/target.md%23x)", old="wiki/a.md", moved=moved) == "[t](concepts/target.md%23x)", "an encoded # is part of the name: not our link"
    assert rewrite("[t](concepts/%74arget.md)", old="wiki/a.md", moved=moved) == "[t](%ED%95%9C%EA%B8%80%20%ED%8F%B4%EB%8D%94/%EC%83%88%20%EC%9D%B4%EB%A6%84.md)", "percent-encoded in, percent-encoded out"


def test_links_to_other_notes_and_unresolvable_or_external_links_are_untouched():
    text = "[o](other.md) [x](https://e.com/concepts/target.md) [m](missing.md) [p](paper.pdf) [anchor](#h)"
    assert rewrite(text, old="wiki/a.md", moved=MOVE) == text


def test_links_inside_code_are_not_rewritten():
    text = "`[t](concepts/target.md)`\n```\n[t](concepts/target.md)\n```\n[t](concepts/target.md)"
    out = rewrite(text, old="wiki/a.md", moved=MOVE)
    assert out.count("archive/renamed.md") == 1 and out.count("concepts/target.md") == 2


def test_the_moved_note_keeps_its_own_relative_links_pointing_at_the_same_files():
    text = "[o](../other.md) [p](../../people/ada.md) ![f](../img/flow.png) ![l](local.png) [self-ish](target.md#x)"
    moved = {"wiki/concepts/target.md": "wiki/deep/er/leaf2.md"}
    out = rewrite(text, old="wiki/concepts/target.md", new="wiki/deep/er/leaf2.md", moved=moved)
    assert "[o](../../other.md)" in out
    assert "[p](../../../people/ada.md)" in out
    assert "![f](../../img/flow.png)" in out
    assert "![l](../../concepts/local.png)" in out
    assert "[self-ish](leaf2.md#x)" in out, "a link to itself follows the new name"


def test_a_move_within_the_same_folder_changes_only_what_points_at_the_old_name():
    moved = {"wiki/concepts/target.md": "wiki/concepts/renamed.md"}
    out = rewrite("[o](../other.md) [t](target.md) ![l](local.png)", old="wiki/concepts/target.md", new="wiki/concepts/renamed.md", moved=moved)
    assert out == "[o](../other.md) [t](renamed.md) ![l](local.png)"


def test_root_fallback_links_are_rewritten_when_the_note_moves_so_they_keep_working():
    # `people/ada.md` was written from wiki/a.md and resolved through the vault-root fallback
    out = rewrite("[ada](people/ada.md)", old="wiki/a.md", new="wiki/x/y/a.md", moved={"wiki/a.md": "wiki/x/y/a.md"})
    assert out == "[ada](../../../people/ada.md)"


def test_nothing_to_do_returns_the_text_unchanged_even_for_hostile_input():
    payload = "[a](" * 50_000 + "![" * 50_000
    assert rewrite(payload, old="wiki/a.md", moved=MOVE) == payload


@pytest.mark.parametrize("text", ["", "no links at all", "[[wikilinks]] are not our business [[concepts/target]]"])
def test_text_without_standard_links_is_returned_as_is(text):
    assert rewrite(text, old="wiki/a.md", moved=MOVE) == text
