"""Obsidian note parsing: frontmatter, wikilinks, embeds and tags.

One parser feeds the renderer, the link graph and the visibility rules so they can
never disagree about what a note contains.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import frontmatter
import yaml

_FENCE = re.compile(r"^(```|~~~).*?^\1[^\n]*$", re.MULTILINE | re.DOTALL)
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_WIKILINK = re.compile(r"(!?)\[\[([^\[\]|#]+)(?:#([^\[\]|]*))?(?:\|([^\[\]]*))?\]\]")
_TAG = re.compile(r"(?<![\w/#&])#([^\W\d][\w/-]*|\d+[\w/-]*[^\W\d][\w/-]*)", re.UNICODE)
_URL = re.compile(r"\w+://\S+")
_H1 = re.compile(r"^#\s+(.+?)\s*#*\s*$", re.MULTILINE)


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
    aliases: list[str] = field(default_factory=list)

    def title(self, fallback: str) -> str:
        fm_title = self.frontmatter.get("title")
        if isinstance(fm_title, str) and fm_title.strip():
            return fm_title.strip()
        match = _H1.search(_strip_code(self.body))
        return match.group(1) if match else fallback


def _strip_code(text: str) -> str:
    return _INLINE_CODE.sub("", _FENCE.sub("", text))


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
        aliases=_as_list(fm.get("aliases")) + _as_list(fm.get("alias")),
    )
