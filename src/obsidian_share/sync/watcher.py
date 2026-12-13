"""Follow edits made to the working tree by an EXTERNAL app (Obsidian itself) in near real time.

Without this the index would catch such edits at the next sync cycle (up to ``pull_interval`` later).
The watcher only ever calls ``VaultIndex.apply`` / ``rebuild`` (one new immutable snapshot per batch),
so it needs none of the git locks and cannot commit, push or modify anything.

Events are advisory and bursty: they are debounced, filtered (``.git``, ``.obsidian``, editor temp files,
our own atomic-write temp files) and mapped to vault-relative paths that ``apply`` re-validates. If the
watcher dies, nothing is lost: the periodic sync still reconciles the tree, only later.
"""

from __future__ import annotations

import logging
import os
import threading
import unicodedata
from pathlib import Path

from watchfiles import Change, watch

from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.paths import is_blocked_segment

log = logging.getLogger(__name__)

STOP_TIMEOUT = 5.0
MAX_INCREMENTAL = 2000  # a bigger batch (a pull, a folder copy) is cheaper to re-scan than to patch
_EDITOR_TEMP_SUFFIXES = ("~", ".swp", ".swo", ".tmp", ".crdownload", ".part")
_IGNORED_NAMES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})


def _ignored(rel_parts: tuple[str, ...]) -> bool:
    if any(is_blocked_segment(part) for part in rel_parts):
        return True  # .git, .obsidian, .trash
    name = rel_parts[-1]
    return name in _IGNORED_NAMES or name.endswith(_EDITOR_TEMP_SUFFIXES) or name.startswith((".#", ".osh-"))


class TreeWatcher:
    def __init__(self, root: Path, index: VaultIndex, *, label: str = "", debounce_ms: int = 700) -> None:
        self._root = Path(os.path.realpath(root))
        self._index = index
        self._label = label or self._root.name
        self._debounce = debounce_ms
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"watch-{self._label}", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = STOP_TIMEOUT) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
            if thread.is_alive():
                log.warning("vault %s: the file watcher did not stop within %.0fs", self._label, timeout)
        self._thread = None if thread is None or not thread.is_alive() else thread

    # ---- the watching thread -------------------------------------------------------------------
    def _wanted(self, _change: Change, path: str) -> bool:
        parts = self._relative_parts(path)
        return parts is not None and not _ignored(parts)

    def _relative_parts(self, path: str) -> tuple[str, ...] | None:
        rel = os.path.relpath(path, self._root)
        if rel == "." or rel.startswith(".."):
            return None
        return tuple(unicodedata.normalize("NFC", rel).split(os.sep))

    def _run(self) -> None:
        try:
            for changes in watch(
                self._root, watch_filter=self._wanted, debounce=self._debounce, step=100, stop_event=self._stop,
                raise_interrupt=False, ignore_permission_denied=True,
            ):
                try:
                    self._handle(changes)
                except Exception:
                    log.exception("vault %s: could not index a batch of external changes", self._label)
        except Exception:
            if not self._stop.is_set():
                log.exception("vault %s: the file watcher stopped; changes are picked up by the periodic sync", self._label)

    def _handle(self, changes: set[tuple[Change, str]]) -> None:
        notes: set[str] = set()
        assets = False
        rescan = False
        for change, path in changes:
            parts = self._relative_parts(path)
            if parts is None or _ignored(parts):
                continue
            rel = "/".join(parts)
            if rel.lower().endswith(".md"):
                notes.add(rel)
            elif os.path.isdir(path) or (change == Change.deleted and "." not in parts[-1]):
                rescan = True  # a folder moved/created/removed: its notes changed without events of their own
            else:
                assets = True
        if rescan or len(notes) > MAX_INCREMENTAL:
            self._index.rebuild()
        elif notes or assets:
            self._index.apply(changed=sorted(notes), rescan_assets=assets)
