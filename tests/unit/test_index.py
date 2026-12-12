import unicodedata
from pathlib import Path

import pytest

from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.visibility import PublishRules


def write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    write(tmp_path, "Home.md", "---\npublish: true\n---\n# Home\nsee [[Alpha]] and [[folder/Beta|b]] and [[Missing]]")
    write(tmp_path, "Alpha.md", "---\npublish: true\naliases: [Al]\n---\nlinks [[Secret]] and [[Home]]")
    write(tmp_path, "folder/Beta.md", "#public beta body about graphs")
    write(tmp_path, "Secret.md", "---\npublish: false\n---\nclassified graphs note")
    write(tmp_path, "한글.md", "---\npublish: true\n---\n한글 본문 [[Home]]")
    write(tmp_path, ".obsidian/app.json", "{}")
    write(tmp_path, "attachments/pic.png", "bin")
    return tmp_path


@pytest.fixture
def index(vault: Path) -> VaultIndex:
    return VaultIndex.build(vault, PublishRules())


def test_build_skips_system_dirs_and_non_notes(index):
    assert sorted(index.paths()) == ["Alpha.md", "Home.md", "Secret.md", "folder/Beta.md", "한글.md"]


def test_resolve_link_by_basename_path_and_alias(index):
    assert index.resolve_link("Alpha") == "Alpha.md"
    assert index.resolve_link("alpha") == "Alpha.md"
    assert index.resolve_link("folder/Beta") == "folder/Beta.md"
    assert index.resolve_link("Beta") == "folder/Beta.md"
    assert index.resolve_link("Al") == "Alpha.md"
    assert index.resolve_link("Nope") is None


def test_backlinks_and_outlinks_include_private(index):
    assert index.backlinks("Home.md") == ["Alpha.md", "한글.md"]
    assert "Secret.md" in index.outlinks("Alpha.md")


def test_visibility_cached_on_records(index):
    assert index.get("Home.md").visibility.public is True
    assert index.get("Secret.md").visibility.public is False
    assert index.get("folder/Beta.md").visibility.public is True


def test_public_graph_hides_private_nodes_edges_and_ghosts(index):
    graph = index.graph(public_only=True)
    ids = {n["id"] for n in graph["nodes"]}
    assert "Secret.md" not in ids
    assert not any(n.get("ghost") for n in graph["nodes"])
    assert all("Secret.md" not in (e["source"], e["target"]) for e in graph["edges"])


def test_full_graph_contains_private_and_ghost_nodes(index):
    graph = index.graph(public_only=False)
    ids = {n["id"] for n in graph["nodes"]}
    assert "Secret.md" in ids
    assert any(n.get("ghost") and n["title"] == "Missing" for n in graph["nodes"])


def test_search_covers_private_when_not_public_only(index):
    hits = index.search("graphs", public_only=False)
    assert {h["path"] for h in hits} == {"folder/Beta.md", "Secret.md"}


def test_search_public_only_excludes_private(index):
    hits = index.search("graphs", public_only=True)
    assert {h["path"] for h in hits} == {"folder/Beta.md"}


def test_search_title_match_ranks_first_and_has_snippet(index):
    hits = index.search("beta", public_only=False)
    assert hits[0]["path"] == "folder/Beta.md"
    assert "beta" in hits[0]["snippet"].lower()


def test_search_korean_and_filters(index):
    assert [h["path"] for h in index.search("본문", public_only=False)] == ["한글.md"]
    assert [h["path"] for h in index.search("graphs", public_only=False, folder="folder")] == ["folder/Beta.md"]
    assert [h["path"] for h in index.search("graphs", public_only=False, tag="public")] == ["folder/Beta.md"]


def test_update_and_remove_file_keep_index_consistent(vault, index):
    write(vault, "New.md", "#public links [[Home]]")
    index.update_file("New.md")
    assert "New.md" in index.backlinks("Home.md")
    (vault / "New.md").unlink()
    index.remove_file("New.md")
    assert "New.md" not in index.backlinks("Home.md")
    assert index.get("New.md") is None


def test_set_rules_reevaluates_visibility(index):
    index.set_rules(PublishRules(default_policy="opt_out"))
    assert index.get("Alpha.md").visibility.public is True
    assert index.get("Secret.md").visibility.public is False


def test_nfd_filename_on_disk_is_indexed_as_nfc(tmp_path):
    nfd = unicodedata.normalize("NFD", "노트.md")
    write(tmp_path, nfd, "#public x")
    idx = VaultIndex.build(tmp_path, PublishRules())
    assert idx.paths() == ["노트.md"]


def test_sha_changes_with_content(vault, index):
    before = index.get("Home.md").sha
    write(vault, "Home.md", "changed")
    index.update_file("Home.md")
    assert index.get("Home.md").sha != before


def test_version_bumps_on_every_mutation(vault, index):
    v0 = index.version
    write(vault, "New.md", "x")
    index.update_file("New.md")
    v1 = index.version
    index.remove_file("New.md")
    v2 = index.version
    index.set_rules(PublishRules(default_policy="opt_out"))
    assert v0 < v1 < v2 < index.version


def test_local_graph_depth_and_privacy(index):
    one = index.local_graph("Home.md", depth=1, public_only=True)
    ids = {n["id"] for n in one["nodes"]}
    assert ids == {"Home.md", "Alpha.md", "folder/Beta.md", "한글.md"}
    assert all(e["source"] in ids and e["target"] in ids for e in one["edges"])
    assert index.local_graph("Nope.md", depth=1, public_only=True) == {"nodes": [], "edges": []}
    full = index.local_graph("Alpha.md", depth=1, public_only=False)
    assert "Secret.md" in {n["id"] for n in full["nodes"]}


def test_search_snippet_is_plain_text(tmp_path):
    write(tmp_path, "N.md", "# Title\nsee [[Other|the other]] and [[Plain]] with **bold** `code` needle here\n")
    idx = VaultIndex.build(tmp_path, PublishRules(default_policy="opt_out"))
    snippet = idx.search("needle", public_only=True)[0]["snippet"]
    assert "needle" in snippet
    assert not any(token in snippet for token in ("[[", "]]", "**", "`", "# "))
    assert "the other" in snippet and "Plain" in snippet
