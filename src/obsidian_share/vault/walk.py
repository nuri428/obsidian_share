"""Filesystem traversal that can never leave the vault.

Symlinks are skipped entirely: a committed ``leak.md -> /etc/passwd`` must not be indexed,
rendered or served, so neither files nor directories are followed through links.
"""

from __future__ import annotations

import os
import unicodedata
from collections.abc import Iterator
from pathlib import Path

from obsidian_share.vault.paths import BLOCKED_SEGMENTS


def to_rel(root: Path, file: Path) -> str:
    return unicodedata.normalize("NFC", file.relative_to(root).as_posix())


def is_safe_file(root: Path, file: Path) -> bool:
    """True for a regular, non-symlink file whose real path is inside ``root``."""
    try:
        if file.is_symlink() or not file.is_file():
            return False
        base = root.resolve()
        return base in file.resolve().parents
    except OSError:
        return False


def iter_vault_files(root: Path) -> Iterator[tuple[Path, str]]:
    """Yield ``(path, nfc_relative_path)`` for every safe file, pruning blocked folders."""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames if d not in BLOCKED_SEGMENTS and not (current / d).is_symlink()
        )
        for name in sorted(filenames):
            file = current / name
            if is_safe_file(root, file):
                yield file, to_rel(root, file)
