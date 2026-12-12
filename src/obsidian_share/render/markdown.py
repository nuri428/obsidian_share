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
from typing import Any
from urllib.parse import quote

import nh3
from markdown_it import MarkdownIt
from markdown_it.token import Token
from mdit_py_plugins.dollarmath import dollarmath_plugin
from mdit_py_plugins.footnote import footnote_plugin
from mdit_py_plugins.tasklists import tasklists_plugin
from pygments import highlight as pygments_highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name
from pygments.util import ClassNotFound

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


# ---- wikilinks / embeds ----------------------------------------------------------------
_INLINE_LINK = re.compile(r"(!?)\[\[([^\[\]|#]+)(?:#([^\[\]|]*))?(?:\|([^\[\]]*))?\]\]")
_BLOCK_EMBED = re.compile(r"^!\[\[([^\[\]|#]+)(?:#([^\[\]|]*))?(?:\|[^\[\]]*)?\]\]\s*$")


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
    state.pos = match.end()
    return True


def _embed_html(target: str, env: dict[str, Any]) -> str:
    ctx: RenderContext = env["ctx"]
    path = ctx.resolve_note(target)
    placeholder = f'<p class="embed-missing">{html.escape(target)}</p>'
    budget: _Budget = env["budget"]
    if (
        not _visible(ctx, path)
        or env["depth"] >= ctx.max_embed_depth
        or path in env["seen"]
        or budget.remaining <= 0
        or (text := ctx.read_note(path)) is None
    ):
        return placeholder
    budget.remaining -= 1
    inner = _render(
        text, ctx, depth=env["depth"] + 1, seen=env["seen"] | {path}, budget=budget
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
        token.content = _embed_html(match.group(1).strip(), state.env)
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


def _highlight(code: str, lang: str, _attrs: str) -> str:
    try:
        lexer = get_lexer_by_name(lang)
    except ClassNotFound:
        return ""
    return pygments_highlight(code, lexer, HtmlFormatter(nowrap=True))


def _inline_text(token: Token) -> str:
    parts = [c.content for c in token.children or [] if c.type in {"text", "code_inline"}]
    return "".join(parts) or token.content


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
    md = MarkdownIt("commonmark", {"html": False, "highlight": _highlight})
    md.enable(["table", "strikethrough"])
    md.use(footnote_plugin).use(tasklists_plugin).use(dollarmath_plugin)
    md.inline.ruler.before("link", "wikilink", _wikilink_rule)
    md.block.ruler.before("paragraph", "note_embed", _note_embed_rule, {"alt": ["paragraph"]})

    default_fence = md.renderer.rules["fence"]

    def fence(tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        info = tokens[idx].info.strip().split(" ")[0]
        if info == "mermaid":
            return f'<pre class="mermaid">{html.escape(tokens[idx].content)}</pre>\n'
        return default_fence(tokens, idx, options, env)

    md.renderer.rules["fence"] = fence
    return md


_PARSER = _build_parser()


def _render(
    text: str, ctx: RenderContext, *, depth: int, seen: frozenset[str], budget: _Budget
) -> RenderResult:
    env: dict[str, Any] = {"ctx": ctx, "depth": depth, "seen": seen, "budget": budget}
    tokens = _PARSER.parse(text, env)
    toc = _assign_heading_ids(tokens, enabled=depth == 0)
    raw = _PARSER.renderer.render(tokens, _PARSER.options, env)
    return RenderResult(html=sanitize(_CALLOUT.sub(_callout_sub, raw)), toc=toc)


def render_markdown(
    text: str, ctx: RenderContext, *, current_path: str | None = None
) -> RenderResult:
    seen = frozenset({current_path}) if current_path else frozenset()
    return _render(text, ctx, depth=0, seen=seen, budget=_Budget(ctx.max_embeds))
