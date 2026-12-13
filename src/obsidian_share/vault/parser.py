"""Obsidian note parsing: frontmatter, wikilinks, embeds and tags.

One parser feeds the renderer, the link graph and the visibility rules so they can
never disagree about what a note contains.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import yaml

from obsidian_share.vault.links import MD_LINK, parse_target
from obsidian_share.vault.mdextract import MarkdownRead, RawLink, code_block_lines, read_markdown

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
MAX_FRONTMATTER_BYTES = 16 * 1024  # a note's metadata block (real ones are a few hundred bytes); the note may be 2 MB
MAX_YAML_DEPTH = 64  # nesting of [ and { : the pure-Python YAML loader is quadratic in depth
_FRONTMATTER_OPENER = re.compile(r"\A---[ \t]*\r?\n")
_FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.DOTALL | re.MULTILINE)
_JSON_CLOSER = re.compile(r"^\}[ \t]*$", re.MULTILINE)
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
    relative: bool = False  # a standard [text](path.md) link: ``target`` is a path, not a name (vault/links.py)


@dataclass(frozen=True)
class ParsedNote:
    # YAML keys are not always strings (``1:``, ``true:``, ``~:``): callers must not assume they are
    frontmatter: dict[Any, Any]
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
    # What the rendered page shows as text (see mdextract): the body of PUBLIC search and its snippets.
    public_text: str = ""
    # Visible text of the first level-1 heading as the page renders it ("" when there is none); None when the
    # note was too large for the Markdown parser (then the title is read from the raw heading line).
    h1_text: str | None = None

    def title(self, fallback: str) -> str:
        fm_title = self.frontmatter.get("title")
        if isinstance(fm_title, str) and fm_title.strip():
            return fm_title.strip()
        if self.h1_text is not None:
            return self.h1_text or fallback
        return fallback  # too big for the Markdown parser: a title guessed from raw text could print a private destination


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
    tag = unicodedata.normalize("NFC", tag)  # an NFD-typed #비공개 must equal the configured NFC tag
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


def _too_nested(raw: str) -> bool:
    depth = 0
    for char in raw:
        if char in "[{":
            depth += 1
            if depth > MAX_YAML_DEPTH:
                return True
        elif char in "]}" and depth:
            depth -= 1
    return False


def _load_frontmatter(text: str) -> tuple[dict[Any, Any], str, bool]:
    """(metadata, body, ok). ``ok`` is False when a frontmatter block is present but unusable."""
    # Blank lines before the opening fence are tolerated (the previous parser did, and refusing them
    # would silently drop a ``publish: false`` written under a stray empty line).
    start = text.lstrip()
    if start.startswith("{") and start.split("\n", 1)[0].strip() == "{" and _JSON_CLOSER.search(start):
        return {}, text, False  # JSON front matter: the previous parser read it, we do not: unreadable => private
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
    if len(raw) > MAX_FRONTMATTER_BYTES or _too_nested(raw):
        return {}, body, False
    if any(_FENCE_LIKE.fullmatch(line) for line in raw.splitlines()):
        return {}, body, False  # the previous parser closed the block at such a line: ambiguous => private
    try:
        data = yaml.load(raw, Loader=_FrontmatterLoader)
    except Exception:  # noqa: BLE001 - PyYAML raises IndexError/KeyError/... on exotic tags: unreadable, not fatal
        return {}, body, False
    if data is None:
        return {}, body, True
    if not isinstance(data, dict):
        return {}, body, False
    return data, body, True


_COMMENT_SPLIT = re.compile(r"(```.*?```|~~~.*?~~~|`[^`\n]*`)", re.DOTALL)
_INLINE_CODE_ONLY = re.compile(r"(`[^`\n]*`)")


def _remove_delimited(text: str, opener: str, closer: str) -> tuple[str, str]:
    """(text without every ``opener ... closer`` span, the removed spans). Plain ``str.find`` in ONE
    forward pass: an opener with no closer ends the scan (a regex retries from every later opener:
    quadratic on ``<!--<!--<!--...``)."""
    kept: list[str] = []
    removed: list[str] = []
    cursor = 0
    while True:
        start = text.find(opener, cursor)
        if start < 0:
            break
        end = text.find(closer, start + len(opener))
        if end < 0:
            break
        kept.append(text[cursor:start])
        removed.append(text[start : end + len(closer)])
        cursor = end + len(closer)
    kept.append(text[cursor:])
    return "".join(kept), "\n".join(removed)


def _strip_plain(text: str) -> tuple[str, str]:
    without_percent, gone_a = _remove_delimited(text, "%%", "%%")
    without_html, gone_b = _remove_delimited(without_percent, "<!--", "-->")
    return without_html, gone_a + "\n" + gone_b


def _strip_comments(text: str) -> tuple[str, str]:
    """Remove ``%%obsidian%%`` and ``<!-- html -->`` comments outside code (what the page shows) and return
    them too: they are the author's private margin notes and must not reach the page, the search index
    or snippets, yet a private marker inside one must keep counting."""
    if "%%" not in text and "<!--" not in text:
        return text, ""
    blocks = None if _too_big_for_the_parser(text) else code_block_lines(text)
    if blocks is not None:
        return _strip_comments_outside_code(text, blocks)
    parts = _COMMENT_SPLIT.split(text)
    removed: list[str] = []
    for index in range(0, len(parts), 2):
        parts[index], gone = _strip_plain(parts[index])
        removed.append(gone)
    return "".join(parts), "\n".join(removed)


def _strip_comments_outside_code(text: str, blocks: list[tuple[int, int]]) -> tuple[str, str]:
    """Remove ``%% ... %%`` and ``<!-- ... -->`` comments. Code blocks (as the renderer finds them) and inline
    code spans cannot OPEN a comment, but a comment opened in prose runs on to its closer wherever that is,
    also through an indented block: ``%%`` + blank line + four-space text + ``%%`` is one comment."""
    starts = [0]
    for line in text.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    spans = sorted([(starts[min(s, len(starts) - 1)], starts[min(e, len(starts) - 1)]) for s, e in blocks] + [m.span() for m in _INLINE_CODE_ONLY.finditer(text)])
    merged: list[list[int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    begins = [m[0] for m in merged]

    def next_opener(opener: str, at: int) -> int:
        pos = text.find(opener, at)
        while pos >= 0:
            index = bisect_right(begins, pos) - 1
            if index < 0 or pos >= merged[index][1]:
                return pos
            pos = text.find(opener, merged[index][1])
        return -1

    kinds = {"%%": "%%", "<!--": "-->"}
    ahead = {opener: next_opener(opener, 0) for opener in kinds}
    kept: list[str] = []
    removed: list[str] = []
    cursor = 0
    while True:
        live = {o: p for o, p in ahead.items() if p >= 0}
        if not live:
            break
        opener = min(live, key=lambda o: live[o])
        start = live[opener]
        end = text.find(kinds[opener], start + len(opener))
        if end < 0:
            ahead[opener] = -1  # an opener with no closer ends the scan for that kind
            continue
        end += len(kinds[opener])
        kept.append(text[cursor:start])
        removed.append(text[start:end])
        cursor = end
        for each in kinds:
            if ahead[each] >= 0 and ahead[each] < cursor:
                ahead[each] = next_opener(each, cursor)
    kept.append(text[cursor:])
    return "".join(kept), "\n".join(removed)


# The Markdown parser is the reference for what is a link, but its inline rules are quadratic on adversarial
# input ("[[[[..." takes seconds), and indexing runs under the index write lock. Past these sizes the bounded
# regular expression (linear, covers the common forms) reads the note instead.
_log = logging.getLogger(__name__)
MAX_TOKEN_PARSE_CHARS = 300_000
MAX_TOKEN_PARSE_BRACKETS = 20_000


def _too_big_for_the_parser(text: str) -> bool:
    return len(text) > MAX_TOKEN_PARSE_CHARS or text.count("[") > MAX_TOKEN_PARSE_BRACKETS


def _read_markdown(body: str) -> MarkdownRead | None:
    """What the renderer sees in ``body``, or None past the size limits or if the parser fails: the links then
    come from the bounded regex, the visible text is EMPTY (public search matches such a note by title, path and
    tags only: failing closed beats guessing what the page renders away) and tags from the regex reading."""
    if not _too_big_for_the_parser(body):
        try:
            return read_markdown(body)
        except Exception:  # noqa: BLE001 - a parser failure must never stop a note from being indexed
            _log.warning("markdown reading failed; using the regex fallback", exc_info=True)
    return None


def markdown_wikilinks(text: str) -> list[tuple[str, str | None, str | None, bool]] | None:
    """Every ``[[wikilink]]`` and ``![[embed]]`` as ``(target, heading, alias, embed)`` in document order, read as the
    renderer reads the note; None when the note is too big for the parser. ``move_note`` uses it to prove edits."""
    _frontmatter, raw_body, _readable = _load_frontmatter(text.removeprefix("\ufeff"))
    body, _removed = _strip_comments(raw_body)
    read = _read_markdown(body)
    return None if read is None else [(ref.target, ref.heading, ref.alias, ref.embed) for ref in read.wikilinks]


def tag_is_recognised(tag: str) -> bool:
    """Can ``#tag`` be written in a note body and be found again? A configured private tag that cannot (``2026``:
    numbers only; one nested deeper or longer than the limits) would silently protect nothing."""
    return bool(_TAG.fullmatch("#" + tag)) and bool(_expand_nested(tag))


def markdown_hrefs(text: str) -> list[tuple[str, bool]] | None:
    """Every link and image destination (``(href, is_image)``) in document order, read exactly as the renderer
    reads the note (front matter and comments removed first); None when the note is too big for the parser.
    ``move_note`` uses it to PROVE that an edit changed a link and nothing else."""
    _frontmatter, raw_body, _readable = _load_frontmatter(text.removeprefix("\ufeff"))
    body, _removed = _strip_comments(raw_body)
    read = _read_markdown(body)
    return None if read is None else [(link.href, link.image) for link in read.links]


def _fallback_links(body: str) -> list[RawLink]:
    return [
        RawLink(m.group(3), re.sub(r"\s+", " ", m.group(2)).strip(), image=False)  # no images: they would publish files
        for m in MD_LINK.finditer(_strip_code(body))
    ]


def _wikilink_target(raw: str, *, has_alias: bool) -> str:
    """The target of a wikilink. In a table cell the pipe is written ``\\|``: ``[[t\\|alias]]`` means target ``t``."""
    text = raw.strip()
    if has_alias and text.endswith("\\"):
        text = text[:-1].rstrip()
    return text


def _extract_links(scannable: str, read: MarkdownRead | None, raw_links: list[RawLink]) -> tuple[WikiLink, ...]:
    if read is not None:
        links = [
            WikiLink(
                target=_wikilink_target(ref.target, has_alias=ref.alias is not None),
                alias=ref.alias or None, heading=ref.heading, embed=ref.embed,
            )
            for ref in read.wikilinks
        ]
    else:
        # No authoritative reading (too big for the parser, or it failed): the regex still gives backlinks and
        # graph edges, but an embed found this way must never publish an attachment (it may sit in a code sample)
        links = [
            WikiLink(
                target=_wikilink_target(m.group(2), has_alias=m.group(4) is not None),
                alias=(m.group(4) or "").strip() or None,
                heading=(m.group(3) or "").strip() or None,
                embed=False,
            )
            for m in _WIKILINK.finditer(scannable)
        ]
    for raw in raw_links:
        target = parse_target(raw.href)
        if target is None:
            continue
        if not raw.image and not target.path.lower().endswith(".md"):
            continue  # a link to a PDF, a zip...: not a note
        links.append(WikiLink(target=target.path, alias=raw.text or None, heading=target.fragment, embed=raw.image, relative=True))
    return tuple(links)


_HEADING_MARK = re.compile(r"^\s{0,3}#{1,6}\s")
_HIDDEN_DEST = re.compile(r"\]\([^)\n]{0,1000}\)")  # ](dest "title"): never on the page
_WIKI_SHOWN = re.compile(r"\[\[([^\[\]|\n]{0,300})(?:\|([^\[\]\n]{0,300}))?\]\]")  # [[target#heading|alias]]
_LOOSE_SPLIT = re.compile(r"[,;\s]+")
_LOOSE_STRIP = "#[](){}'\"`.:;"


def _frontmatter_values(fm: dict[Any, Any], *names: str) -> list[Any]:
    """Values of the frontmatter keys ``names``, matched case-insensitively (``Tags:`` and ``TAGS:`` are tags)."""
    return [value for key, value in fm.items() if isinstance(key, str) and key.lower() in names]


def _visible_for_tags(text: str) -> str:
    """``text`` as the page shows it for the purpose of finding tags: link destinations and the target and
    heading part of a wikilink are not on the page, so a ``#word`` inside them is not a tag of the note."""
    text = _HIDDEN_DEST.sub("]", text)
    return _WIKI_SHOWN.sub(lambda m: m.group(2) if m.group(2) is not None else m.group(1).split("#", 1)[0], text)


def _extract_tags(body: str, fm: dict[Any, Any]) -> frozenset[str]:
    tags: set[str] = set()
    # composed form first: a combining mark (café written NFD, a Japanese dakuten) is not a word character
    for line in unicodedata.normalize("NFC", body).splitlines():
        for match in _TAG.finditer(_URL.sub("", _HEADING_MARK.sub("", line, count=1))):
            tags |= _expand_nested(match.group(1))
    for value in _frontmatter_values(fm, "tags", "tag"):
        for raw in _as_list(value):
            tags |= _expand_nested(raw.lstrip("#"))
    return frozenset(tags)


def _loose_tags(fm: dict[Any, Any]) -> frozenset[str]:
    """Every word a ``tags:`` value could be read as (``private internal``, ``'#private #x'``,
    ``[[private]]``, ``'a, private'``). Counts for PRIVATE signals only, like tags found in comments: an
    unrecognised shape must never publish a note, but must still be able to hide one."""
    found: set[str] = set()

    def walk(value: Any, depth: int) -> None:
        if depth > 4:
            return
        if isinstance(value, str):
            for token in _LOOSE_SPLIT.split(value[:2000]):
                if token := token.strip(_LOOSE_STRIP):
                    found.update(_expand_nested(token))
        elif isinstance(value, (list, tuple)):
            for item in value[:200]:
                walk(item, depth + 1)
        elif isinstance(value, dict):  # ``tags: {private: true}``, ``- name: private``: any word in it may be the tag
            for key, item in list(value.items())[:200]:
                walk(key, depth + 1)
                walk(item, depth + 1)

    for value in _frontmatter_values(fm, "tags", "tag"):
        walk(value, 0)
    return frozenset(found)


def parse_note(text: str) -> ParsedNote:
    fm, raw_body, ok = _load_frontmatter(text)
    body, removed_a = _strip_comments(raw_body)
    scannable = _strip_code(body)
    read = _read_markdown(body)
    raw_links = read.links if read is not None else _fallback_links(body)
    visible_text = read.text if read is not None else ""
    h1_text = read.h1 if read is not None else None
    # Tags come from what the RENDERER shows outside code (so a `#private` the page prints is a tag, and one in
    # a code sample is not); parts it does not show can only hide a page. Past the parser's limits: the regexes.
    # Without the parser nothing in the body may grant publication (a #public in a code sample would): only the
    # front matter can. Whatever the regex reads still counts, as a reason to HIDE the note.
    tag_source = read.tag_text if read is not None else ""
    # (without the parser, the label of a [[link|#tag]] is read by regex as well: a URL in the target would otherwise
    # swallow it, and a private marker the page shows must still hide the note)
    hidden_source = (read.hidden_text + "\n" if read is not None else "") + scannable + "\n" + _visible_for_tags(scannable)
    joined_source = read.tag_text_joined if read is not None else ""
    tags = _extract_tags(tag_source, fm)
    comment_only: frozenset[str] = frozenset()
    if "%%" in raw_body or "<!--" in raw_body:
        # Comments and code fences interleave ambiguously (an unclosed fence, a stray backtick). Read the
        # note both ways: a PUBLIC signal must be visible in every reading, a PRIVATE one in any reading.
        naive, removed_b = _strip_plain(raw_body)
        other = _extract_tags(_strip_code(naive), fm)
        everything = (
            tags | other | _extract_tags(_strip_code(raw_body), {})
            | _extract_tags(removed_a, {}) | _extract_tags(removed_b, {})
        )
        tags = tags & other
        comment_only = frozenset(everything - tags)
    # tags only in parts of the text the page does not show (link titles, wikilink targets), and every
    # looser reading of the frontmatter tags: private-only signals
    comment_only = frozenset(
        (comment_only | _extract_tags(hidden_source, {}) | _extract_tags(joined_source, {}) | _loose_tags(fm)) - tags
    )
    return ParsedNote(
        frontmatter=fm,
        body=body,
        bad_frontmatter=not ok,
        comment_tags=frozenset(comment_only),
        links=_extract_links(scannable, read, raw_links),
        public_text=visible_text,
        h1_text=h1_text,
        tags=tags,
        aliases=tuple(_as_list(fm.get("aliases")) + _as_list(fm.get("alias"))),
    )
