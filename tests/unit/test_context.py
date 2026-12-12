from pathlib import Path

import pytest

from obsidian_share.render.context import context_for
from obsidian_share.render.markdown import render_markdown
from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.visibility import PublishRules


def write(root: Path, rel: str, text: str | bytes) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text if isinstance(text, bytes) else text.encode())


@pytest.fixture
def index(tmp_path: Path) -> VaultIndex:
    write(tmp_path, "Home.md", "---\npublish: true\n---\n![[pic.png]] [[Secret]]\n\n![[Secret]]")
    write(tmp_path, "Secret.md", "---\npublish: false\n---\nclassified")
    write(tmp_path, "Hidden.md", "![[private.png]]")
    write(tmp_path, "attachments/pic.png", b"png")
    write(tmp_path, "attachments/private.png", b"png")
    write(tmp_path, ".obsidian/icon.png", b"png")
    return VaultIndex.build(tmp_path, PublishRules())


def test_resolve_asset_by_name_and_path(index):
    assert index.resolve_asset("pic.png") == "attachments/pic.png"
    assert index.resolve_asset("attachments/pic.png") == "attachments/pic.png"
    assert index.resolve_asset("icon.png") is None
    assert index.resolve_asset("nope.png") is None


def test_public_assets_only_those_referenced_by_public_notes(index):
    assert index.public_assets() == {"attachments/pic.png"}


def test_context_public_mode_hides_private_and_embeds(index):
    body = index.get("Home.md").parsed.body
    out = render_markdown(body, context_for(index, public_only=True), current_path="Home.md").html
    assert "/assets/attachments/pic.png" in out
    assert "classified" not in out and "/n/Secret" not in out


def test_context_full_mode_shows_private(index):
    body = index.get("Home.md").parsed.body
    out = render_markdown(body, context_for(index, public_only=False), current_path="Home.md").html
    assert "classified" in out and "/n/Secret" in out


def test_url_prefix_for_multi_vault(index):
    ctx = context_for(index, public_only=True, url_prefix="/v/main")
    assert ctx.note_url("a/b c.md") == "/v/main/n/a/b%20c"
    assert ctx.asset_url("x/y.png") == "/v/main/assets/x/y.png"
