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


# The renderer's block-level note embed (`![[note]]` alone on a line): same grammar, same image exception.
# It must exist here too: it ends the paragraph before it, which decides what follows is a reference
# definition (hidden) or plain paragraph text (visible). Kept in step with render.markdown by a test.
_BLOCK_EMBED = re.compile(r"^!\[\[([^\[\]|#]+)(?:#([^\[\]|]*))?(?:\|([^\[\]]*))?\]\]\s*$")
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".avif")


@dataclass(frozen=True)
class WikiRef:
    """A ``[[target#heading|alias]]`` (or ``![[...]]``) exactly as the renderer reads it."""

    target: str
    heading: str | None
    alias: str | None
    embed: bool


@dataclass(frozen=True)
class RawLink:
    href: str
    text: str
    image: bool


@dataclass(frozen=True)
class MarkdownRead:
    links: list[RawLink]
    wikilinks: list[WikiRef]  # inline and block ones, in document order; never the ones inside code
    # The text an anonymous reader can read: link destinations, reference definitions and the targets of
    # wikilinks are not in it (a page renders them away), so public search must not match or quote them.
    text: str
    h1: str  # visible text of the first level-1 heading ("" when there is none)
    # Where hashtags are looked for: the text the page shows OUTSIDE code (a ``#word`` in code, in a link
    # destination or title, in a wikilink target, in an unreferenced footnote is not a tag of the page)...
    tag_text: str
    # The same text read as a flowing word ("#pub`x`lic" is "#public"): a reading that may only HIDE a page.
    tag_text_joined: str
    # ...and the parts the page does NOT show (destinations, titles, wikilink targets), whose hashtags can
    # only ever hide a page, never publish one.
    hidden_text: str


def plain_text(children: Any) -> str:
    """The text of inline tokens as a reader sees it: no link destinations, no wikilink targets (only the
    label), no markup. Used for image alt text, heading ids and the table of contents."""
    out: list[str] = []
    for child in children or []:
        kind = child.type
        if kind in ("text", "text_special", "code_inline", "math_inline", "wikilink"):
            out.append(child.content)
        elif kind == "html_inline":
            label = (child.meta or {}).get("label")
            if isinstance(label, str):
                out.append(label)
        elif kind in ("softbreak", "hardbreak"):
            out.append(" ")
        elif kind == "image":
            out.append(plain_text(child.children))
    return "".join(out)


def _wikilink_rule(state: Any, silent: bool) -> bool:
    if state.src[state.pos] not in "![":
        return False
    match = _WIKILINK.match(state.src, state.pos)
    if match is None:
        return False
    if not silent:
        token = state.push("wikilink", "", 0)
        token.content = (match.group(4) or "").strip() or match.group(2).strip()  # the label the page shows
        token.meta = {
            "raw": f"{match.group(2)}#{match.group(3) or ''}",  # target and heading: never shown
            "ref": WikiRef(match.group(2).strip(), (match.group(3) or "").strip() or None, None if match.group(4) is None else match.group(4).strip(), match.group(1) == "!"),
        }
    state.pos = match.end()
    return True


def _note_embed_rule(state: Any, start: int, end: int, silent: bool) -> bool:
    if state.sCount[start] - state.blkIndent >= 4:
        return False
    line = state.getLines(start, start + 1, state.blkIndent, False).strip()
    match = _BLOCK_EMBED.match(line)
    if match is None or match.group(1).strip().lower().endswith(IMAGE_EXTENSIONS):
        return False
    if not silent:
        token = state.push("note_embed", "", 0)
        token.map = [start, start + 1]
        token.meta = {
            "raw": line,
            "ref": WikiRef(match.group(1).strip(), (match.group(2) or "").strip() or None, None if match.group(3) is None else match.group(3).strip(), True),
        }
    state.line = start + 1
    return True


@lru_cache(maxsize=1)
def _parser() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False})
    md.enable(["table", "strikethrough"])
    md.use(footnote_plugin).use(dollarmath_plugin)
    md.inline.ruler.before("link", "wikilink", _wikilink_rule)
    md.block.ruler.before("paragraph", "note_embed", _note_embed_rule, {"alt": ["paragraph"]})
    return md


def _attr(token: object, name: str) -> str | None:
    value = token.attrGet(name)  # type: ignore[attr-defined]
    return value if isinstance(value, str) else None


def read_markdown(body: str) -> MarkdownRead:
    """Links and visible text of ``body`` in document order. Raises on a parser failure: the caller
    decides how to degrade."""
    found: list[RawLink] = []
    wikilinks: list[WikiRef] = []
    visible: list[str] = []
    tag_lines: list[str] = []
    joined_lines: list[str] = []
    hidden: list[str] = []
    h1: str | None = None
    in_h1 = False
    for block in _parser().parse(body):
        if block.type == "heading_open":
            in_h1 = h1 is None and block.tag == "h1"
            continue
        if block.type == "note_embed":  # ![[note]] on a line of its own: a page it embeds, and text the page never shows
            hidden.append(str((block.meta or {}).get("raw", "")))
            wikilinks.append((block.meta or {})["ref"])
            continue
        if block.type in ("fence", "code_block", "math_block", "math_block_label"):
            visible.append(block.content)
            continue
        if block.type != "inline" or not block.children:
            in_h1 = False
            continue
        open_links: list[tuple[str, list[str]]] = []  # (href, text pieces) of the links being read
        line: list[str] = []
        tag_line: list[str] = []
        joined_line: list[str] = []

        def add(piece: str, _open: list[tuple[str, list[str]]] = open_links, _line: list[str] = line) -> None:
            _line.append(piece)
            for _href, pieces in _open:
                pieces.append(piece)

        for child in block.children:
            kind = child.type
            if kind == "link_open":
                open_links.append((_attr(child, "href") or "", []))
                hidden.append(f"{_attr(child, 'href') or ''} {_attr(child, 'title') or ''}")
            elif kind == "link_close":
                if open_links:
                    href, pieces = open_links.pop()
                    if href:
                        found.append(RawLink(href, "".join(pieces).strip(), image=False))
            elif kind == "image":
                alt = plain_text(child.children)  # what the page shows, never the markup of the alt
                hidden.append(alt)  # an alt is not shown with a served image: a private marker in it still hides the page
                src = _attr(child, "src")
                hidden.append(f"{src or ''} {_attr(child, 'title') or ''}")
                if src:
                    found.append(RawLink(src, alt.strip(), image=True))
                add(alt)
            elif kind in ("text", "text_special", "code_inline", "wikilink", "math_inline"):
                add(child.content)
                if kind in ("code_inline", "math_inline"):
                    tag_line.append("\x00")  # a boundary: the words either side are not one word
                elif kind == "wikilink":
                    tag_line.append(f"\x00{child.content}\x00")  # its label is a word of its own, whatever touches it
                    joined_line.append(child.content)
                else:
                    tag_line.append(child.content)
                    joined_line.append(child.content)
                if kind == "wikilink":
                    hidden.append(str((child.meta or {}).get("raw", "")))
                    wikilinks.append((child.meta or {})["ref"])
            elif kind in ("softbreak", "hardbreak"):
                add(" ")
                tag_line.append("\n")
                joined_line.append("\n")
            if kind not in ("text", "text_special", "wikilink", "softbreak", "hardbreak", "code_inline", "math_inline"):
                tag_line.append("\x00")  # emphasis, links, images...: a boundary too
        tag_lines.append("".join(tag_line))
        joined_lines.append("".join(joined_line))
        text = "".join(line)
        visible.append(text)
        if in_h1:
            h1, in_h1 = text.strip(), False
    return MarkdownRead(found, wikilinks, "\n".join(visible), h1 or "", "\n".join(tag_lines), "\n".join(joined_lines), "\n".join(hidden))


def extract_markdown_links(body: str) -> list[RawLink]:
    return read_markdown(body).links


def code_block_lines(text: str) -> list[tuple[int, int]] | None:
    """Line ranges ``[start, end)`` of fenced and indented code BLOCKS as the renderer sees them, or None when
    the text cannot be parsed (the caller then keeps its own reading)."""
    try:
        return [(block.map[0], block.map[1]) for block in _parser().parse(text) if block.type in ("fence", "code_block") and block.map]
    except Exception:  # noqa: BLE001
        return None
