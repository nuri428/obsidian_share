"""Standard Markdown links to other notes and attachments: ``[text](path.md#heading)`` and ``![alt](pic.png)``.

One definition shared by the parser, the index, the renderer and ``move_note``, so they can never disagree.

Semantics (also in the README; chosen here, not borrowed from memory of what Obsidian does):
  * a target resolves relative to the FOLDER of the note that contains the link;
  * if nothing is there, from the vault root; a leading ``/`` means the vault root only;
  * there is no lookup by bare file name (that is what ``[[wikilinks]]`` do);
  * the target is percent-decoded and its ``#fragment`` split off; external URLs are not vault links;
  * a link that would climb out of the vault resolves to nothing.
"""

from __future__ import annotations

import posixpath
import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import unquote

# Used by ``move_note`` to find the DESTINATION to edit (reading links is the Markdown parser's job, see
# mdextract). Every quantifier is bounded and the alternatives of each group start with disjoint characters,
# so no input makes it backtrack deeply. Text may wrap one line and hold one level of brackets (an image).
MD_LINK = re.compile(
    r"(!?)\[((?:[^\[\]\n]|\n(?![ \t]*\n)|\[[^\[\]\n]{0,200}\]){0,400})\]"
    r"\(\s*(<[^<>\n]{1,1000}>|(?:[^\s()<>]|\([^\s()<>]{0,200}\)){1,1000})"
    r"(?:\s+(?:\"[^\"\n]{0,200}\"|'[^'\n]{0,200}'|\([^()\n]{0,200}\)))?\s*\)"
)
REF_DEF = re.compile(r"(?m)^ {0,3}\[(?!\^)[^\]\n]{1,200}\]:[ \t]*(<[^<>\n]{1,1000}>|[^\s<>]{1,1000})")
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:")
MAX_TARGET = 1000


@dataclass(frozen=True)
class Target:
    path: str  # decoded; keeps a leading "/" when the link is rooted
    fragment: str | None = None

    @property
    def rooted(self) -> bool:
        return self.path.startswith("/")


def parse_target(raw: str) -> Target | None:
    """The vault target of a link, or None when it is not a link INTO the vault."""
    text = raw.strip()
    if text.startswith("<") and text.endswith(">"):
        text = text[1:-1].strip()
    if not text or len(text) > MAX_TARGET or text.startswith(("#", "//")) or _SCHEME.match(text):
        return None
    path, _, fragment = text.partition("#")
    path = unicodedata.normalize("NFC", unquote(path.split("?", 1)[0]))
    if not path or "\x00" in path:
        return None
    return Target(path, unquote(fragment).strip() or None)


def _normalise(joined: str) -> str | None:
    parts: list[str] = []
    for segment in joined.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if not parts:
                return None  # climbs out of the vault
            parts.pop()
        else:
            parts.append(segment)
    return "/".join(parts) or None


def candidates(source: str, target: Target) -> list[str]:
    """Vault paths a link inside ``source`` may mean, best first: its own folder, then the vault root."""
    bases = [""] if target.rooted else [posixpath.dirname(source), ""]
    found: list[str] = []
    for base in bases:
        joined = target.path.lstrip("/") if target.rooted else (f"{base}/{target.path}" if base else target.path)
        resolved = _normalise(joined)
        if resolved and resolved not in found:
            found.append(resolved)
    return found


def relative_href(source: str, dest: str) -> str:
    """The path to write in a link inside ``source`` that points at ``dest`` (both vault paths)."""
    return posixpath.relpath(dest, start=posixpath.dirname(source) or ".")
