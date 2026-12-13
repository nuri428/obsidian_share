"""Pure disk-edit helpers behind the MCP write tools.

Everything here runs INSIDE ``VaultRuntime.commit(write=...)``, i.e. under the working-tree
operation lock and the index write lock. Path safety still comes from ``vault.paths`` /
``vault.walk`` (the reviewed code); this module adds fidelity (BOM, CRLF), atomic replacement,
and small text transforms.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from obsidian_share.vault.index import MAX_NOTE_BYTES
from obsidian_share.vault.links import MD_LINK, REF_DEF, candidates, parse_target, relative_href
from obsidian_share.vault.parser import heading_title
from obsidian_share.vault.paths import PathError, resolve_in_vault
from obsidian_share.vault.walk import read_regular_file

BOM = b"\xef\xbb\xbf"


class NoteWriteError(Exception):
    """A refused edit. The message is written for an AI agent: what happened and what to do next."""


@dataclass(frozen=True)
class EditRead:
    data: bytes  # the exact bytes on disk
    sha: str  # sha256 of ``data``: what ``expected_sha`` is compared with
    mtime: float


def sha_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_for_edit(root: Path, rel: str) -> tuple[EditRead, str]:
    """Current disk state of a note: (raw bytes + sha, text normalised to LF without a BOM)."""
    read = read_regular_file(root, rel, max_bytes=MAX_NOTE_BYTES)
    if read is None:
        raise NoteWriteError(f"Note not found: {rel}. Use obsidian_list_notes or obsidian_search_notes to find the right path.")
    if read.oversize:
        raise NoteWriteError(f"Note is too large (over {MAX_NOTE_BYTES} bytes) to edit through MCP.")
    try:
        text = read.data.decode("utf-8")
    except UnicodeDecodeError:
        raise NoteWriteError("Note is not valid UTF-8 and cannot be edited through MCP.") from None
    normalised = text.removeprefix("\ufeff").replace("\r\n", "\n")
    return EditRead(read.data, sha_of(read.data), read.mtime), normalised


def encode_like(original: bytes | None, text: str) -> bytes:
    """Encode ``text`` the way ``original`` was written: keep a BOM, keep the dominant line ending."""
    body = text.lstrip("\ufeff").replace("\r\n", "\n")  # every leading BOM: the index strips exactly one
    bom = b""
    if original is not None:
        bom = BOM if original.startswith(BOM) else b""
        crlf = original.count(b"\r\n")
        if crlf > original.count(b"\n") - crlf:
            body = body.replace("\n", "\r\n")
    return bom + body.encode("utf-8")


def atomic_write(root: Path, rel: str, data: bytes) -> None:
    """Replace (or create) a note via temp file + rename, keeping the file mode; never through a symlink."""
    try:
        target = resolve_in_vault(root, rel)
    except PathError as exc:
        raise NoteWriteError(f"Path not allowed: {exc}") from None
    walked = root
    for part in rel.split("/"):  # any symlink below the vault root: the note, or a folder on its way
        walked = walked / part
        if walked.is_symlink():
            raise NoteWriteError("Refusing to write through a symbolic link.")
    if target.is_symlink():
        raise NoteWriteError("Refusing to write through a symbolic link.")
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o644
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".osh-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, target)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


# ---- frontmatter ------------------------------------------------------------------------------
_FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.DOTALL | re.MULTILINE)


def set_frontmatter_flag(text: str, key: str, value: bool) -> str:
    """Set a top-level boolean frontmatter key, leaving every other line untouched."""
    nl = "\r\n" if "\r\n" in text else "\n"
    line = f"{key}: {'true' if value else 'false'}"
    match = _FRONTMATTER.match(text)
    if match is None:
        return f"---{nl}{line}{nl}---{nl}{text}"
    inner = match.group(1)
    lines = inner.splitlines(keepends=True)
    top_level = re.compile(rf"{re.escape(key)}[ \t]*:")
    found = False
    for index, existing in enumerate(lines):
        if top_level.match(existing):  # EVERY top-level occurrence: YAML lets the last duplicate win
            ending = existing[len(existing.rstrip("\r\n")) :]
            lines[index] = line + (ending or "")
            found = True
    if not found:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += nl
        lines.append(line + nl)
    return text[: match.start(1)] + "".join(lines) + text[match.end(1) :]


# ---- append -------------------------------------------------------------------------------------
_HEADING = re.compile(r"(#{1,6})[ \t]+([^\r\n]*)\r?\n?")  # linear: closing #s are trimmed in Python
_FENCE = re.compile(r"[ \t]{0,3}(```|~~~)")


def _headings(lines: list[str]) -> list[tuple[int, int, str]]:
    """(line index, level, title) of every real heading, skipping fenced code."""
    found: list[tuple[int, int, str]] = []
    fence: str | None = None
    for index, raw in enumerate(lines):
        marker = _FENCE.match(raw)
        if marker:
            fence = None if fence == marker.group(1) else (fence or marker.group(1))
            continue
        if fence is None and (m := _HEADING.fullmatch(raw)):
            found.append((index, len(m.group(1)), heading_title(m.group(2))))
    return found


def append_text(text: str, addition: str, heading: str | None = None, *, list_headings: bool = True) -> str:
    block = addition.rstrip("\n") + "\n"
    if heading is None:
        if not text:
            return block
        return (text if text.endswith("\n") else text + "\n") + block
    wanted = heading.strip().lstrip("#").strip()
    lines = text.splitlines(keepends=True)
    headings = _headings(lines)
    for position, (start, level, title) in enumerate(headings):
        if title != wanted:
            continue
        end = next((h[0] for h in headings[position + 1 :] if h[1] <= level), len(lines))
        while end - 1 > start and not lines[end - 1].strip():
            end -= 1  # keep the blank spacer that precedes the next heading
        if not lines[end - 1].endswith("\n"):
            lines[end - 1] += "\n"
        lines[end:end] = [block]
        return "".join(lines)
    if not list_headings:  # a token without read access must not learn what the note contains
        raise NoteWriteError(f"Heading not found: {heading!r}.")
    existing = ", ".join(repr(title) for _, _, title in headings[:20]) or "none"
    raise NoteWriteError(f"Heading not found: {heading!r}. Headings in this note: {existing}.")


# ---- standard markdown links ----------------------------------------------------------------------
_BACKTICKS = re.compile(r"`+")
# Block containers whose markers precede a fence or code: blockquote ">" and list markers ("-", "1.").
_CONTAINER = re.compile(r"^(?:[ \t]*>[ ]?|[ ]{0,3}(?:[-*+]|\d{1,9}[.)])[ ])*")
_FENCE_OPEN = re.compile(r"^(`{3,}|~{3,})(.*)$")
_HR = re.compile(r"^[ ]{0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,}|=+[ \t]*)$")
_ATX_LINE = re.compile(r"^[ ]{0,3}#{1,6}(?:[ \t]|$)")
# a code span cannot reach across a paragraph, a list item, a heading or a quote
_SPAN_BARRIER = re.compile(r"\n[ \t]*(?:\n|[-*+][ \t]|\d{1,9}[.)][ \t]|#{1,6}(?:[ \t]|\n)|>)")
_WIKI_SPAN = re.compile(r"!?\[\[[^\[\]\n]{1,300}\]\]")
_INLINE_MATH = re.compile(r"(?<![\\$])\$(?!\s)[^$\n]{1,500}?(?<!\s)\$(?![\d$])")
_RUN_LOOKAHEAD = 40  # code spans are looked for among the next few backtick runs only: keeps this linear


def _blank_out(chars: list[str], start: int, end: int) -> None:
    for i in range(start, end):
        if chars[i] != "\n":
            chars[i] = "\x00"


def mask_code(text: str) -> str:
    """``text`` with everything that is NOT a Markdown link blanked out (same length, NUL): fenced code
    (also inside blockquotes and list items; a fence closes with the same character, at least as long, on a
    line of its own and indented by at most 3 more spaces; an unclosed one runs to the end), indented code,
    ``$$`` and ``$...$`` math, code spans (a backtick run closed by a run of EXACTLY the same length in the
    same paragraph) and ``[[wikilinks]]`` (``[[a]](x.md)`` is a wikilink followed by text). A link whose TEXT
    contains code or a wikilink is still a link: only the code is blanked.

    This must never UNDER-mask (``move_note`` would edit code). Over-masking is safe: the meaning check of
    ``move_note`` then reports the link instead of rewriting it."""
    chars = list(text)
    offset, fence, in_math = 0, None, False
    prev_boundary, in_indented = True, False  # prev_boundary: the previous line was blank, a heading, a rule or a closer
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        container = _CONTAINER.match(body)
        inner = body[container.end():] if container else body
        blank = not body.strip()
        masked = boundary = False
        if fence is not None:
            masked = True
            closer = inner.strip()
            if closer and len(closer) >= fence[1] and set(closer) == {fence[0]} and len(inner) - len(inner.lstrip(" ")) <= fence[2] + 3:
                fence, boundary = None, True
        elif in_math:
            masked = True
            if inner.strip().endswith("$$"):
                in_math, boundary = False, True
        else:
            opened = _FENCE_OPEN.match(inner.lstrip(" \t"))
            if opened and not (opened.group(1)[0] == "`" and "`" in opened.group(2)):
                fence, masked, in_indented = (opened.group(1)[0], len(opened.group(1)), len(inner) - len(inner.lstrip(" "))), True, False
            elif inner.lstrip().startswith("$$"):
                masked, in_indented = True, False
                in_math = not (inner.strip().endswith("$$") and len(inner.strip()) > 2)
            elif inner.startswith(("    ", "\t")) and (prev_boundary or in_indented or bool(container and container.end())):
                masked, in_indented = True, True
            elif not blank:
                in_indented = False
                boundary = bool(_ATX_LINE.match(inner) or _HR.match(inner))
        prev_boundary = blank or boundary
        if masked:
            _blank_out(chars, offset, offset + len(body))
        offset += len(line)
    flat = "".join(chars)
    runs = [(m.start(), m.end()) for m in _BACKTICKS.finditer(flat)]
    k = 0
    while k < len(runs):
        start, end = runs[k]
        length = end - start
        for j in range(k + 1, min(k + 1 + _RUN_LOOKAHEAD, len(runs))):
            if _SPAN_BARRIER.search(flat, end, runs[j][0]):
                break
            if runs[j][1] - runs[j][0] == length:
                _blank_out(chars, start, runs[j][1])
                k = j
                break
        k += 1
    flat = "".join(chars)
    for pattern in (_INLINE_MATH, _WIKI_SPAN):
        for match in pattern.finditer(flat):
            _blank_out(chars, match.start(), match.end())
    return "".join(chars)


def _escaped(text: str, position: int) -> bool:
    """Is the character at ``position`` backslash-escaped (an odd number of backslashes before it)?"""
    count = 0
    while position - count > 0 and text[position - count - 1] == "\\":
        count += 1
    return count % 2 == 1


def _is_definition_start(text: str, start: int) -> bool:
    """A reference definition cannot interrupt a paragraph: it needs a blank line, a heading, a rule, another
    definition or the start of the text before it."""
    if start == 0:
        return True
    previous = text[text.rfind("\n", 0, start - 1) + 1 : start - 1]
    return not previous.strip() or bool(REF_DEF.match(previous) or _ATX_LINE.match(previous) or _HR.match(previous))


_CONTROL = re.compile(r"[\x00-\x20\x7f]")


def _written_destination(href: str, raw: str) -> str:
    """``href`` (a decoded vault path) spelled the way the author spelled ``raw`` (bracketed or not,
    percent-encoded or not), keeping ``?query`` and ``#fragment``. Characters that would change what the link
    means are always escaped: ``% ? # < > & :`` (a ``:`` makes ``re:view.md`` a URL scheme, ``&`` starts an
    entity), control characters, and space and parentheses when not bracketed."""
    text = raw.strip()
    bracketed = text.startswith("<") and text.endswith(">")
    inner = text[1:-1] if bracketed else text
    base, _, fragment = inner.partition("#")
    _, has_query, query = base.partition("?")
    path_part = base.split("?", 1)[0]
    if "%" in path_part:
        written = quote(href, safe="/")
    else:
        for char, escaped in (("%", "%25"), ("?", "%3F"), ("#", "%23"), ("<", "%3C"), (">", "%3E"), ("&", "%26"), (":", "%3A")):
            href = href.replace(char, escaped)
        written = _CONTROL.sub(lambda m: m.group(0) if (m.group(0) == " " and bracketed) else f"%{ord(m.group(0)):02X}", href)
        if not bracketed:
            written = written.replace("(", "%28").replace(")", "%29")
    if has_query:
        written += f"?{query}"
    if "#" in inner:
        written += f"#{fragment}"
    return f"<{written}>" if bracketed else written


def rewrite_markdown_links(
    text: str,
    *,
    old_path: str,
    new_path: str,
    moved: Mapping[str, str],
    exists: Callable[[str], str | None],
) -> str:
    """Keep ``[text](path.md)`` links, ``![alt](pic.png)`` images and ``[label]: path.md`` reference
    definitions pointing at the same files after a move.

    ``old_path``/``new_path`` is where the note holding the links lived and now lives (equal for a note that
    merely LINKS to the moved one); ``moved`` maps old to new vault paths of the files being moved;
    ``exists`` returns the stored spelling of an existing note or attachment, else None. Only links that
    resolved before are touched. Code is left alone. Edits are made by position on the original text, so
    nothing else in the note changes.
    """
    if "](" not in text and "]:" not in text:
        return text
    masked = mask_code(text)
    edits: list[tuple[int, int, str]] = []

    def retarget(start: int, end: int, *, only_notes: bool) -> None:
        raw = text[start:end]
        target = parse_target(raw)
        if target is None or (only_notes and not target.path.lower().endswith(".md")):
            return
        resolved = next((found for c in candidates(old_path, target) if (found := exists(c))), None)
        if resolved is None:
            return
        final = moved.get(resolved, resolved)
        if final == resolved and new_path == old_path:
            return
        href = "/" + final if target.rooted else relative_href(new_path, final)
        if href == target.path:
            return
        edits.append((start, end, _written_destination(href, raw)))

    moving = new_path != old_path  # the note's OWN links: a PDF or an archive it links to must follow it too

    def scan(lo: int, hi: int) -> None:
        for match in MD_LINK.finditer(masked, lo, hi):
            if _escaped(text, match.start()):
                continue  # \\[x](y.md) is text, not a link
            retarget(match.start(3), match.end(3), only_notes=match.group(1) != "!" and not moving)
            scan(match.start(2), match.end(2))  # an image inside the link text

    scan(0, len(text))
    for match in REF_DEF.finditer(masked):
        if _is_definition_start(masked, match.start()):
            retarget(match.start(1), match.end(1), only_notes=False)
    for start, end, written in sorted(edits, reverse=True):
        text = text[:start] + written + text[end:]
    return text


# ---- links ----------------------------------------------------------------------------------------
_CODE = re.compile(r"(```.*?```|~~~.*?~~~|`[^`\n]*`)", re.DOTALL)
_WIKILINK = re.compile(r"(!?\[\[)([^\[\]|#\n]+?)((?:#[^\[\]|\n]*)?(?:\|[^\[\]\n]*)?)\]\]")  # no "[" inside: keeps matching linear


def rewrite_wikilinks(
    text: str,
    *,
    source: str,
    resolves: Callable[[str], str | None],
    new_target: Callable[[str], str],
) -> str:
    """Point every wikilink that resolves to ``source`` at its new name (alias/heading/embed kept).
    Fenced code and inline code are left alone."""

    def fix(match: re.Match[str]) -> str:
        raw, escape = match.group(2).strip(), ""
        if raw.endswith("\\") and "|" in match.group(3):  # a table cell writes the pipe as \\|
            raw, escape = raw[:-1].rstrip(), "\\"
        if resolves(raw) != source:
            return match.group(0)
        return f"{match.group(1)}{new_target(raw)}{escape}{match.group(3)}]]"

    parts = _CODE.split(text)
    return "".join(part if index % 2 else _WIKILINK.sub(fix, part) for index, part in enumerate(parts))
