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


def test_hidden_symlinked_and_outside_files_that_really_exist_are_never_served(tmp_path):
    """The 404s above could also happen because nothing exists there. Here the targets EXIST (and say
    ``publish: true``): only the guards can be what stops them."""
    vault = tmp_path / "vault"
    write(vault, "Home.md", "---\npublish: true\n---\nhome")
    write(vault, ".obsidian/app.md", "---\npublish: true\n---\nobsidian secret")
    write(vault, ".git/info.md", "---\npublish: true\n---\ngit secret")
    write(tmp_path, "outside.md", "---\npublish: true\n---\noutside secret")
    write(vault, "attachments/outside.png", b"x")
    (vault / "link.md").symlink_to(tmp_path / "outside.md")
    (vault / "dirlink").symlink_to(tmp_path, target_is_directory=True)
    (vault / "attachments" / "linked.png").symlink_to(tmp_path / "outside.md")
    client = make_client(vault)
    for path in ["/n/.obsidian/app", "/n/.git/info", "/n/link", "/n/dirlink/outside", "/n/..%2foutside",
                 "/assets/.obsidian/app.md", "/assets/link.md", "/assets/attachments/linked.png", "/assets/.git/info.md"]:
        response = client.get(path)
        assert response.status_code == 404 and b"secret" not in response.content, path
    assert client.get("/n/Home").status_code == 200
    assert "secret" not in client.get("/api/search", params={"q": "secret"}).text
    assert "outside" not in str(client.get("/api/graph").json())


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


def test_a_private_note_that_links_to_a_public_one_never_shows_up_in_its_backlinks(tmp_path):
    write(tmp_path, "Public.md", "---\npublish: true\n---\n# Public\nbody")
    write(tmp_path, "Diary.md", "---\npublish: false\n---\n# My secret diary\nI think about [[Public]] a lot")
    write(tmp_path, "Friend.md", "---\npublish: true\n---\n# Friend\nsee [[Public]]")
    client = make_client(tmp_path)
    page = client.get("/n/Public").text
    assert "Friend" in page, "a public backlink is listed"
    assert "diary" not in page.lower() and "Diary" not in page, "a private backlink must not leak its title"
    assert "diary" not in str(client.get("/api/graph").json()).lower()


def test_slug_routes_exist_only_while_multi_vault_is_on(vault_root):
    off = make_client(vault_root, multi=False)
    for path in ["/v/main/", "/v/main/n/Home", "/v/main/api/graph", "/v/main/api/search?q=home"]:
        assert off.get(path).status_code == 404, path
    assert off.get("/").status_code == 200 and off.get("/n/Home").status_code == 200, "the default aliases keep working"
    on = make_client(vault_root, multi=True)
    assert on.get("/v/main/n/Home").status_code == 200 and on.get("/v/main/api/graph").status_code == 200


def test_head_requests_are_answered_like_get_without_a_body_on_the_public_site_and_healthz(client):
    for path in ("/", "/api/graph", "/healthz"):
        got, head = client.get(path), client.head(path)
        assert head.status_code == got.status_code == 200, path
        assert head.content == b"", path
    assert client.head("/n/does-not-exist").status_code == 404


def test_a_deployment_that_changes_the_markup_changes_every_etag_so_no_browser_keeps_the_old_page(client, monkeypatch):
    from obsidian_share.core.version import PRODUCT_VERSION
    from obsidian_share.web import public

    assert public.APP_VERSION.startswith(PRODUCT_VERSION), "the page version includes the product version"
    note, graph = client.get("/n/Home"), client.get("/api/graph")
    assert client.get("/n/Home", headers={"If-None-Match": note.headers["etag"]}).status_code == 304
    assert client.get("/api/graph", headers={"If-None-Match": graph.headers["etag"]}).status_code == 304
    monkeypatch.setattr(public, "APP_VERSION", "a-newer-deployment")
    assert client.get("/n/Home", headers={"If-None-Match": note.headers["etag"]}).status_code == 200, "an old ETag no longer matches"
    assert client.get("/api/graph", headers={"If-None-Match": graph.headers["etag"]}).status_code == 200, "the graph is versioned too"
