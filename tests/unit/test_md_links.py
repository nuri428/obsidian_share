"""Standard Markdown links ([text](path.md), ![alt](pic.png)) as first-class links (stage 12).

Semantics, defined here and in the README (not borrowed from memory of what Obsidian does):
  * `path.md` resolves relative to the folder of the note that contains the link;
  * if nothing is there, from the vault root; a leading `/` means the vault root only;
  * there is NO lookup by bare name (that is what [[wikilinks]] are for);
  * the href is percent-decoded, `#fragment` is split off, external URLs are not vault links.
"""

import time
from pathlib import Path

import pytest

from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.links import candidates, parse_target, relative_href
from obsidian_share.vault.parser import parse_note
from obsidian_share.vault.visibility import PublishRules

PUBLIC = "---\npublish: true\n---\n"


# --- target parsing -------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw,path,fragment,rooted",
    [
        ("concepts/attention.md", "concepts/attention.md", None, False),
        ("./a.md", "./a.md", None, False),
        ("../up/b.md#Section%20One", "../up/b.md", "Section One", False),
        ("/wiki/root.md", "/wiki/root.md", None, True),
        ("my%20note.md", "my note.md", None, False),
        ("%ED%95%9C%EA%B8%80.md#%EC%A0%88", "한글.md", "절", False),
        ("<spaced name.md>", "spaced name.md", None, False),
        ("page.md?x=1", "page.md", None, False),
    ],
)
def test_targets_that_point_into_the_vault_are_decoded(raw, path, fragment, rooted):
    target = parse_target(raw)
    assert target is not None and (target.path, target.fragment, target.rooted) == (path, fragment, rooted)


@pytest.mark.parametrize(
    "raw",
    ["https://example.com/x.md", "http://a/b.md", "mailto:a@b.c", "//cdn.example.com/x.md", "#only-an-anchor", "", "   ", "javascript:alert(1)", "data:text/plain,hi", "file:///etc/passwd", "a\x00b.md"],
)
def test_external_and_hostile_targets_are_not_vault_links(raw):
    assert parse_target(raw) is None


@pytest.mark.parametrize(
    "source,target,expected",
    [
        ("wiki/concepts/a.md", "b.md", ["wiki/concepts/b.md", "b.md"]),
        ("wiki/concepts/a.md", "../people/p.md", ["wiki/people/p.md"]),
        ("wiki/a.md", "./x/y.md", ["wiki/x/y.md", "x/y.md"]),
        ("a.md", "b.md", ["b.md"]),
        ("wiki/a.md", "/wiki/b.md", ["wiki/b.md"]),
        ("a.md", "../../escape.md", []),
        ("wiki/a.md", "../../escape.md", []),
        ("wiki/a.md", "../../../x.md", []),
    ],
)
def test_candidates_are_note_relative_first_then_vault_root_and_can_never_leave_the_vault(source, target, expected):
    assert candidates(source, parse_target(target)) == expected


@pytest.mark.parametrize(
    "source,dest,expected",
    [("wiki/a.md", "wiki/b.md", "b.md"), ("wiki/a.md", "wiki/sub/b.md", "sub/b.md"), ("wiki/deep/a.md", "wiki/b.md", "../b.md"), ("a.md", "wiki/b.md", "wiki/b.md"), ("x/a.md", "y/z/b.md", "../y/z/b.md")],
)
def test_relative_href_goes_from_the_folder_of_the_source(source, dest, expected):
    assert relative_href(source, dest) == expected


# --- extraction ----------------------------------------------------------------------------------------------------
def test_standard_links_join_the_same_link_list_as_wikilinks():
    note = parse_note("[Attention](concepts/attention.md#Heads) and [[Other]] and [web](https://x.org/a.md) and [pdf](paper.pdf)\n")
    kinds = [(l.target, l.relative, l.alias, l.heading, l.embed) for l in note.links]
    assert ("Other", False, None, None, False) in kinds
    assert ("concepts/attention.md", True, "Attention", "Heads", False) in kinds
    assert len(kinds) == 2, "an external URL and a link to a non-markdown file are not note links"


def test_standard_images_are_embeds_and_links_in_code_do_not_count():
    note = parse_note("![diagram](img/flow.png) `[x](inline.md)`\n```\n[y](fenced.md)\n```\n![remote](https://a/b.png)\n")
    assert [(l.target, l.embed, l.relative) for l in note.links] == [("img/flow.png", True, True)]


def test_a_title_after_the_url_and_percent_encoding_are_understood():
    note = parse_note('[T](my%20page.md "a title") [U](<space name.md> \'t\')')
    assert [l.target for l in note.links] == ["my page.md", "space name.md"]


def test_wikilink_style_embeds_are_unaffected():
    note = parse_note("![[pic.png]] [[Note#h|alias]]")
    assert [(l.target, l.relative) for l in note.links] == [("pic.png", False), ("Note", False)]


@pytest.mark.parametrize(
    "payload",
    ["[" * 200_000, "[a](" * 100_000, "[[a](b" * 60_000, "![" * 100_000, "[a]" + "(" * 200_000, "[x](" + "a" * 500_000, "[" + "a" * 500_000 + "](b.md)", "[a](b.md) " * 60_000, "[a](<" * 100_000],
)
def test_adversarial_link_syntax_is_parsed_in_linear_time(payload):
    started = time.perf_counter()
    parse_note(payload)
    assert time.perf_counter() - started < 1.5


# --- resolution in the index ---------------------------------------------------------------------------------------
@pytest.fixture
def vault(tmp_path: Path) -> VaultIndex:
    files = {
        "wiki/index.md": PUBLIC + "# Index\n[Attention](concepts/attention.md) [Person](../people/ada.md) ![Flow](img/flow.png) [Gone](concepts/missing.md)\n",
        "wiki/concepts/attention.md": PUBLIC + "# Attention\nback to [index](../index.md) and [root style](/wiki/index.md)\n",
        "people/ada.md": "# Ada (private)\n[wiki](../wiki/index.md)\n",
        "wiki/other.md": PUBLIC + "[by name only](attention.md) [[attention]]\n",
        "wiki/root-style.md": PUBLIC + "[from the root](people/ada.md)\n",
    }
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (tmp_path / "wiki" / "img").mkdir()
    (tmp_path / "wiki" / "img" / "flow.png").write_bytes(b"\x89PNG")
    return VaultIndex.build(tmp_path, PublishRules())


def test_note_relative_links_become_edges_backlinks_and_outlinks(vault):
    snap = vault.snapshot()
    assert snap.outlinks("wiki/index.md") == ["wiki/concepts/attention.md", "people/ada.md"]
    assert snap.backlinks("wiki/concepts/attention.md") == ["wiki/index.md", "wiki/other.md"]
    assert snap.backlinks("wiki/index.md") == ["people/ada.md", "wiki/concepts/attention.md"], "../index.md and /wiki/index.md both count"
    edges = {(e["source"], e["target"]) for e in snap.graph(public_only=False)["edges"]}
    assert ("wiki/index.md", "wiki/concepts/attention.md") in edges and ("wiki/concepts/attention.md", "wiki/index.md") in edges


def test_a_standard_link_never_resolves_by_bare_name_unlike_a_wikilink(vault):
    snap = vault.snapshot()
    # `attention.md` is not wiki/attention.md and not /attention.md; only [[attention]] finds it by name
    assert snap.outlinks("wiki/other.md") == ["wiki/concepts/attention.md"], "from the wikilink alone"
    ghosts = [n["title"] for n in snap.graph(public_only=False)["nodes"] if n.get("ghost")]
    assert "attention.md" in ghosts, "the standard link stays unresolved instead of guessing"


def test_when_nothing_is_next_to_the_note_the_vault_root_is_tried(vault):
    assert vault.snapshot().outlinks("wiki/root-style.md") == ["people/ada.md"]


def test_unresolved_standard_links_are_ghosts_in_the_full_graph_only(vault):
    snap = vault.snapshot()
    ghosts = [n["title"] for n in snap.graph(public_only=False)["nodes"] if n.get("ghost")]
    assert "concepts/missing.md" in ghosts
    assert not any(n.get("ghost") for n in snap.graph(public_only=True)["nodes"])


def test_public_views_never_see_private_notes_through_standard_links(vault):
    snap = vault.snapshot()
    assert snap.outlinks("wiki/index.md") == ["wiki/concepts/attention.md", "people/ada.md"], "MCP sees the private target"
    assert "people/ada.md" not in snap.graph(public_only=True)["nodes"].__repr__()
    assert snap.backlinks("wiki/index.md", public_only=True) == ["wiki/concepts/attention.md"], "the private note's link back is hidden"


def test_images_make_their_asset_public_only_through_a_public_note(vault):
    snap = vault.snapshot()
    assert "wiki/img/flow.png" in snap.public_assets()


def test_a_link_that_climbs_out_of_the_vault_resolves_to_nothing(tmp_path):
    (tmp_path / "a.md").write_text(PUBLIC + "[x](../../etc/passwd.md) [y](../a.md)\n", encoding="utf-8")
    snap = VaultIndex.build(tmp_path, PublishRules()).snapshot()
    assert snap.outlinks("a.md") == []


# --- attachments are not notes: no ghost nodes for images that exist ---------------------------------------------
def test_an_existing_image_never_becomes_a_ghost_note_but_a_missing_one_is_reported(tmp_path):
    (tmp_path / "a.md").write_text(PUBLIC + "![ok](pic.png) ![[also.png]] ![gone](nope.png) ![[nope2.png]]\n", encoding="utf-8")
    (tmp_path / "pic.png").write_bytes(b"\x89PNG")
    (tmp_path / "also.png").write_bytes(b"\x89PNG")
    snap = VaultIndex.build(tmp_path, PublishRules()).snapshot()
    ghosts = sorted(n["title"] for n in snap.graph(public_only=False)["nodes"] if n.get("ghost"))
    assert ghosts == ["nope.png", "nope2.png"], ghosts
    assert snap.unresolved("a.md") == ["nope.png", "nope2.png"]
