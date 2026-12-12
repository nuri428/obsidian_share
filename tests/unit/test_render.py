import re
from dataclasses import replace

from obsidian_share.render.markdown import RenderContext, render_markdown, slugify

NOTES = {
    "Home.md": "# Home\nhello",
    "folder/Beta.md": "Beta body with **bold**",
    "Secret.md": "classified",
    "Loop.md": "loop start\n\n![[Loop]]",
    "Outer.md": "outer\n\n![[Inner]]",
    "Inner.md": "inner text\n\n![[Deep]]",
    "Deep.md": "deep text",
}
PRIVATE = {"Secret.md"}


def make_ctx(*, public_only: bool = True) -> RenderContext:
    def resolve(target: str) -> str | None:
        wanted = target.lower().removesuffix(".md")
        for path in NOTES:
            if path.lower().removesuffix(".md") == wanted or path.lower().rsplit("/", 1)[-1].removesuffix(".md") == wanted:
                return path
        return None

    return RenderContext(
        resolve_note=resolve,
        resolve_asset=lambda name: "attachments/pic.png" if name == "pic.png" else None,
        is_public=lambda path: path not in PRIVATE,
        read_note=NOTES.get,
        public_only=public_only,
    )


def html_of(text: str, **kwargs) -> str:
    return render_markdown(text, make_ctx(**kwargs)).html


def test_basic_markdown_features():
    out = html_of("# T\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n~~gone~~ and **bold**")
    assert "<table>" in out and "<s>gone</s>" in out and "<strong>bold</strong>" in out


def test_raw_html_and_scripts_are_neutralized():
    out = html_of('<script>alert(1)</script><img src=x onerror="alert(1)"><b>x</b>')
    assert re.findall(r"<(\w+)", out) == ["p"]
    assert "&lt;script&gt;" in out


def test_dangerous_link_schemes_are_removed():
    out = html_of("[x](javascript:alert(1)) [y](data:text/html;base64,AAAA) [ok](https://example.com)")
    assert 'href="javascript' not in out and 'href="data' not in out
    assert out.count("<a ") == 1 and 'href="https://example.com"' in out


def test_external_links_get_noopener():
    assert "noopener" in html_of("[ok](https://example.com)")


def test_wikilink_resolved_with_alias_heading_and_unicode_url():
    out = html_of("[[Beta|the beta]] and [[Home#My Section]]")
    assert 'href="/n/folder/Beta"' in out and ">the beta</a>" in out
    assert 'href="/n/Home#my-section"' in out


def test_public_mode_private_target_renders_like_a_missing_link():
    out = html_of("see [[Secret]] and [[Secret|alias]]")
    assert "Secret.md" not in out and "/n/Secret" not in out and "<a" not in out
    assert out.count('class="wikilink broken"') == 2


def test_full_mode_keeps_private_links():
    assert 'href="/n/Secret"' in html_of("[[Secret]]", public_only=False)


def test_unresolved_wikilink_is_marked_broken_not_linked():
    out = html_of("[[Nope]]")
    assert 'class="wikilink broken"' in out and "href" not in out


def test_wikilink_text_is_escaped():
    out = html_of("[[<img src=x onerror=1>]]")
    assert "<img" not in out


def test_image_embed_uses_asset_url_and_width():
    out = html_of("![[pic.png]] ![[pic.png|300]]")
    assert 'src="/assets/attachments/pic.png"' in out and 'width="300"' in out


def test_unresolved_image_embed_is_text_not_image():
    out = html_of("![[missing.png]]")
    assert "<img" not in out and "missing.png" in out


def test_note_embed_is_transcluded_with_title_link():
    out = html_of("![[Beta]]")
    assert 'class="embed"' in out and "<strong>bold</strong>" in out and "/n/folder/Beta" in out


def test_private_note_embed_is_hidden_in_public_mode():
    out = html_of("![[Secret]]")
    assert "classified" not in out
    assert "classified" in html_of("![[Secret]]", public_only=False)


def test_embed_cycle_and_depth_are_limited():
    assert html_of("![[Loop]]").count("loop start") <= 1
    one = render_markdown("![[Outer]]", make_ctx(), current_path="Home.md").html
    assert "outer" in one and "inner text" not in one and 'class="embed-missing"' in one
    two_ctx = replace(make_ctx(), max_embed_depth=2)
    two = render_markdown("![[Outer]]", two_ctx, current_path="Home.md").html
    assert "inner text" in two and "deep text" not in two


def test_self_embed_is_blocked():
    result = render_markdown("![[Loop]]", make_ctx(), current_path="Loop.md")
    assert "loop start" not in result.html


def test_callout_rendering():
    out = html_of("> [!warning] Careful\n> be **safe**\n\n> [!note]\n> only body")
    assert 'class="callout callout-warning"' in out
    assert '<div class="callout-title">Careful</div>' in out
    assert 'callout-note' in out and '<div class="callout-title">Note</div>' in out
    assert "[!warning]" not in out


def test_code_blocks_highlighted_and_mermaid_passthrough():
    out = html_of("```python\nprint('x')\n```\n\n```mermaid\ngraph TD; A-->B\n```")
    assert 'class="language-python"' in out and '<span class="nb">print</span>' in out
    assert '<pre class="mermaid">graph TD; A--&gt;B' in out


def test_tasklist_renders_disabled_checkbox():
    out = html_of("- [x] done\n- [ ] todo")
    assert 'type="checkbox"' in out and "disabled" in out


def test_math_footnote_passthrough():
    out = html_of("inline $a+b$ and note[^1]\n\n[^1]: footnote text")
    assert "math" in out and "footnote" in out


def test_toc_and_heading_ids_with_korean_and_duplicates():
    result = render_markdown("# 소개\n## 사용법\n## 사용법\n### `code` head", make_ctx())
    ids = [item.id for item in result.toc]
    assert ids == ["소개", "사용법", "사용법-1", "code-head"]
    assert [item.level for item in result.toc] == [1, 2, 2, 3]
    assert 'id="사용법-1"' in result.html


def test_slugify():
    assert slugify("My Section!") == "my-section"
    assert slugify("한글 제목") == "한글-제목"
    assert slugify("!!!") == "section"
