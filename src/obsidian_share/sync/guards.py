"""Safety checks that run before the server commits on someone's behalf."""

from __future__ import annotations

from obsidian_share.sync.settings import SyncSettings


def mass_delete_blocked(deleted: int, total_tracked: int, settings: SyncSettings) -> bool:
    """True when committing would delete suspiciously many tracked files.

    A volume that failed to mount, or a vault directory that was emptied, looks to git like
    "every file was deleted"; committing that would wipe the vault from the remote. Tiny vaults
    are exempt (deleting most of 4 notes is ordinary housekeeping).
    """
    if total_tracked < settings.min_files_for_delete_guard:
        return False
    return deleted / total_tracked > settings.max_delete_ratio
