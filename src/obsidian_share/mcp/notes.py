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
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

from obsidian_share.vault.index import MAX_NOTE_BYTES
from obsidian_share.vault.links import MD_LINK, REF_DEF, candidates, parse_target, relative_href
from obsidian_share.vault.parser import heading_title, markdown_hrefs, markdown_wikilinks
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


MAX_VERIFICATION_PARSES = 200  # a note with thousands of candidate edits cannot make one move run away


class _Edit(NamedTuple):
    start: int
    end: int
    written: str
    definition: bool  # a reference definition: one edit may change several links


def _apply(text: str, edits: Sequence[_Edit]) -> str:
    for edit in sorted(edits, reverse=True):
        text = text[: edit.start] + edit.written + text[edit.end :]
    return text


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
    ``exists`` returns the stored spelling of an existing note or attachment, else None.

    Candidate destinations are found by position with a regular expression, and every edit is then PROVEN with
    the renderer's own parser: it is kept only if, afterwards, the note's link list differs exactly where the
    edit was made and each changed link still means the same file (at its new place). Text that only looks
    like a link (code, math, escapes, comments, front matter, wikilinks followed by parentheses...) does not
    change the link list, so it is never edited. A note too big for the parser is not rewritten at all:
    ``move_note`` reports its links instead of guessing.
    """
    if "](" not in text and "]:" not in text:
        return text
    moving = new_path != old_path  # the note's OWN links: a PDF or an archive it links to must follow it too
    edits: list[_Edit] = []

    def retarget(start: int, end: int, *, only_notes: bool, definition: bool) -> None:
        raw = text[start:end]
        target = parse_target(raw)
        if target is None or (only_notes and not target.path.lower().endswith(".md")):
            return
        resolved = next((found for c in candidates(old_path, target) if (found := exists(c))), None)
        if resolved is None:
            return
        final = moved.get(resolved, resolved)
        if final == resolved and not moving:
            return
        href = "/" + final if target.rooted else relative_href(new_path, final)
        if href == target.path:
            return
        edits.append(_Edit(start, end, _written_destination(href, raw), definition))

    def scan(lo: int, hi: int) -> None:
        for match in MD_LINK.finditer(text, lo, hi):
            retarget(match.start(3), match.end(3), only_notes=match.group(1) != "!" and not moving, definition=False)
            scan(match.start(2), match.end(2))  # an image inside the link text

    scan(0, len(text))
    for match in REF_DEF.finditer(text):
        retarget(match.start(1), match.end(1), only_notes=False, definition=True)
    if not edits:
        return text
    before = markdown_hrefs(text)
    if before is None:
        return text  # too big to verify against the renderer's reading: move_note reports its links instead of guessing

    def after_move(path: str) -> str | None:
        """``exists`` as the vault will look once the moved files are at their new places."""
        found = exists(path)
        folded = unicodedata.normalize("NFC", path).casefold()
        for new in moved.values():
            if unicodedata.normalize("NFC", new).casefold() == folded:
                return new
        return None if found in moved else found

    def first(paths: list[str], present: Callable[[str], str | None]) -> str | None:
        return next((found for p in paths if (found := present(p))), None)

    def proven(patched: str) -> list[int] | None:
        """Indexes of the links the edit(s) changed, if each still means the same file; else None."""
        after = markdown_hrefs(patched)
        if after is None or len(after) != len(before):
            return None
        changed = [i for i, (a, b) in enumerate(zip(after, before, strict=True)) if a != b]
        for i in changed:
            old, new = parse_target(before[i][0]), parse_target(after[i][0])
            if old is None or new is None:
                return None
            resolved = first(candidates(old_path, old), exists)
            if resolved is None or first(candidates(new_path, new), after_move) != moved.get(resolved, resolved):
                return None
        return changed or None

    return _apply(text, _settle(text, edits, proven))


def _settle(text: str, edits: list[_Edit], proven: Callable[[str], list[int] | None]) -> list[_Edit]:
    """The edits that are proven. A group of inline edits is accepted with ONE extra parse when it changed exactly
    as many links as it has edits; otherwise it is halved, so a handful of bad edits (code that looks like a link,
    a reference definition) costs about 2 log(n) parses, not n. Past the budget the rest is left unedited (and
    ``move_note`` reports whatever it could not fix)."""
    budget = MAX_VERIFICATION_PARSES

    def go(group: list[_Edit]) -> list[_Edit]:
        nonlocal budget
        if not group or budget <= 0:
            return []
        budget -= 1
        changed = proven(_apply(text, group))
        if changed is not None and not any(e.definition for e in group) and len(changed) == len(group):
            return group
        if len(group) == 1:
            return group if changed is not None else []
        middle = len(group) // 2
        return go(group[:middle]) + go(group[middle:])

    return go(list(edits))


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

    Candidates are found by position with a regular expression; each edit is PROVEN with the renderer's parser: it
    is kept only if the note's wikilink list changes exactly there and the changed wikilink pointed at ``source``.
    Code, comments, front matter, anything the page does not show as a wikilink is never touched, byte for byte."""
    edits: list[_Edit] = []
    for match in _WIKILINK.finditer(text):
        raw, escape = match.group(2).strip(), ""
        if raw.endswith("\\") and "|" in match.group(3):  # a table cell writes the pipe as \\|
            raw, escape = raw[:-1].rstrip(), "\\"
        if resolves(raw) == source:
            edits.append(_Edit(match.start(), match.end(), f"{match.group(1)}{new_target(raw)}{escape}{match.group(3)}]]", False))
    if not edits:
        return text  # nothing points at the moved note: no reason to parse the note at all
    before = markdown_wikilinks(text)
    if before is None:
        return text  # too big to verify: left alone (move_note reports it)

    def proven(patched: str) -> list[int] | None:
        after = markdown_wikilinks(patched)
        if after is None or len(after) != len(before):
            return None
        changed = [i for i, (a, b) in enumerate(zip(after, before, strict=True)) if a != b]
        if not changed or any(resolves(before[i][0].rstrip("\\").strip() if before[i][2] is not None else before[i][0]) != source for i in changed):
            return None
        return changed

    return _apply(text, _settle(text, edits, proven))
