import unicodedata
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from obsidian_share.app import create_app
from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.visibility import PublishRules
from obsidian_share.web.site import SiteSettings, StaticSiteProvider, VaultView


def write(root: Path, rel: str, text: str | bytes) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text if isinstance(text, bytes) else text.encode())


@pytest.fixture
def vault_root(tmp_path: Path) -> Path:
    write(tmp_path, "Home.md", "---\npublish: true\nauthor: Nuri\n---\n# Home\nwelcome [[Beta]] [[Secret]]\n\n![[pic.png]]\n\n```mermaid\ngraph TD; A-->B\n```")
    write(tmp_path, "folder/Beta.md", "---\ntags: [public]\n---\nbeta graphs [[Home]]")
    write(tmp_path, "Secret.md", "---\npublish: false\n---\nclassified graphs")
    write(tmp_path, "한글.md", "---\npublish: true\n---\n한글 본문")
    write(tmp_path, "attachments/pic.png", b"\x89PNG-public")
    write(tmp_path, "attachments/private.png", b"\x89PNG-private")
    write(tmp_path, "Hidden.md", "![[private.png]]")
    write(tmp_path, "attachments/evil.svg", b"<svg onload=alert(1)></svg>")
    write(tmp_path, "Svg.md", "---\npublish: true\n---\n![[evil.svg]]")
    return tmp_path


def make_client(vault_root: Path, *, site: SiteSettings | None = None, multi: bool = False) -> TestClient:
    index = VaultIndex.build(vault_root, PublishRules())
    provider = StaticSiteProvider(
        vaults={"main": VaultView(slug="main", name="Main", index=index)},
        default_slug="main",
        multi_vault=multi,
        site=site or SiteSettings(),
    )
    return TestClient(create_app(provider))


@pytest.fixture
def client(vault_root: Path) -> TestClient:
    return make_client(vault_root)


def test_home_lists_only_public_notes_and_has_theme_attrs(client):
    res = client.get("/")
    assert res.status_code == 200
    assert 'data-theme-preset="obsidian"' in res.text and 'id="graph"' in res.text
    assert "Beta" in res.text and "한글" in res.text
    assert "Secret" not in res.text and "Hidden" not in res.text


def test_note_page_renders_markdown_meta_backlinks(client):
    res = client.get("/n/Home")
    assert res.status_code == 200
    assert '<h1 id="home">Home</h1>' in res.text
    assert 'href="/n/folder/Beta"' in res.text
    assert "Nuri" in res.text
    assert "/n/Secret" not in res.text and "classified" not in res.text
    assert 'class="mermaid"' in res.text
    beta = client.get("/n/folder/Beta")
    assert 'href="/n/Home"' in beta.text


def test_note_etag_and_conditional_get(client):
    first = client.get("/n/Home")
    etag = first.headers["etag"]
    assert client.get("/n/Home", headers={"If-None-Match": etag}).status_code == 304


def test_private_and_missing_notes_are_indistinguishable(client):
    private, missing = client.get("/n/Secret"), client.get("/n/Nope")
    assert private.status_code == missing.status_code == 404
    assert private.text.replace("Secret", "X") == missing.text.replace("Nope", "X")
    assert "classified" not in private.text


@pytest.mark.parametrize(
    "path",
    ["/n/a/%2e%2e/%2e%2e/etc/passwd", "/n/.obsidian/app", "/n/.git/config", "/n/%00", "/n/..%2f..%2fsecret"],
)
def test_traversal_attempts_are_404(client, path):
    assert client.get(path).status_code == 404


def test_nfd_url_resolves_korean_note(client):
    nfd = unicodedata.normalize("NFD", "한글")
    assert client.get("/n/" + quote(nfd)).status_code == 200


def test_graph_api_hides_private(client):
    data = client.get("/api/graph").json()
    ids = {n["id"] for n in data["nodes"]}
    assert "Home.md" in ids and "Secret.md" not in ids
    assert not any(n.get("ghost") for n in data["nodes"])


def test_local_graph_api(client):
    data = client.get("/api/graph", params={"center": "Home.md", "depth": 1}).json()
    assert {n["id"] for n in data["nodes"]} == {"Home.md", "folder/Beta.md"}
    assert client.get("/api/graph", params={"center": "Secret.md"}).json() == {"nodes": [], "edges": []}


def test_search_api_is_public_only_and_validated(client):
    hits = client.get("/api/search", params={"q": "graphs"}).json()["results"]
    assert [h["path"] for h in hits] == ["folder/Beta.md"]
    assert client.get("/api/search", params={"q": ""}).json()["results"] == []
    assert client.get("/api/search", params={"q": "graphs", "limit": 9999}).status_code == 422


def test_assets_only_when_referenced_by_public_note(client):
    ok = client.get("/assets/attachments/pic.png")
    assert ok.status_code == 200 and ok.content == b"\x89PNG-public"
    assert ok.headers["x-content-type-options"] == "nosniff"
    assert client.get("/assets/attachments/private.png").status_code == 404
    assert client.get("/assets/Home.md").status_code == 404
    assert client.get("/assets/.obsidian/x").status_code == 404


def test_svg_assets_are_sandboxed(client):
    res = client.get("/assets/attachments/evil.svg")
    assert res.status_code == 200
    assert "sandbox" in res.headers["content-security-policy"]


def test_theme_settings_applied_and_accent_validated(vault_root):
    ok = make_client(vault_root, site=SiteSettings(site_title="My <Vault>", preset="nord", accent_color="#ff0000", default_mode="dark"))
    text = ok.get("/").text
    assert 'data-theme-preset="nord"' in text and 'data-default-mode="dark"' in text
    assert "--accent: #ff0000" in text and "My &lt;Vault&gt;" in text
    evil = make_client(vault_root, site=SiteSettings(accent_color="red;}</style><script>alert(1)</script>"))
    assert "<script>alert(1)" not in evil.get("/").text


def test_unknown_preset_falls_back(vault_root):
    text = make_client(vault_root, site=SiteSettings(preset="../../x")).get("/").text
    assert 'data-theme-preset="obsidian"' in text


def test_security_headers_and_healthz(client):
    res = client.get("/")
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["referrer-policy"]
    assert client.get("/healthz").json()["status"] == "ok"


def test_every_asset_referenced_by_templates_is_served(client):
    import re

    html = client.get("/").text + client.get("/n/Home").text
    urls = set(re.findall(r'(?:src|href)="(/static/[^"]+)"', html))
    assert {"/static/css/pygments.css", "/static/css/themes.css", "/static/js/graph.js"} <= urls
    missing = [u for u in urls if client.get(u).status_code != 200]
    assert missing == []


def test_every_theme_preset_defines_light_and_dark(client):
    css = client.get("/static/css/themes.css").text
    for preset in ("obsidian", "minimal", "sepia", "nord"):
        assert f'[data-theme-preset="{preset}"] ' in css
        assert f'[data-theme-preset="{preset}"][data-mode="dark"]' in css


def test_multi_vault_prefix_routes_and_links(vault_root):
    client = make_client(vault_root, multi=True)
    home = client.get("/")
    assert home.status_code == 200 and "/v/main/" in home.text
    note = client.get("/v/main/n/Home")
    assert note.status_code == 200 and 'href="/v/main/n/folder/Beta"' in note.text
    assert client.get("/v/nope/").status_code == 404
    assert client.get("/v/nope/n/Home").status_code == 404
    assert client.get("/n/Home").status_code == 200  # alias to the default vault
