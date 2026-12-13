"""Wiki lint: what an agent maintaining a wiki needs to be told about (stage 12, step 4)."""

from pathlib import Path

import pytest

from obsidian_share.mcp.lint import lint_vault
from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.profiles import LLM_WIKI, OBSIDIAN

FILES = {
    "wiki/index.md": "# Index\n[A](a.md) [B](b.md) [C](c.md) [D1](dup1.md) [D2](sub/dup2.md) [S](secret.md)\n",
    "wiki/log.md": "# Log\nback to [index](index.md)\n",
    "wiki/a.md": "---\nsources: [raw/x.md]\n---\n# A\n[B](b.md) [broken](missing.md) ![ok](pic.png) ![gone](nope.png)\n",
    "wiki/b.md": "---\nsources: []\n---\n# B\nsee [Secret](secret.md)\n",
    "wiki/c.md": "# C\nno sources key at all\n",
    "wiki/orphan.md": "---\nsources: [raw/y.md]\n---\n# Orphan\nnobody links here\n",
    "wiki/secret.md": "---\nsources: [raw/z.md]\ntags: [private]\n---\n# Secret\nhidden by its tag\n",
    "wiki/dup1.md": "---\nsources: [s]\n---\n# Same\n",
    "wiki/sub/dup2.md": "---\nsources: [s]\n---\n# Same\n",
    "wiki/pic.png": "x",
    "notes/outside.md": "# Outside the wiki\n[w](../wiki/a.md) [broken](gone.md)\n",
    "raw/x.md": "# raw\n",
}


@pytest.fixture
def snapshot(tmp_path: Path):
    for rel, text in FILES.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return VaultIndex.build(tmp_path, LLM_WIKI.default_rules()).snapshot()


def wiki_lint(snapshot, **kw):
    return lint_vault(
        snapshot, scope=LLM_WIKI.folder_scope("wiki"), special=LLM_WIKI.special_pages("wiki"),
        requires_sources=LLM_WIKI.requires_sources, scope_is_public=True, limit=kw.pop("limit", 50), **kw,
    )


def test_an_llm_wiki_report_lists_each_problem_class(snapshot):
    report = wiki_lint(snapshot)
    assert report["scope"] == "wiki/" and report["truncated"] is False
    assert report["orphans"] == ["wiki/orphan.md"]
    assert report["broken_links"] == [{"path": "wiki/a.md", "target": "missing.md"}, {"path": "wiki/a.md", "target": "nope.png"}], "a missing image is reported, the existing one is not"
    assert report["missing_sources"] == ["wiki/b.md", "wiki/c.md"], "an empty list and a missing key both count"
    assert report["hidden_by_rules"] == [{"path": "wiki/secret.md", "reason": "private tag #private"}]
    assert report["public_links_to_private"] == [{"path": "wiki/b.md", "target": "wiki/secret.md"}, {"path": "wiki/index.md", "target": "wiki/secret.md"}]
    assert report["duplicate_titles"] == [{"title": "Same", "paths": ["wiki/dup1.md", "wiki/sub/dup2.md"]}]
    assert report["counts"] == {"orphans": 1, "broken_links": 2, "missing_sources": 2, "hidden_by_rules": 1, "public_links_to_private": 2, "unserved_assets": 0, "duplicate_titles": 1}
    assert report["checks"] == ["orphans", "broken_links", "missing_sources", "hidden_by_rules", "public_links_to_private", "unserved_assets", "duplicate_titles"]


def test_pages_outside_the_wiki_folder_are_not_linted(snapshot):
    text = str(wiki_lint(snapshot))
    assert "notes/outside.md" not in text and "gone.md" not in text, "scope is the wiki folder"


def test_the_index_and_the_log_are_never_reported_as_orphans_or_for_missing_sources(snapshot):
    report = wiki_lint(snapshot)
    assert "wiki/index.md" not in report["orphans"] and "wiki/log.md" not in report["orphans"]
    assert "wiki/index.md" not in report["missing_sources"] and "wiki/log.md" not in report["missing_sources"]


def test_a_page_linked_only_from_a_private_note_is_an_orphan_on_the_website_but_not_in_a_plain_vault(snapshot, tmp_path):
    (tmp_path / "notes" / "ref.md").write_text("[o](../wiki/orphan.md)\n", encoding="utf-8")
    index = VaultIndex.build(tmp_path, LLM_WIKI.default_rules())
    assert "wiki/orphan.md" in wiki_lint(index.snapshot())["orphans"], "no visitor can reach it"
    plain = lint_vault(
        index.snapshot(), scope="", special=frozenset(), requires_sources=False, scope_is_public=False, limit=50,
    )
    assert "wiki/orphan.md" not in plain["orphans"], "in an Obsidian vault any note linking to it counts"


def test_a_custom_private_tag_is_what_hides_a_page(tmp_path):
    (tmp_path / "wiki").mkdir()
    (tmp_path / "wiki" / "index.md").write_text("# I\n[x](x.md) [y](y.md)\n", encoding="utf-8")
    (tmp_path / "wiki" / "x.md").write_text("---\nsources: [a]\ntags: [internal]\n---\n# X\n", encoding="utf-8")
    (tmp_path / "wiki" / "y.md").write_text("---\nsources: [a]\ntags: [private]\n---\n# Y\n", encoding="utf-8")
    rules = LLM_WIKI.default_rules(wiki_dir="wiki", private_tags=("internal",))
    report = lint_vault(
        VaultIndex.build(tmp_path, rules).snapshot(), scope="wiki/", special=LLM_WIKI.special_pages("wiki"),
        requires_sources=True, scope_is_public=True, limit=50,
    )
    assert report["hidden_by_rules"] == [{"path": "wiki/x.md", "reason": "private tag #internal"}], "only the configured tag hides pages"


def test_limits_truncate_each_list_but_counts_stay_exact(tmp_path):
    (tmp_path / "wiki").mkdir()
    for i in range(12):
        (tmp_path / "wiki" / f"p{i:02}.md").write_text("# P\nno links\n", encoding="utf-8")
    report = lint_vault(
        VaultIndex.build(tmp_path, LLM_WIKI.default_rules()).snapshot(), scope="wiki/", special=frozenset(),
        requires_sources=True, scope_is_public=True, limit=5,
    )
    assert len(report["orphans"]) == 5 and report["counts"]["orphans"] == 12 and report["truncated"] is True
    assert report["orphans"] == [f"wiki/p{i:02}.md" for i in range(5)]


def test_an_obsidian_vault_gets_the_generic_checks_over_the_whole_vault(snapshot):
    report = lint_vault(
        snapshot, scope=OBSIDIAN.folder_scope("wiki"), special=OBSIDIAN.special_pages("wiki"),
        requires_sources=OBSIDIAN.requires_sources, scope_is_public=False, limit=50,
    )
    assert report["scope"] == "" and report["checks"] == ["orphans", "broken_links", "public_links_to_private", "unserved_assets", "duplicate_titles"]
    assert {"path": "notes/outside.md", "target": "gone.md"} in report["broken_links"]
    assert "missing_sources" not in report and "hidden_by_rules" not in report


def test_an_empty_vault_is_clean(tmp_path):
    report = lint_vault(VaultIndex.build(tmp_path, LLM_WIKI.default_rules()).snapshot(), scope="wiki/", special=frozenset(), requires_sources=True, scope_is_public=True, limit=50)
    assert all(report["counts"][k] == 0 for k in report["counts"]) and report["truncated"] is False


def test_lint_agrees_with_the_website_about_which_page_a_link_means_and_who_links_where(tmp_path):
    files = {
        "wiki/index.md": "# I\n[[Foo]] [x](x.md)\n",
        "wiki/x/Foo.md": "---\nsources: [a]\n---\n# Foo public\n",
        "wiki/fromraw.md": "---\nsources: [a]\n---\n# Linked only from a private source\n",
        "Foo.md": "---\ntags: [private]\n---\n# Foo private namesake\n",
        "raw/r.md": "[w](../wiki/fromraw.md)\n",
        "wiki/x.md": "---\nsources: [a]\n---\n# X\n",
    }
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    report = wiki_lint(VaultIndex.build(tmp_path, LLM_WIKI.default_rules()).snapshot())
    assert report["public_links_to_private"] == [], "[[Foo]] resolves to the PUBLIC namesake on the site: nothing is dead"
    assert "wiki/x/Foo.md" not in report["orphans"], "it is linked from the public index"
    assert "wiki/fromraw.md" in report["orphans"], "linked only from a private note: unreachable on the website"


def _vault(tmp_path, files):
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode())
    return VaultIndex.build(tmp_path, LLM_WIKI.default_rules()).snapshot()


def test_a_wikilink_from_a_public_page_to_a_private_note_is_reported_in_every_form(tmp_path):
    snap = _vault(tmp_path, {
        "wiki/index.md": "# I\nsee [[Secret]] and ![[Secret]] and [[hidden]] and [[hidden|alias]] and again [[Secret]]\n",
        "raw/Secret.md": "# S\n",
        "wiki/hidden.md": "---\ntags: [private]\n---\n# H\n",
    })
    report = wiki_lint(snap)
    assert report["public_links_to_private"] == [
        {"path": "wiki/index.md", "target": "raw/Secret.md"}, {"path": "wiki/index.md", "target": "wiki/hidden.md"},
    ], "once per target, wikilinks included (they resolve to a private note when no public namesake exists)"


def test_a_public_page_embedding_an_image_the_site_will_not_serve_is_reported(tmp_path):
    snap = _vault(tmp_path, {
        "wiki/index.md": "# I\n![a](../raw/scan.png) ![b](ok.png) ![[scan2.png]] ![[ok.png]]\n",
        "wiki/ok.png": b"x", "raw/scan.png": b"x", "raw/scan2.png": b"x",
    })
    assert wiki_lint(snap)["unserved_assets"] == [
        {"path": "wiki/index.md", "target": "raw/scan.png"}, {"path": "wiki/index.md", "target": "raw/scan2.png"},
    ]


def test_a_bare_image_name_prefers_the_copy_inside_the_published_folder(tmp_path):
    snap = _vault(tmp_path, {"wiki/index.md": "# I\n![[pic.png]]\n", "raw/pic.png": b"x", "wiki/deep/er/pic.png": b"y"})
    assert snap.public_assets() == frozenset({"wiki/deep/er/pic.png"}), "the shorter private path must not shadow the one the site can serve"
    assert snap.resolve_public_asset("pic.png") == "wiki/deep/er/pic.png"
    assert wiki_lint(snap)["unserved_assets"] == []


def test_an_unserved_image_embedded_twice_by_one_page_is_reported_once(tmp_path):
    snap = _vault(tmp_path, {"wiki/index.md": "# I\n![a](../raw/scan.png) and again ![b](../raw/scan.png)\n", "raw/scan.png": b"x"})
    assert wiki_lint(snap)["unserved_assets"] == [{"path": "wiki/index.md", "target": "raw/scan.png"}]
