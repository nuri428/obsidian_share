"""Obsidian note parsing: frontmatter, wikilinks, embeds and tags.

One parser feeds the renderer, the link graph and the visibility rules so they can
never disagree about what a note contains.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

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
MAX_FRONTMATTER_BYTES = 64 * 1024  # a note's metadata block; the note itself may be 2 MB
_FRONTMATTER_OPENER = re.compile(r"\A---[ \t]*\r?\n")
_FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.DOTALL | re.MULTILINE)
_FENCE_LIKE = re.compile(r"-{3,}\s*\Z")  # any line of 3+ dashes: the old parser treated all of them as fences
_SCALARS = (str, int, float, date, datetime)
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
    # True when a frontmatter block exists but could not be read faithfully (YAML error, unterminated,
    # too large, not a mapping, aliases). Visibility then FAILS CLOSED: the unreadable block may be
    # exactly where ``publish: false`` or ``tags: [private]`` was written.
    bad_frontmatter: bool = False
    # Tags that appear ONLY inside comments. They never reach the page, but a private marker an author
    # left in a comment must still veto publication (visibility counts these for private tags only).
    comment_tags: frozenset[str] = frozenset()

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


def scalar_text(value: Any) -> str | None:
    """Text of a plain scalar, else None: containers are never stringified (``str()`` of a nested
    structure is unbounded work and meaningless as a title, tag or author)."""
    if isinstance(value, _SCALARS):
        return str(value).strip() or None
    return None


def _as_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        return [text for item in value if (text := scalar_text(item))]
    return []


def _expand_nested(tag: str) -> set[str]:
    parts = tag.split("/")
    if len(tag) > MAX_TAG_LENGTH or len(parts) > MAX_TAG_DEPTH:
        return set()  # not a real tag: ignoring it keeps expansion linear
    return {"/".join(parts[: i + 1]) for i in range(len(parts))}


class _FrontmatterLoader(yaml.SafeLoader):
    """SafeLoader for untrusted metadata: no aliases (billion-laughs) and no sexagesimal numbers
    (``1:1:1:...`` is parsed in quadratic time and ``12:30`` should stay text anyway)."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.events.AliasEvent):
            raise yaml.constructor.ConstructorError(
                None, None, "aliases are not allowed in note metadata", self.peek_event().start_mark
            )
        return super().compose_node(parent, index)


_SEXAGESIMAL = re.compile(r"\|[^|\n]*?\(\?::\[0-5\]\?\[0-9\]\)\+(?:\\\.\[0-9_\]\*)?")


def _without_sexagesimal(rx: re.Pattern[str]) -> re.Pattern[str]:
    """The int/float resolvers minus their ``1:30:45`` alternative (everything else keeps working)."""
    cleaned = _SEXAGESIMAL.sub("", rx.pattern)
    if ":[0-5]?[0-9]" in cleaned:  # PyYAML changed shape: fall back to no resolver at all rather than a slow one
        raise RuntimeError("unexpected PyYAML number pattern")
    return re.compile(cleaned, rx.flags)


def _safe_resolvers() -> dict[str, list[tuple[str, re.Pattern[str]]]]:
    out: dict[str, list[tuple[str, re.Pattern[str]]]] = {}
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items():
        kept = []
        for tag, rx in resolvers:
            if ":[0-5]?[0-9]" in rx.pattern:
                rx = _without_sexagesimal(rx)
            kept.append((tag, rx))
        out[first] = kept
    return out


_FrontmatterLoader.yaml_implicit_resolvers = _safe_resolvers()


def _load_frontmatter(text: str) -> tuple[dict[str, Any], str, bool]:
    """(metadata, body, ok). ``ok`` is False when a frontmatter block is present but unusable."""
    # Blank lines before the opening fence are tolerated (the previous parser did, and refusing them
    # would silently drop a ``publish: false`` written under a stray empty line).
    start = text.lstrip()
    if not start.startswith("---"):
        return {}, text, True
    match = _FRONTMATTER.match(start)
    if match is None:
        # Something that LOOKS like an opener (``----``, ``---`` + a Unicode space, no closer) but is not one
        # we read: unreadable, therefore private. Only text that merely starts with dashes is plain body.
        first_line = start.split("\n", 1)[0]
        return {}, text, _FENCE_LIKE.fullmatch(first_line) is None
    body = start[match.end() :]
    raw = match.group(1)
    if len(raw) > MAX_FRONTMATTER_BYTES:
        return {}, body, False
    try:
        data = yaml.load(raw, Loader=_FrontmatterLoader)
    except (yaml.YAMLError, RecursionError, ValueError):
        return {}, body, False
    if data is None:
        return {}, body, True
    if not isinstance(data, dict):
        return {}, body, False
    return data, body, True


_COMMENT_SPLIT = re.compile(r"(```.*?```|~~~.*?~~~|`[^`\n]*`)", re.DOTALL)


def _remove_delimited(text: str, opener: str, closer: str) -> str:
    """Drop every ``opener ... closer`` span. Plain ``str.find`` in ONE forward pass: an opener with no
    closer ends the scan (a regex retries from every later opener: quadratic on ``<!--<!--<!--...``)."""
    out: list[str] = []
    cursor = 0
    while True:
        start = text.find(opener, cursor)
        if start < 0:
            break
        end = text.find(closer, start + len(opener))
        if end < 0:
            break
        out.append(text[cursor:start])
        cursor = end + len(closer)
    out.append(text[cursor:])
    return "".join(out)


def _strip_comments(text: str) -> str:
    """Remove ``%%obsidian%%`` and ``<!-- html -->`` comments (outside code): they are the author's
    private margin notes and must not reach the page, the search index or snippets."""
    if "%%" not in text and "<!--" not in text:
        return text
    parts = _COMMENT_SPLIT.split(text)
    for index in range(0, len(parts), 2):
        parts[index] = _remove_delimited(_remove_delimited(parts[index], "%%", "%%"), "<!--", "-->")
    return "".join(parts)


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
    fm, raw_body, ok = _load_frontmatter(text)
    body = _strip_comments(raw_body)
    scannable = _strip_code(body)
    tags = _extract_tags(scannable, fm)
    comment_only = (
        _extract_tags(_strip_code(raw_body), {}) - tags if body != raw_body else frozenset()
    )
    return ParsedNote(
        frontmatter=fm,
        body=body,
        bad_frontmatter=not ok,
        comment_tags=frozenset(comment_only),
        links=_extract_links(scannable),
        tags=tags,
        aliases=tuple(_as_list(fm.get("aliases")) + _as_list(fm.get("alias"))),
    )
