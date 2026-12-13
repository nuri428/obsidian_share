"""Standard Markdown links and images as the RENDERER sees them.

The index (backlinks, graph, lint, ``move_note``) must agree with what the website turns into links, so
the parser reads the same token stream instead of guessing with a regular expression: wrapped link text,
nested brackets, an image inside a link, reference-style links (``[text][label]`` + ``[label]: dest``),
parenthesised titles, code (fenced, indented, inline) are all handled by the Markdown parser itself.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from markdown_it import MarkdownIt
from mdit_py_plugins.dollarmath import dollarmath_plugin
from mdit_py_plugins.footnote import footnote_plugin


@dataclass(frozen=True)
class RawLink:
    href: str
    text: str
    image: bool


@lru_cache(maxsize=1)
def _parser() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False})
    md.enable(["table", "strikethrough"])
    return md.use(footnote_plugin).use(dollarmath_plugin)


def _attr(token: object, name: str) -> str | None:
    value = token.attrGet(name)  # type: ignore[attr-defined]
    return value if isinstance(value, str) else None


def extract_markdown_links(body: str) -> list[RawLink]:
    """Every ``[text](dest)``/``![alt](dest)`` (and reference-style equivalent) in ``body``, in document order.
    Raises on a parser failure: the caller decides how to degrade."""
    found: list[RawLink] = []
    for block in _parser().parse(body):
        if block.type != "inline" or not block.children:
            continue
        open_links: list[tuple[str, list[str]]] = []  # (href, text pieces) of the links being read
        for child in block.children:
            if child.type == "link_open":
                open_links.append((_attr(child, "href") or "", []))
            elif child.type == "link_close":
                if open_links:
                    href, pieces = open_links.pop()
                    if href:
                        found.append(RawLink(href, "".join(pieces).strip(), image=False))
            elif child.type == "image":
                src = _attr(child, "src")
                if src:
                    found.append(RawLink(src, child.content.strip(), image=True))
                for _href, pieces in open_links:
                    pieces.append(child.content)
            elif child.type in ("text", "code_inline"):
                for _href, pieces in open_links:
                    pieces.append(child.content)
            elif child.type in ("softbreak", "hardbreak"):
                for _href, pieces in open_links:
                    pieces.append(" ")
    return found
