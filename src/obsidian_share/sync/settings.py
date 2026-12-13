"""Per-vault sync settings and the status a vault exposes to the admin dashboard."""

from __future__ import annotations

from dataclasses import dataclass

SYNC_OWNERS = ("server", "external")


@dataclass(frozen=True)
class SyncSettings:
    """``sync_owner="server"``: the server fetches, fast-forwards and pushes.
    ``sync_owner="external"``: Obsidian Git (or the user) owns pull/push; the server only
    follows HEAD and the working tree, and commits just the paths it wrote itself.
    (Auto-committing the owner's own edits is not implemented.)"""

    pull_interval: float = 60.0
    push_debounce: float = 5.0
    auto_push: bool = True
    sync_owner: str = "server"
    max_push_attempts: int = 3
    retry_backoff: float = 2.0
    max_delete_ratio: float = 0.5
    min_files_for_delete_guard: int = 10
    # Follow edits made by an external app (Obsidian) as they happen instead of at the next sync cycle.
    watch_external: bool = False

    def __post_init__(self) -> None:
        if self.pull_interval <= 0:
            raise ValueError("pull_interval must be positive")
        if self.push_debounce < 0:
            raise ValueError("push_debounce must not be negative")
        if self.sync_owner not in SYNC_OWNERS:
            raise ValueError(f"sync_owner must be one of {SYNC_OWNERS}")
        if self.max_push_attempts < 1:
            raise ValueError("max_push_attempts must be at least 1")
        if self.retry_backoff <= 0:
            raise ValueError("retry_backoff must be positive")
        if not 0 < self.max_delete_ratio <= 1:
            raise ValueError("max_delete_ratio must be in (0, 1]")
        if self.min_files_for_delete_guard < 1:
            raise ValueError("min_files_for_delete_guard must be at least 1")


@dataclass(frozen=True)
class SyncStatus:
    state: str = "idle"  # idle | ok | attention | blocked | error
    last_sync_at: float | None = None
    last_error: str | None = None
    unpushed: int = 0
    head: str | None = None


@dataclass(frozen=True)
class SyncReport:
    outcome: str  # synced | attention | blocked | error
