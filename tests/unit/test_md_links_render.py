"""Rendering of standard Markdown links and images on the public site (stage 12).

The invariant carried over from wikilinks: a link to a PRIVATE note must render exactly like a link to a
note that does not exist, or readers could probe which private notes exist.
"""

from pathlib import Path

import pytest

from obsidian_share.render.context import context_for
from obsidian_share.render.markdown import render_markdown
from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.visibility import PublishRules

PUBLIC = "---\npublish: true\n---\n"


@pytest.fixture
def snapshot(tmp_path: Path):
    files = {
        "wiki/index.md": PUBLIC + "# Index\n",
        "wiki/concepts/attention.md": PUBLIC + "# Attention\n## Multi Head\ntext\n",
        "wiki/concepts/한글 페이지.md": PUBLIC + "# 한글\n",
        "wiki/embedded/inner.md": PUBLIC + "[sibling](peer.md) ![pic](inner.png)\n",
        "wiki/embedded/peer.md": PUBLIC + "# Peer\n",
        "people/ada.md": "# Ada\nprivate\n",
        "wiki/img-user.md": PUBLIC + "![the chart](img/flow.png)\n",  # a PUBLIC page embeds it: the site serves it
    }
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (tmp_path / "wiki" / "img").mkdir()
    (tmp_path / "wiki" / "img" / "flow.png").write_bytes(b"\x89PNG")
    (tmp_path / "wiki" / "embedded" / "inner.png").write_bytes(b"\x89PNG")
    (tmp_path / "secret.png").write_bytes(b"\x89PNG")
    return VaultIndex.build(tmp_path, PublishRules()).snapshot()


def render(snapshot, text: str, *, source: str = "wiki/index.md", public_only: bool = True, prefix: str = "") -> str:
    ctx = context_for(snapshot, public_only=public_only, url_prefix=prefix)
    return render_markdown(text, ctx, current_path=source).html


def test_a_link_to_a_public_note_goes_to_its_page_with_a_heading_anchor(snapshot):
    html = render(snapshot, "[Attention](concepts/attention.md#Multi%20Head)")
    assert 'href="/n/wiki/concepts/attention#multi-head"' in html and 'class="wikilink"' in html


def test_relative_paths_are_resolved_from_the_folder_of_the_note_holding_the_link(snapshot):
    assert 'href="/n/wiki/index"' in render(snapshot, "[up](../index.md)", source="wiki/concepts/attention.md")
    assert 'href="/n/wiki/index"' in render(snapshot, "[root style](/wiki/index.md)", source="wiki/concepts/attention.md")
    assert 'href="/n/wiki/concepts/attention"' in render(snapshot, "[same folder](attention.md)", source="wiki/concepts/x.md")


def test_korean_and_percent_encoded_targets_resolve(snapshot):
    # (a bare space is not allowed in a CommonMark destination: it must be %20 or written inside <...>)
    for target in ("concepts/%ED%95%9C%EA%B8%80%20%ED%8E%98%EC%9D%B4%EC%A7%80.md", "<concepts/한글 페이지.md>", "concepts/%ED%95%9C%EA%B8%80%20%ED%8E%98%EC%9D%B4%EC%A7%80.md#x"):
        html = render(snapshot, f"[x]({target})")
        assert "/n/wiki/concepts/" in html and 'class="wikilink"' in html, target


def test_the_multi_vault_prefix_is_applied(snapshot):
    assert 'href="/v/work/n/wiki/index"' in render(snapshot, "[i](index.md)", prefix="/v/work")


def test_a_private_target_renders_exactly_like_a_missing_one(snapshot):
    private = render(snapshot, "see [the person](../people/ada.md) here")
    missing = render(snapshot, "see [the person](../people/zzz-nobody.md) here")
    assert private == missing, "private and missing must be indistinguishable"
    assert "<a " not in private and "ada" not in private and "people" not in private
    assert '<span class="wikilink broken">the person</span>' in private


def test_the_full_vault_view_still_links_private_notes_for_mcp_style_rendering(snapshot):
    html = render(snapshot, "[the person](../people/ada.md)", public_only=False)
    assert 'href="/n/people/ada"' in html


def test_external_urls_anchors_and_other_files_are_left_alone(snapshot):
    html = render(snapshot, "[a](https://example.com/x.md) [b](#section) [c](paper.pdf) [d](mailto:a@b.c)")
    assert 'href="https://example.com/x.md"' in html and 'href="#section"' in html and 'href="paper.pdf"' in html
    assert "broken" not in html


def test_images_resolve_to_assets_and_unresolvable_ones_become_their_alt_text(snapshot):
    html = render(snapshot, "![flow chart](img/flow.png)")
    assert 'src="/assets/wiki/img/flow.png"' in html and 'alt="flow chart"' in html and 'loading="lazy"' in html
    gone = render(snapshot, "![missing diagram](img/nope.png)")
    assert "<img" not in gone and "missing diagram" in gone
    outside = render(snapshot, "![x](../../etc/passwd.png)")
    assert "<img" not in outside and "etc/passwd" not in outside
    remote = render(snapshot, "![r](https://cdn.example.com/a.png)")
    assert 'src="https://cdn.example.com/a.png"' in remote


def test_links_inside_an_embedded_note_resolve_from_the_embedded_notes_own_folder(snapshot):
    html = render(snapshot, "![[inner]]")
    assert 'href="/n/wiki/embedded/peer"' in html, "sibling of the EMBEDDED note, not of the embedding one"
    assert 'src="/assets/wiki/embedded/inner.png"' in html


def test_link_text_is_escaped_and_a_hostile_target_cannot_inject_attributes(snapshot):
    from html.parser import HTMLParser

    class Collect(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.tags: list[tuple[str, dict[str, str | None]]] = []

        def handle_starttag(self, tag, attrs):
            self.tags.append((tag, dict(attrs)))

    html = render(snapshot, '[<img src=x onerror=alert(1)>](index.md) [x](index.md"onmouseover="alert(1)) [y](index.md<script>)')
    parsed = Collect()
    parsed.feed(html)
    tags = {tag for tag, _ in parsed.tags}
    assert tags <= {"p", "a", "span"}, f"no element other than links may appear: {tags}"
    allowed = {"href", "class", "rel"}
    assert all(set(attrs) <= allowed for tag, attrs in parsed.tags if tag == "a"), [a for t, a in parsed.tags if t == "a"]
    assert "&lt;img src=x onerror=alert(1)&gt;" in html, "markup in the link text is shown as text"


def test_nested_structures_around_links_do_not_break_the_pairing(snapshot):
    html = render(snapshot, "**[bold](index.md)** and [![img](img/flow.png)](concepts/attention.md) and [a](../people/ada.md) [b](index.md)")
    assert html.count("<a ") == 3 and html.count('<span class="wikilink broken">') == 1 and html.count("</span>") == 1
    assert "</a></strong>" in html
