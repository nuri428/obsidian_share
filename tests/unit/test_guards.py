import pytest

from obsidian_share.sync.guards import mass_delete_blocked
from obsidian_share.sync.settings import SyncSettings


def test_small_vaults_are_not_guarded():
    # deleting 3 of 4 files is normal housekeeping in a tiny vault
    assert mass_delete_blocked(3, 4, SyncSettings()) is False


@pytest.mark.parametrize(
    "deleted,total,blocked",
    [(0, 100, False), (49, 100, False), (50, 100, False), (51, 100, True), (100, 100, True), (6, 10, True), (5, 10, False)],
)
def test_ratio_boundary(deleted, total, blocked):
    assert mass_delete_blocked(deleted, total, SyncSettings(min_files_for_delete_guard=10)) is blocked


def test_empty_tracked_set_is_blocked_when_files_vanish():
    # a failed mount shows up as "everything deleted"
    assert mass_delete_blocked(25, 25, SyncSettings(min_files_for_delete_guard=10)) is True


def test_guard_can_be_disabled():
    assert mass_delete_blocked(99, 100, SyncSettings(max_delete_ratio=1.0)) is False


def test_settings_are_validated():
    with pytest.raises(ValueError):
        SyncSettings(pull_interval=0)
    with pytest.raises(ValueError):
        SyncSettings(push_debounce=-1)
    with pytest.raises(ValueError):
        SyncSettings(sync_owner="nobody")
    with pytest.raises(ValueError):
        SyncSettings(max_push_attempts=0)
    with pytest.raises(ValueError):
        SyncSettings(max_delete_ratio=1.5)
