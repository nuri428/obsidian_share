"""Web-level regressions from the stage-3 security review."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from obsidian_share.app import create_app
from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.visibility import PublishRules
from obsidian_share.web.site import SiteSettings, StaticSiteProvider, VaultView


def write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


@pytest.fixture
def setup(tmp_path: Path):
    write(tmp_path, "한글.md", "---\npublish: true\n---\n본문 [[Pub]]")
    write(tmp_path, "Pub.md", "---\npublish: true\n---\nhello")
    write(tmp_path, "Priv.md", "---\npublish: false\n---\nsecret")
    index = VaultIndex.build(tmp_path, PublishRules())
    provider = StaticSiteProvider(
        vaults={"main": VaultView(slug="main", name="Main", index=index)},
        default_slug="main",
        site=SiteSettings(),
    )
    return TestClient(create_app(provider)), tmp_path, index


def test_korean_graph_center_does_not_break_headers(setup):
    client, _, _ = setup
    res = client.get("/api/graph", params={"center": "한글.md", "depth": 1})
    assert res.status_code == 200
    assert {n["id"] for n in res.json()["nodes"]} == {"한글.md", "Pub.md"}
    assert res.headers["etag"].isascii()


def test_header_injection_attempt_in_center_is_harmless(setup):
    client, _, _ = setup
    res = client.get("/api/graph", params={"center": "x\r\nSet-Cookie: a=b"})
    assert res.status_code == 200
    assert "set-cookie" not in res.headers


def test_note_etag_does_not_change_when_only_private_notes_change(setup):
    client, root, index = setup
    first = client.get("/n/Pub").headers["etag"]
    write(root, "Priv.md", "---\npublish: false\n---\nedited secret")
    index.update_file("Priv.md")
    assert client.get("/n/Pub").headers["etag"] == first
    write(root, "Pub.md", "---\npublish: true\n---\nchanged")
    index.update_file("Pub.md")
    assert client.get("/n/Pub").headers["etag"] != first


def test_deleted_note_stops_being_served_and_cache_is_invalidated(setup):
    client, root, index = setup
    assert client.get("/n/Pub").status_code == 200
    (root / "Pub.md").unlink()
    index.update_file("Pub.md")
    assert client.get("/n/Pub").status_code == 404


def test_graph_tooltip_labels_are_escaped_in_js():
    js = (Path(__file__).parents[2] / "src/obsidian_share/static/js/graph.js").read_text()
    assert '.nodeLabel("title")' not in js
    assert "escapeHtml" in js or "textContent" in js


def test_weak_and_wildcard_if_none_match(setup):
    client, _, _ = setup
    etag = client.get("/n/Pub").headers["etag"]
    assert client.get("/n/Pub", headers={"If-None-Match": f"W/{etag}"}).status_code == 304
    assert client.get("/n/Pub", headers={"If-None-Match": f'"other", {etag}'}).status_code == 304
    assert client.get("/n/Pub", headers={"If-None-Match": "*"}).status_code == 304
    assert client.get("/n/Pub", headers={"If-None-Match": '"nope"'}).status_code == 200


def test_etag_changes_when_theme_changes(tmp_path):
    write(tmp_path, "Pub.md", "---\npublish: true\n---\nhello")
    index = VaultIndex.build(tmp_path, PublishRules())
    tags = []
    for preset in ("obsidian", "nord"):
        provider = StaticSiteProvider(
            vaults={"main": VaultView(slug="main", name="Main", index=index)},
            default_slug="main",
            site=SiteSettings(preset=preset),
        )
        tags.append(TestClient(create_app(provider)).get("/n/Pub").headers["etag"])
    assert tags[0] != tags[1]


def test_404_page_keeps_vault_prefix_and_api_404_is_json(tmp_path):
    write(tmp_path, "Pub.md", "---\npublish: true\n---\nhello")
    index = VaultIndex.build(tmp_path, PublishRules())
    provider = StaticSiteProvider(
        vaults={"main": VaultView(slug="main", name="Main", index=index)},
        default_slug="main",
        multi_vault=True,
        site=SiteSettings(),
    )
    client = TestClient(create_app(provider))
    page = client.get("/v/main/n/nope")
    assert page.status_code == 404 and 'href="/v/main/"' in page.text
    assert client.get("/v/main/api/nothing").headers["content-type"].startswith("application/json")
    # a note whose path merely contains "api" must still get the HTML 404
    assert "text/html" in client.get("/v/main/n/dev/api/x").headers["content-type"]
