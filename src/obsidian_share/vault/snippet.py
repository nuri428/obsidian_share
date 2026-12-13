"""Plain-text search snippets.

Only a small window around the match is cleaned, and every pattern is length-bounded, so
adversarial note content (e.g. ``[[[[[[…``) cannot make snippet building quadratic.
"""

from __future__ import annotations

import re

SNIPPET_RADIUS = 60
_WINDOW = 400

_MD_NOISE = re.compile(
    r"\[\[(?:[^\]|\n]{0,200}\|)?([^\]\n]{0,200})\]\]"  # [[target|alias]] -> alias
    r"|!?\[([^\]\n]{0,200})\]\([^)\n]{0,300}\)"  # [text](url) -> text
    r"|(?m:^#{1,6}[ \t]+)"  # heading markers
    r"|[*`>]+"  # emphasis / code / quote markers
    r"|(?<!\w)_+|_+(?!\w)"  # underscore markers but keep snake_case
)


_LINK_DEST = re.compile(r"(!?\[[^\]\n]{0,300}\])\([^)\n]{0,1000}\)")  # [text](dest "title") -> [text]
_REF_DEF = re.compile(r"(?m)^ {0,3}\[[^\]\n]{1,200}\]:[^\n]{0,1000}$")  # [label]: dest


def public_text(body: str) -> str:
    """The body as an anonymous reader can tell it: link destinations and reference definitions are gone
    (a page rendered them to a link or, for a private target, to plain text without any path)."""
    return _REF_DEF.sub("", _LINK_DEST.sub(lambda m: m.group(1), body))


def plain(text: str) -> str:
    """Strip markdown syntax so snippets read as plain text."""
    return _MD_NOISE.sub(lambda m: m.group(1) or m.group(2) or "", text)


def make_snippet(body: str, needle: str) -> str:
    pos = body.lower().find(needle.lower())
    if pos < 0:
        window = body[:_WINDOW]
    else:
        window = body[max(0, pos - _WINDOW) : pos + len(needle) + _WINDOW]
    cleaned = plain(window)
    at = cleaned.lower().find(needle.lower())
    if at < 0:
        return cleaned[: SNIPPET_RADIUS * 2].replace("\n", " ").strip()
    start = max(0, at - SNIPPET_RADIUS)
    end = min(len(cleaned), at + len(needle) + SNIPPET_RADIUS)
    return cleaned[start:end].replace("\n", " ").strip()
