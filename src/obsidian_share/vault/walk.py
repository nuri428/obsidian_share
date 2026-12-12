"""Filesystem traversal that can never leave the vault.

Symlinks are skipped entirely: a committed ``leak.md -> /etc/passwd`` must not be indexed,
rendered or served, so neither files nor directories are followed through links.
"""

from __future__ import annotations

import errno
import os
import stat
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from obsidian_share.vault.paths import is_blocked_segment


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
            d for d in dirnames if not is_blocked_segment(d) and not (current / d).is_symlink()
        )
        for name in sorted(filenames):
            file = current / name
            if is_safe_file(root, file):
                yield file, to_rel(root, file)


@dataclass(frozen=True)
class SafeRead:
    data: bytes
    size: int
    mtime: float
    oversize: bool = False


_READ_CHUNK = 1 << 20


def _open_child(dir_fd: int, name: str, *, directory: bool) -> int:
    """Open ``name`` relative to ``dir_fd`` without ever following a symlink.

    macOS stores NFD names while callers use NFC, so both spellings are tried.
    O_NONBLOCK keeps a FIFO from hanging the open; the regular-file check follows.
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    if directory:
        flags |= os.O_DIRECTORY
    failure: OSError | None = None
    for candidate in dict.fromkeys((name, unicodedata.normalize("NFD", name))):
        try:
            return os.open(candidate, flags, dir_fd=dir_fd)
        except OSError as exc:
            if failure is None or failure.errno == errno.ENOENT:
                failure = exc  # keep a real error (EACCES…) over the NFD spelling's ENOENT
    raise failure if failure is not None else FileNotFoundError(name)


# errno values that mean "there is no such plain file here" (as opposed to a real I/O problem
# like EMFILE/EACCES/EIO, which must not be mistaken for a deleted note).
_GONE = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EISDIR, errno.ENXIO})


def read_regular_file(
    root: Path, rel: str, *, max_bytes: int, read_data: bool = True
) -> SafeRead | None:
    """Read a vault file through a chain of dir-relative fds.

    Each path component is opened with O_NOFOLLOW from the previous component's fd, and the
    final fd is checked with fstat and read directly. A path that is checked and then
    swapped for a symlink (TOCTOU) therefore can never be read, whoever is racing us.
    Returns None for anything that is not a plain file inside ``root``. Genuine I/O failures
    (EMFILE, EACCES, EIO…) propagate as OSError so callers can keep their previous state.
    With ``read_data=False`` only metadata is returned (cheap conditional-request checks).
    """
    parts = rel.split("/")
    if (
        not rel
        or "\x00" in rel
        or any(is_blocked_segment(part) or part in ("", ".", "..") for part in parts)
    ):
        return None
    opened: list[int] = []
    try:
        current = os.open(root, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))
        opened.append(current)
        for part in parts[:-1]:
            current = _open_child(current, part, directory=True)
            opened.append(current)
        fd = _open_child(current, parts[-1], directory=False)
        opened.append(fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        if info.st_size > max_bytes:
            return SafeRead(b"", info.st_size, info.st_mtime, oversize=True)
        if not read_data:
            return SafeRead(b"", info.st_size, info.st_mtime)
        chunks: list[bytes] = []
        total = 0
        while chunk := os.read(fd, _READ_CHUNK):
            total += len(chunk)
            if total > max_bytes:
                return SafeRead(b"", total, info.st_mtime, oversize=True)
            chunks.append(chunk)
        return SafeRead(b"".join(chunks), total, info.st_mtime)
    except OSError as exc:
        if exc.errno in _GONE:
            return None
        raise
    finally:
        for fd_ in opened:
            os.close(fd_)
