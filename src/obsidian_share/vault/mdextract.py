"""What the RENDERER sees in a note: its standard links and its visible text.

The index (backlinks, graph, lint, ``move_note``) and the PUBLIC search must agree with what the website
shows, so both are read from the same token stream the renderer is built on instead of guessed with regular
expressions: wrapped link text, nested brackets, an image inside a link, reference-style links
(``[text][label]`` + ``[label]: dest``), parenthesised titles, code (fenced, indented, inline), footnotes and
tables are all the Markdown parser's business. ``[[wikilinks]]`` are consumed first, exactly as in the
renderer, so ``[[a]](x.md)`` is a wikilink followed by plain text, not a link to ``x.md``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from markdown_it import MarkdownIt
from mdit_py_plugins.dollarmath import dollarmath_plugin
from mdit_py_plugins.footnote import footnote_plugin

# Same grammar as render.markdown._INLINE_LINK: what is a wikilink must be decided identically.
_WIKILINK = re.compile(r"(!?)\[\[([^\[\]|#]+)(?:#([^\[\]|]*))?(?:\|([^\[\]]*))?\]\]")


@dataclass(frozen=True)
class RawLink:
    href: str
    text: str
    image: bool


@dataclass(frozen=True)
class MarkdownRead:
    links: list[RawLink]
    # The text an anonymous reader can read: link destinations, reference definitions and the targets of
    # wikilinks are not in it (a page renders them away), so public search must not match or quote them.
    text: str


def _wikilink_rule(state: Any, silent: bool) -> bool:
    if state.src[state.pos] not in "![":
        return False
    match = _WIKILINK.match(state.src, state.pos)
    if match is None:
        return False
    if not silent:
        token = state.push("wikilink", "", 0)
        token.content = (match.group(4) or "").strip() or match.group(2).strip()  # the label the page shows
    state.pos = match.end()
    return True


@lru_cache(maxsize=1)
def _parser() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False})
    md.enable(["table", "strikethrough"])
    md.use(footnote_plugin).use(dollarmath_plugin)
    md.inline.ruler.before("link", "wikilink", _wikilink_rule)
    return md


def _attr(token: object, name: str) -> str | None:
    value = token.attrGet(name)  # type: ignore[attr-defined]
    return value if isinstance(value, str) else None


def read_markdown(body: str) -> MarkdownRead:
    """Links and visible text of ``body`` in document order. Raises on a parser failure: the caller
    decides how to degrade."""
    found: list[RawLink] = []
    visible: list[str] = []
    for block in _parser().parse(body):
        if block.type in ("fence", "code_block", "math_block"):
            visible.append(block.content)
            continue
        if block.type != "inline" or not block.children:
            continue
        open_links: list[tuple[str, list[str]]] = []  # (href, text pieces) of the links being read
        line: list[str] = []

        def add(piece: str, _open: list[tuple[str, list[str]]] = open_links, _line: list[str] = line) -> None:
            _line.append(piece)
            for _href, pieces in _open:
                pieces.append(piece)

        for child in block.children:
            kind = child.type
            if kind == "link_open":
                open_links.append((_attr(child, "href") or "", []))
            elif kind == "link_close":
                if open_links:
                    href, pieces = open_links.pop()
                    if href:
                        found.append(RawLink(href, "".join(pieces).strip(), image=False))
            elif kind == "image":
                src = _attr(child, "src")
                if src:
                    found.append(RawLink(src, child.content.strip(), image=True))
                add(child.content)
            elif kind in ("text", "code_inline", "wikilink", "math_inline"):
                add(child.content)
            elif kind in ("softbreak", "hardbreak"):
                add(" ")
        visible.append("".join(line))
    return MarkdownRead(found, "\n".join(visible))


def extract_markdown_links(body: str) -> list[RawLink]:
    return read_markdown(body).links
