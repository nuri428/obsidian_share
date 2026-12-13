"""Public/private evaluation for notes.

Visibility only filters the anonymous public web. MCP clients (authenticated by token)
always see the whole vault. When public and private signals conflict, private wins so a
mistake can never leak a note.
"""

from __future__ import annotations

import unicodedata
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
    # A vault-path prefix ("wiki/") that CONFINES publication: nothing outside it is ever public, whatever
    # its frontmatter or tags say. Not stored in the rules table: it follows from the vault kind and folder
    # (see db.mapping.rules_of), so editing the rules cannot widen it.
    scope: str = ""


@dataclass(frozen=True)
class Visibility:
    public: bool
    reason: str


MAX_MATCH_PATH = 4096  # longer than any real path: never matches rather than burning CPU

# Glob grammar: ``**/`` any number of directories, ``**`` anything, ``*`` anything but "/", ``?`` one
# character but "/". It used to be translated into a regex, which backtracks polynomially on stacked
# wildcards and runs under the index write lock; this is a Thompson NFA, O(pattern x path).
_ANY, _NOT_SLASH = "\x00any", "\x00not-slash"


@lru_cache(maxsize=256)
def _compile_glob(pattern: str) -> tuple[tuple[tuple[tuple[str, int], ...], ...], tuple[tuple[int, ...], ...]]:
    trans: list[list[tuple[str, int]]] = [[]]
    eps: list[list[int]] = [[]]

    def new_state() -> int:
        trans.append([])
        eps.append([])
        return len(trans) - 1

    cur, i = 0, 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            inside, after = new_state(), new_state()
            trans[cur] += [(_ANY, inside), ("/", after)]
            trans[inside] += [(_ANY, inside), ("/", after)]
            eps[cur].append(after)  # zero directories
            cur = after
            i += 3
        elif pattern.startswith("**", i):
            trans[cur].append((_ANY, cur))
            i += 2
        elif pattern[i] == "*":
            trans[cur].append((_NOT_SLASH, cur))
            i += 1
        elif pattern[i] == "?":
            nxt = new_state()
            trans[cur].append((_NOT_SLASH, nxt))
            cur, i = nxt, i + 1
        else:
            nxt = new_state()
            trans[cur].append((pattern[i], nxt))
            cur, i = nxt, i + 1
    trans.append([])  # accept state: reached through the final state
    eps.append([])
    eps[cur].append(len(trans) - 1)
    return tuple(tuple(t) for t in trans), tuple(tuple(e) for e in eps)


def _closure(states: set[int], eps: tuple[tuple[int, ...], ...]) -> set[int]:
    stack = list(states)
    while stack:
        for target in eps[stack.pop()]:
            if target not in states:
                states.add(target)
                stack.append(target)
    return states


def glob_match(pattern: str, path: str) -> bool:
    if len(path) > MAX_MATCH_PATH:
        return False
    trans, eps = _compile_glob(pattern)
    accept = len(trans) - 1
    active = _closure({0}, eps)
    for char in path:
        step: set[int] = set()
        for state in active:
            for kind, target in trans[state]:
                if kind == char or kind == _ANY or (kind == _NOT_SLASH and char != "/"):
                    step.add(target)
        if not step:
            return False
        active = _closure(step, eps)
    return accept in active


def _any_glob(patterns: tuple[str, ...], path: str) -> str | None:
    return next((p for p in patterns if glob_match(p, path)), None)


def _flag(value: Any) -> bool:
    """True only for an explicit "yes". Anything that is present but not recognisably true (a list, a
    typo, ``0``) counts as False: a value we cannot interpret must never publish a note."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return False  # ``publish: 1`` is not an explicit yes (and 0 is a no)
    if isinstance(value, str):
        return value.strip().lower() in _TRUE
    return False


def _frontmatter_flags(note: ParsedNote, keys: tuple[str, ...]) -> list[bool]:
    """The publish flag(s) written in frontmatter. Keys match case-insensitively (``Publish: false``
    is a veto too); an empty value (``publish:``) is no signal at all."""
    wanted = {key.lower() for key in keys}
    return [
        _flag(value)
        for key, value in note.frontmatter.items()
        if isinstance(key, str) and key.lower() in wanted and value is not None
    ]


def _fold(tag: str) -> str:
    return unicodedata.normalize("NFC", tag).lower()


def _matching_tag(note_tags: frozenset[str], wanted: tuple[str, ...]) -> str | None:
    lowered = {_fold(t) for t in note_tags}
    return next((w for w in wanted if _fold(w).lstrip("#") in lowered), None)


def evaluate(path: str, note: ParsedNote, rules: PublishRules) -> Visibility:
    """Apply the rules in priority order; the first matching private signal wins."""
    if note.bad_frontmatter:
        return Visibility(False, "frontmatter could not be read (kept private)")
    if len(path) > MAX_MATCH_PATH:
        return Visibility(False, "path too long to evaluate (kept private)")
    flags = _frontmatter_flags(note, rules.frontmatter_keys)
    if False in flags:
        return Visibility(False, "frontmatter publish: false")
    if tag := _matching_tag(note.tags | note.comment_tags, rules.private_tags):
        return Visibility(False, f"private tag #{tag}")
    if pattern := _any_glob(rules.exclude_globs, path):
        return Visibility(False, f"excluded by glob {pattern}")
    if rules.scope and not path.startswith(rules.scope):
        return Visibility(False, f"outside the published folder {rules.scope} (kept private)")
    if True in flags:
        return Visibility(True, "frontmatter publish: true")
    if tag := _matching_tag(note.tags, rules.public_tags):
        return Visibility(True, f"public tag #{tag}")
    if pattern := _any_glob(rules.include_globs, path):
        return Visibility(True, f"included by glob {pattern}")
    if rules.default_policy == "opt_out":
        return Visibility(True, "default policy: opt_out (public)")
    return Visibility(False, "default policy: opt_in (private)")
