"""Obsidian note parsing: frontmatter, wikilinks, embeds and tags.

One parser feeds the renderer, the link graph and the visibility rules so they can
never disagree about what a note contains.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import frontmatter
import yaml

_FENCE_OPEN = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_WIKILINK = re.compile(r"(!?)\[\[([^\[\]|#]+)(?:#([^\[\]|]*))?(?:\|([^\[\]]*))?\]\]")
# A tag must contain at least one non-digit word char (so "#123" is not a tag). The lookahead
# keeps matching linear; the (?<!\w) guards stop a regex engine retrying inside long runs.
_TAG = re.compile(r"(?<![\w/#&])#((?=[\w/-]*[^\W\d])[\w/-]+)", re.UNICODE)
_URL = re.compile(r"(?<!\w)\w+://\S+")
# One non-backtracking pattern per line; closing #s and spaces are trimmed in Python (heading_title).
# The earlier ``(.+?)[ \t]*#*[ \t]*$`` was polynomial: one 20 KB line froze the whole process.
_H1 = re.compile(r"^#[ \t]+([^\r\n]+)", re.MULTILINE)
MAX_TAG_LENGTH = 100  # a nested tag a/b/c/... is expanded into every prefix: unbounded length is quadratic
MAX_TAG_DEPTH = 8


def heading_title(raw: str) -> str:
    """Heading text without the optional closing #s (CommonMark: they must follow a space)."""
    text = raw.rstrip(" \t")
    bare = text.rstrip("#")
    if bare != text and (not bare or bare[-1] in " \t"):
        text = bare.rstrip(" \t")
    return text.strip()


@dataclass(frozen=True)
class WikiLink:
    target: str
    alias: str | None = None
    heading: str | None = None
    embed: bool = False


@dataclass(frozen=True)
class ParsedNote:
    frontmatter: dict[str, Any]
    body: str
    links: tuple[WikiLink, ...] = ()
    tags: frozenset[str] = frozenset()
    aliases: tuple[str, ...] = ()

    def title(self, fallback: str) -> str:
        fm_title = self.frontmatter.get("title")
        if isinstance(fm_title, str) and fm_title.strip():
            return fm_title.strip()
        match = _H1.search(_strip_code(self.body))
        return (heading_title(match.group(1)) or fallback) if match else fallback


def _fenced_lines_removed(text: str) -> str:
    """Blank out fenced code blocks following CommonMark: the closing fence must use the same
    character, be at least as long as the opener and carry no info string. An unclosed fence
    runs to the end of the document. Single pass, so cost is linear in the input."""
    out: list[str] = []
    marker: str | None = None
    for line in text.splitlines():
        if marker is None:
            opened = _FENCE_OPEN.match(line)
            if opened:
                marker = opened.group(1)
                out.append("")
            else:
                out.append(line)
            continue
        stripped = line.strip()
        if stripped and set(stripped) == {marker[0]} and len(stripped) >= len(marker):
            marker = None
        out.append("")
    return "\n".join(out)


def _strip_code(text: str) -> str:
    return _INLINE_CODE.sub("", _fenced_lines_removed(text))


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _expand_nested(tag: str) -> set[str]:
    parts = tag.split("/")
    if len(tag) > MAX_TAG_LENGTH or len(parts) > MAX_TAG_DEPTH:
        return set()  # not a real tag: ignoring it keeps expansion linear
    return {"/".join(parts[: i + 1]) for i in range(len(parts))}


def _load_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    try:
        post = frontmatter.loads(text)
        return dict(post.metadata), post.content
    except (yaml.YAMLError, ValueError):
        stripped = re.sub(r"\A---\n.*?\n---\n?", "", text, count=1, flags=re.DOTALL)
        return {}, stripped


def _extract_links(body: str) -> tuple[WikiLink, ...]:
    return tuple(
        WikiLink(
            target=m.group(2).strip(),
            alias=(m.group(4) or "").strip() or None,
            heading=(m.group(3) or "").strip() or None,
            embed=m.group(1) == "!",
        )
        for m in _WIKILINK.finditer(body)
    )


def _extract_tags(body: str, fm: dict[str, Any]) -> frozenset[str]:
    tags: set[str] = set()
    for line in body.splitlines():
        if re.match(r"^\s{0,3}#{1,6}\s", line):
            continue
        for match in _TAG.finditer(_URL.sub("", line)):
            tags |= _expand_nested(match.group(1))
    for raw in _as_list(fm.get("tags")) + _as_list(fm.get("tag")):
        tags |= _expand_nested(raw.lstrip("#"))
    return frozenset(tags)


def parse_note(text: str) -> ParsedNote:
    fm, body = _load_frontmatter(text)
    scannable = _strip_code(body)
    return ParsedNote(
        frontmatter=fm,
        body=body,
        links=_extract_links(scannable),
        tags=_extract_tags(scannable, fm),
        aliases=tuple(_as_list(fm.get("aliases")) + _as_list(fm.get("alias"))),
    )
