"""Markdown -> safe HTML with Obsidian extensions (wikilinks, embeds, callouts).

Raw HTML in notes is never trusted: markdown-it runs with ``html=False`` and the final
output is additionally sanitized with nh3, because agents can write content that is
served on the public site.
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import quote

import nh3
from markdown_it import MarkdownIt
from markdown_it.common.utils import escapeHtml  # noqa: F401 - re-exported for plugins
from markdown_it.rules_core import StateCore
from markdown_it.token import Token
from mdit_py_plugins.dollarmath import dollarmath_plugin
from mdit_py_plugins.footnote import footnote_plugin
from pygments import highlight as pygments_highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name
from pygments.util import ClassNotFound

from obsidian_share.vault.links import parse_target
from obsidian_share.vault.mdextract import plain_text

# ---- resource limits: notes come from any git collaborator and pages are rendered for anonymous visitors
MAX_RENDER_CHARS = 100_000         # a longer note is not rendered on the web (markdown-it/nh3 turn superlinear)
MAX_EMBED_TOTAL_CHARS = 200_000    # all transcluded text of one page, together
MAX_OUTPUT_CHARS = 1_000_000       # rendered HTML before sanitising (footnote back-references amplify)
MAX_HIGHLIGHT_CHARS = 2_000        # one fence: Pygments lexers can be quadratic
MAX_HIGHLIGHT_TOTAL = 8_000        # all fences of one page
LIMIT_NOTICE = '<p class="render-limit">이 노트는 너무 커서 웹에서 표시하지 않습니다.</p>'

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".avif")


def default_note_url(path: str) -> str:
    return "/n/" + quote(path.removesuffix(".md"), safe="/")


def default_asset_url(path: str) -> str:
    return "/assets/" + quote(path, safe="/")


@dataclass(frozen=True)
class RenderContext:
    resolve_note: Callable[[str], str | None] = lambda target: None
    resolve_asset: Callable[[str], str | None] = lambda name: None
    is_public: Callable[[str], bool] = lambda path: True
    read_note: Callable[[str], str | None] = lambda path: None
    public_only: bool = True
    note_url: Callable[[str], str] = default_note_url
    asset_url: Callable[[str], str] = default_asset_url
    max_embed_depth: int = 1
    max_embeds: int = 20
    # standard [text](path.md) links and ![alt](pic.png) images: (note the link is written in, target path)
    resolve_relative_note: Callable[[str, str], str | None] = lambda source, path: None
    resolve_relative_asset: Callable[[str, str], str | None] = lambda source, path: None


@dataclass(frozen=True)
class TocItem:
    level: int
    text: str
    id: str


@dataclass(frozen=True)
class RenderResult:
    html: str
    toc: tuple[TocItem, ...]


# Ids used by the page chrome. A heading must never take one (DOM clobbering would make
# graph.js / search.js bind to author-controlled content).
RESERVED_IDS = frozenset(
    {"graph", "local-graph", "search-input", "search-results", "sidebar", "sidebar-toggle", "mode-toggle"}
)


def slugify(text: str) -> str:
    slug = unicodedata.normalize("NFC", text).strip().lower()
    slug = re.sub(r"[^\w\s-]", "", slug, flags=re.UNICODE)
    slug = re.sub(r"\s+", "-", slug).strip("-") or "section"
    return f"{slug}-section" if slug in RESERVED_IDS else slug


@dataclass
class _Budget:
    """Caps how many notes one document may transclude (bounds fan-out, not just depth)."""

    remaining: int
    embed_chars: int = MAX_EMBED_TOTAL_CHARS
    highlight_chars: int = MAX_HIGHLIGHT_TOTAL


# ---- wikilinks / embeds ----------------------------------------------------------------
_INLINE_LINK = re.compile(r"(!?)\[\[([^\[\]|#]+)(?:#([^\[\]|]*))?(?:\|([^\[\]]*))?\]\]")
_BLOCK_EMBED = re.compile(r"^!\[\[([^\[\]|#]+)(?:#([^\[\]|]*))?(?:\|([^\[\]]*))?\]\]\s*$")


def _visible(ctx: RenderContext, path: str | None) -> bool:
    return path is not None and (not ctx.public_only or ctx.is_public(path))


def _inline_html(match: re.Match[str], env: dict[str, Any]) -> str:
    ctx: RenderContext = env["ctx"]
    embed, target = bool(match.group(1)), match.group(2).strip()
    heading, alias = (match.group(3) or "").strip(), (match.group(4) or "").strip()
    label = html.escape(alias or target)

    if embed and target.lower().endswith(IMAGE_EXTENSIONS):
        asset = ctx.resolve_asset(target)
        if asset is None:
            return label
        width = f' width="{int(alias)}"' if alias.isascii() and alias.isdecimal() and len(alias) <= 4 else ""
        alt = html.escape(target if width or not alias else alias)
        return f'<img class="embed-img" src="{html.escape(ctx.asset_url(asset))}" alt="{alt}"{width} loading="lazy">'

    path = ctx.resolve_note(target)
    if path is None or not _visible(ctx, path):
        # Private targets must look exactly like missing ones, or readers could probe which
        # private notes exist.
        return f'<span class="wikilink broken">{label}</span>'
    href = ctx.note_url(path) + (f"#{slugify(heading)}" if heading else "")
    return f'<a class="wikilink" href="{html.escape(href)}">{label}</a>'


def _wikilink_rule(state: Any, silent: bool) -> bool:
    if state.src[state.pos] not in "![":
        return False
    match = _INLINE_LINK.match(state.src, state.pos)
    if match is None:
        return False
    if not silent:
        token = state.push("html_inline", "", 0)
        token.content = _inline_html(match, state.env)
        token.meta = {"label": (match.group(4) or "").strip() or match.group(2).strip()}  # for plain_text()
    state.pos = match.end()
    return True


def _embed_html(target: str, env: dict[str, Any], label: str = "") -> str:
    ctx: RenderContext = env["ctx"]
    path = ctx.resolve_note(target)
    # the text the author wrote for it: the alias when there is one (as for the inline form)
    placeholder = f'<p class="embed-missing">{html.escape(label or target)}</p>'
    budget: _Budget = env["budget"]
    if (
        path is None
        or not _visible(ctx, path)
        or env["depth"] >= ctx.max_embed_depth
        or path in env["seen"]
        or budget.remaining <= 0
        or (text := ctx.read_note(path)) is None
        or len(text) > MAX_RENDER_CHARS
        or len(text) > budget.embed_chars
    ):
        return placeholder
    budget.remaining -= 1
    budget.embed_chars -= len(text)
    inner = _render(
        text, ctx, depth=env["depth"] + 1, seen=env["seen"] | {path}, budget=budget, current=path
    ).html
    title = html.escape(path.rsplit("/", 1)[-1].removesuffix(".md"))
    link = html.escape(ctx.note_url(path))
    return (
        f'<div class="embed"><div class="embed-title"><a href="{link}">{title}</a></div>'
        f"{inner}</div>\n"
    )


def _note_embed_rule(state: Any, start: int, end: int, silent: bool) -> bool:
    if state.sCount[start] - state.blkIndent >= 4:
        return False
    line = state.getLines(start, start + 1, state.blkIndent, False).strip()
    match = _BLOCK_EMBED.match(line)
    if match is None or match.group(1).strip().lower().endswith(IMAGE_EXTENSIONS):
        return False
    if not silent:
        token = state.push("html_block", "", 0)
        token.content = _embed_html(match.group(1).strip(), state.env, (match.group(3) or "").strip())
        token.map = [start, start + 1]
    state.line = start + 1
    return True


# ---- callouts / code / headings ---------------------------------------------------------
_CALLOUT = re.compile(r"<blockquote>\n<p>\[!(\w+)\][+-]?[ \t]*(.*?)(\n|</p>)")


def _callout_sub(match: re.Match[str]) -> str:
    kind = match.group(1).lower()
    title = match.group(2).strip() or kind.capitalize()
    head = f'<blockquote class="callout callout-{kind}">\n<div class="callout-title">{title}</div>\n'
    return head + ("<p>" if match.group(3) == "\n" else "")


def _highlight(code: str, lang: str, budget: _Budget) -> str | None:
    """Highlighted HTML, or None to render plain. The NOTE chooses the lexer and some lexers are
    quadratic, so only short fences are highlighted and only up to a per-page budget."""
    if len(code) > MAX_HIGHLIGHT_CHARS or len(code) > budget.highlight_chars:
        return None
    try:
        lexer = get_lexer_by_name(lang)
    except ClassNotFound:
        return None
    budget.highlight_chars -= len(code)
    return pygments_highlight(code, lexer, HtmlFormatter(nowrap=True))


def _standard_links_rule(state: StateCore) -> None:
    """Point ``[text](path.md)`` links and ``![alt](pic.png)`` images at the site, in ONE pass over the tokens.

    A link to a note the reader may not see (private, or simply missing) becomes the bare link text in a
    ``broken`` span: exactly what a [[wikilink]] to such a note renders as, so the page never reveals
    which private notes exist. External URLs, anchors and other files are left alone.
    """
    env = state.env
    ctx: RenderContext = env["ctx"]
    current: str = env.get("current") or ""
    for block in state.tokens:
        if block.type != "inline" or not block.children:
            continue
        open_links: list[int] = []
        for index, token in enumerate(block.children):
            if token.type == "link_open":
                open_links.append(index)
            elif token.type == "link_close" and open_links:
                opener = block.children[open_links.pop()]
                _retarget_link(ctx, current, opener, token)
            elif token.type == "image":
                _retarget_image(ctx, current, token)


def _retarget_link(ctx: RenderContext, current: str, opener: Token, closer: Token) -> None:
    href = opener.attrGet("href")
    target = parse_target(href) if isinstance(href, str) else None
    if target is None or not target.path.lower().endswith(".md"):
        return
    path = ctx.resolve_relative_note(current, target.path)
    if path is None or not _visible(ctx, path):
        for token, content in ((opener, '<span class="wikilink broken">'), (closer, "</span>")):
            token.type, token.tag, token.content, token.attrs = "html_inline", "", content, {}
        return
    anchor = f"#{slugify(target.fragment)}" if target.fragment else ""
    opener.attrs = {"href": ctx.note_url(path) + anchor, "class": "wikilink"}


def _retarget_image(ctx: RenderContext, current: str, token: Token) -> None:
    src = token.attrGet("src")
    target = parse_target(src) if isinstance(src, str) else None
    if target is None:
        return  # an external image: allowed by the page's content security policy, not ours to rewrite
    asset = ctx.resolve_relative_asset(current, target.path)
    alt = plain_text(token.children)  # what a reader sees: never the markup of the alt (it may hold a link)
    if asset is None:
        token.type, token.tag, token.attrs, token.children, token.content = "text", "", {}, None, alt  # only the alt text
        return
    token.attrs = {
        "src": ctx.asset_url(asset), "alt": alt, "class": "embed-img", "loading": "lazy",
    }


_TODO = re.compile(r"\[[ xX]][ \t\n\v\f\r]+")


def _tasklist_rule(state: StateCore) -> None:
    """GitHub-style task lists in ONE pass (the packaged plugin scans backwards per item: quadratic)."""
    tokens = state.tokens
    open_lists: list[int] = []
    for index, token in enumerate(tokens):
        kind = token.type
        if kind in ("bullet_list_open", "ordered_list_open"):
            open_lists.append(index)
        elif kind in ("bullet_list_close", "ordered_list_close"):
            if open_lists:
                open_lists.pop()
        elif (
            kind == "inline"
            and index >= 2
            and tokens[index - 1].type == "paragraph_open"
            and tokens[index - 2].type == "list_item_open"
            and token.children
            and _TODO.match(token.content)
        ):
            checked = token.content[1] in "xX"
            checkbox = Token("html_inline", "", 0)
            checkbox.content = (
                '<input class="task-list-item-checkbox"' + (' checked="checked"' if checked else "")
                + ' disabled="disabled" type="checkbox">'
            )
            token.children.insert(0, checkbox)
            token.children[1].content = token.children[1].content[3:]
            token.content = token.content[3:]
            tokens[index - 2].attrSet("class", "task-list-item")
            if open_lists:
                tokens[open_lists[-1]].attrSet("class", "contains-task-list")


def _inline_text(token: Token) -> str:
    return plain_text(token.children)  # never the raw source: a heading may be only a link or a wikilink


def _assign_heading_ids(tokens: list[Token], *, enabled: bool) -> tuple[TocItem, ...]:
    if not enabled:
        return ()
    used: dict[str, int] = {}
    toc: list[TocItem] = []
    for index, token in enumerate(tokens):
        if token.type != "heading_open":
            continue
        text = _inline_text(tokens[index + 1])
        base = slugify(text)
        count = used.get(base, 0)
        used[base] = count + 1
        heading_id = base if count == 0 else f"{base}-{count}"
        token.attrSet("id", heading_id)
        toc.append(TocItem(int(token.tag[1]), text, heading_id))
    return tuple(toc)


# ---- sanitizer --------------------------------------------------------------------------
_ALLOWED_TAGS = {
    "p", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "code", "em",
    "strong", "del", "s", "ul", "ol", "li", "a", "img", "table", "thead", "tbody", "tr", "th",
    "td", "span", "div", "sup", "sub", "section", "input", "mark", "kbd",
}
_ALLOWED_ATTRS = {
    "*": {"class", "id"},
    "a": {"href", "title"},
    "img": {"src", "alt", "title", "width", "loading"},
    "input": {"type", "checked", "disabled"},
    "th": {"style"},
    "td": {"style"},
    "ol": {"start"},
}


def sanitize(raw_html: str) -> str:
    return nh3.clean(
        raw_html,
        tags=_ALLOWED_TAGS,
        attributes=_ALLOWED_ATTRS,
        url_schemes={"http", "https", "mailto"},
        link_rel="noopener noreferrer",
    )


# ---- entry point ------------------------------------------------------------------------
def _build_parser() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False})
    md.enable(["table", "strikethrough"])
    md.use(footnote_plugin).use(dollarmath_plugin)
    md.core.ruler.after("inline", "tasklists", _tasklist_rule)
    # after footnote_tail: an inline footnote ^[see [x](y.md)] is turned into tokens there, and must be
    # retargeted like any other text (a private destination must not reach the page as a raw href)
    md.core.ruler.after("footnote_tail", "standard-links", _standard_links_rule)
    md.inline.ruler.before("link", "wikilink", _wikilink_rule)
    md.block.ruler.before("paragraph", "note_embed", _note_embed_rule, {"alt": ["paragraph"]})

    rules = cast("Any", md.renderer).rules  # markdown-it's stubs do not declare the renderer's rule table
    default_fence = rules["fence"]

    def fence(tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        info = tokens[idx].info.strip().split(" ")[0]
        if info == "mermaid":
            return f'<pre class="mermaid">{html.escape(tokens[idx].content)}</pre>\n'
        if info and (marked := _highlight(tokens[idx].content, info, env["budget"])) is not None:
            return f'<pre><code class="language-{html.escape(info)}">{marked}</code></pre>\n'
        return default_fence(tokens, idx, options, env)

    rules["fence"] = fence
    return md


_PARSER = _build_parser()


def _render(
    text: str, ctx: RenderContext, *, depth: int, seen: frozenset[str], budget: _Budget, current: str | None = None
) -> RenderResult:
    if len(text) > MAX_RENDER_CHARS:
        return RenderResult(html=LIMIT_NOTICE, toc=())
    env: dict[str, Any] = {"ctx": ctx, "depth": depth, "seen": seen, "budget": budget, "current": current}
    tokens = _PARSER.parse(text, env)
    toc = _assign_heading_ids(tokens, enabled=depth == 0)
    raw = _PARSER.renderer.render(tokens, _PARSER.options, env)
    if len(raw) > MAX_OUTPUT_CHARS:
        return RenderResult(html=LIMIT_NOTICE, toc=())
    return RenderResult(html=sanitize(_CALLOUT.sub(_callout_sub, raw)), toc=toc)


def render_markdown(
    text: str, ctx: RenderContext, *, current_path: str | None = None
) -> RenderResult:
    seen = frozenset({current_path}) if current_path else frozenset()
    return _render(text, ctx, depth=0, seen=seen, budget=_Budget(ctx.max_embeds), current=current_path)
