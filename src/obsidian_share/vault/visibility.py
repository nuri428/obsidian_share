"""Public/private evaluation for notes.

Visibility only filters the anonymous public web. MCP clients (authenticated by token)
always see the whole vault. When public and private signals conflict, private wins so a
mistake can never leak a note.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal

from obsidian_share.vault.parser import ParsedNote

DefaultPolicy = Literal["opt_in", "opt_out"]

_TRUE = frozenset({"true", "yes", "y", "1", "on"})
_FALSE = frozenset({"false", "no", "n", "0", "off"})


@dataclass(frozen=True)
class PublishRules:
    default_policy: DefaultPolicy = "opt_in"
    frontmatter_keys: tuple[str, ...] = ("publish",)
    public_tags: tuple[str, ...] = ("public", "publish")
    private_tags: tuple[str, ...] = ("private", "draft")
    include_globs: tuple[str, ...] = ()
    exclude_globs: tuple[str, ...] = (".obsidian/**", "templates/**")


@dataclass(frozen=True)
class Visibility:
    public: bool
    reason: str


@lru_cache(maxsize=256)
def _compile_glob(pattern: str) -> re.Pattern[str]:
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def glob_match(pattern: str, path: str) -> bool:
    return _compile_glob(pattern).match(path) is not None


def _any_glob(patterns: tuple[str, ...], path: str) -> str | None:
    return next((p for p in patterns if glob_match(p, path)), None)


def _flag(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _TRUE:
            return True
        if lowered in _FALSE:
            return False
    return None


def _frontmatter_flags(note: ParsedNote, keys: tuple[str, ...]) -> list[bool]:
    flags = (_flag(note.frontmatter.get(key)) for key in keys)
    return [f for f in flags if f is not None]


def _matching_tag(note_tags: frozenset[str], wanted: tuple[str, ...]) -> str | None:
    lowered = {t.lower() for t in note_tags}
    return next((w for w in wanted if w.lower().lstrip("#") in lowered), None)


def evaluate(path: str, note: ParsedNote, rules: PublishRules) -> Visibility:
    """Apply the rules in priority order; the first matching private signal wins."""
    flags = _frontmatter_flags(note, rules.frontmatter_keys)
    if False in flags:
        return Visibility(False, "frontmatter publish: false")
    if tag := _matching_tag(note.tags, rules.private_tags):
        return Visibility(False, f"private tag #{tag}")
    if pattern := _any_glob(rules.exclude_globs, path):
        return Visibility(False, f"excluded by glob {pattern}")
    if True in flags:
        return Visibility(True, "frontmatter publish: true")
    if tag := _matching_tag(note.tags, rules.public_tags):
        return Visibility(True, f"public tag #{tag}")
    if pattern := _any_glob(rules.include_globs, path):
        return Visibility(True, f"included by glob {pattern}")
    if rules.default_policy == "opt_out":
        return Visibility(True, "default policy: opt_out (public)")
    return Visibility(False, "default policy: opt_in (private)")
