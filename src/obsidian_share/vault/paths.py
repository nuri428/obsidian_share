"""Vault path normalization and containment checks.

Every note path coming from the web or MCP clients passes through here, so this
module is the single place that defends against traversal and unicode mismatch.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

BLOCKED_SEGMENTS = frozenset({".git", ".obsidian", ".trash"})
_BLOCKED_FOLDED = frozenset(name.casefold() for name in BLOCKED_SEGMENTS)
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")


def is_blocked_segment(name: str) -> bool:
    """Case-insensitive: on APFS/NTFS ``.GIT`` is the real ``.git`` directory. Format characters
    (zero-width space/joiner...) are ignored by some filesystems (HFS+), so they are dropped first."""
    visible = "".join(ch for ch in name if unicodedata.category(ch) != "Cf")
    return visible.casefold() in _BLOCKED_FOLDED


class PathError(ValueError):
    """Raised when a user-supplied path is unsafe or malformed."""


def normalize_rel(raw: str) -> str:
    """Return a canonical vault-relative POSIX path (NFC) or raise PathError."""
    if raw is None or "\x00" in raw:
        raise PathError("invalid path")
    text = unicodedata.normalize("NFC", raw.strip()).replace("\\", "/")
    if not text or text.startswith("/") or _WINDOWS_DRIVE.match(text):
        raise PathError("path must be relative")

    parts: list[str] = []
    for segment in text.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            raise PathError("path traversal is not allowed")
        if is_blocked_segment(segment):
            raise PathError("access to this location is not allowed")
        parts.append(segment)
    if not parts:
        raise PathError("empty path")
    return "/".join(parts)


def ensure_note_path(raw: str) -> str:
    """Normalize and require a Markdown note extension."""
    rel = normalize_rel(raw)
    if not rel.lower().endswith(".md"):
        raise PathError("notes must have a .md extension")
    return rel


def _match_existing(root: Path, rel: str) -> Path:
    """Walk segment by segment comparing NFC forms (macOS stores NFD names)."""
    current = root
    for segment in rel.split("/"):
        candidate = current / segment
        if candidate.exists() or not current.is_dir():
            current = candidate
            continue
        current = next(
            (c for c in current.iterdir() if unicodedata.normalize("NFC", c.name) == segment),
            candidate,
        )
    return current


def resolve_in_vault(root: Path, raw: str, *, must_exist: bool = False) -> Path:
    """Resolve ``raw`` inside ``root`` and guarantee it cannot escape (symlinks included)."""
    rel = normalize_rel(raw)
    base = root.resolve()
    target = _match_existing(base, rel).resolve()
    if base != target and base not in target.parents:
        raise PathError("path escapes the vault")
    if must_exist and not target.exists():
        raise PathError("path does not exist")
    return target
