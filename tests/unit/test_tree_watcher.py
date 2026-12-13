"""The working-tree watcher keeps the index in step with edits made by an external app (stage 11).
These tests use the real file system and real file-system events."""

import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from obsidian_share.sync.watcher import TreeWatcher
from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.visibility import PublishRules

PUBLIC = "---\npublish: true\n---\n"


def wait_for(condition: Callable[[], bool], *, timeout: float = 10.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(interval)
    return condition()


def still(condition: Callable[[], bool], seconds: float = 2.0) -> bool:
    """True when ``condition`` stays False for the whole period (a negative control)."""
    return not wait_for(condition, timeout=seconds)


def arm(root: Path, index: VaultIndex) -> None:
    """Wait until the OS watcher really delivers events (a fixed sleep races with how long arming takes under
    load), then remove the probe notes again."""
    probes: list[str] = []
    for n in range(60):
        name = f"probe-{n}.md"
        probes.append(name)
        (root / name).write_text(PUBLIC, encoding="utf-8")
        if wait_for(lambda name=name: index.snapshot().get(name) is not None, timeout=0.8):
            break
    else:
        raise AssertionError("the file watcher never delivered an event")
    for name in probes:
        (root / name).unlink(missing_ok=True)
    assert wait_for(lambda: all(index.snapshot().get(n) is None for n in probes), timeout=8.0)


@pytest.fixture
def vault(tmp_path: Path):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "seed.md").write_text(PUBLIC + "# Seed\n", encoding="utf-8")
    index = VaultIndex.build(root, PublishRules())
    watcher = TreeWatcher(root, index, label="test", debounce_ms=150)
    watcher.start()
    arm(root, index)
    yield root, index, watcher
    watcher.stop()


def has(index: VaultIndex, rel: str) -> bool:
    return index.snapshot().get(rel) is not None


def test_a_new_note_an_edit_and_a_deletion_reach_the_index_without_any_sync(vault):
    root, index, _ = vault
    (root / "fresh.md").write_text(PUBLIC + "# Fresh\nhello\n", encoding="utf-8")
    assert wait_for(lambda: has(index, "fresh.md")), "a note created by Obsidian was not noticed"
    (root / "fresh.md").write_text(PUBLIC + "# Fresh\nedited text\n", encoding="utf-8")
    assert wait_for(lambda: "edited text" in index.snapshot().get("fresh.md").text)
    (root / "fresh.md").unlink()
    assert wait_for(lambda: not has(index, "fresh.md")), "a deleted note stayed in the index"


def test_korean_names_and_nested_folders_are_followed(vault):
    root, index, _ = vault
    (root / "폴더" / "하위").mkdir(parents=True)
    (root / "폴더" / "하위" / "새 노트.md").write_text(PUBLIC + "# 새 노트\n한글\n", encoding="utf-8")
    assert wait_for(lambda: has(index, "폴더/하위/새 노트.md"))
    assert index.snapshot().get("폴더/하위/새 노트.md").title == "새 노트"


def test_a_visibility_change_made_in_the_app_takes_effect_immediately(vault):
    root, index, _ = vault
    assert index.snapshot().get("seed.md").visibility.public
    (root / "seed.md").write_text("---\npublish: false\n---\n# Seed\n", encoding="utf-8")
    assert wait_for(lambda: not index.snapshot().get("seed.md").visibility.public), "a note made private kept being served"


def test_a_burst_of_files_is_indexed_as_a_whole(vault):
    root, index, _ = vault
    for i in range(60):
        (root / f"bulk{i}.md").write_text(PUBLIC + f"# Bulk {i}\n", encoding="utf-8")
    assert wait_for(lambda: all(has(index, f"bulk{i}.md") for i in range(60)))


def test_a_renamed_folder_moves_all_its_notes(vault):
    root, index, _ = vault
    (root / "old").mkdir()
    for name in ("a", "b", "c"):
        (root / "old" / f"{name}.md").write_text(PUBLIC + f"# {name}\n", encoding="utf-8")
    assert wait_for(lambda: all(has(index, f"old/{n}.md") for n in "abc"))
    (root / "old").rename(root / "new")
    assert wait_for(lambda: all(has(index, f"new/{n}.md") and not has(index, f"old/{n}.md") for n in "abc")), sorted(index.paths())


def test_attachments_are_picked_up_and_dropped(vault):
    root, index, _ = vault
    (root / "pic.png").write_bytes(b"\x89PNG")
    assert wait_for(lambda: "pic.png" in index.snapshot().assets)
    (root / "pic.png").unlink()
    assert wait_for(lambda: "pic.png" not in index.snapshot().assets)


def test_the_git_directory_obsidian_settings_and_editor_temp_files_are_ignored(vault):
    root, index, _ = vault
    (root / ".git").mkdir()
    (root / ".obsidian").mkdir()
    (root / ".git" / "evil.md").write_text(PUBLIC, encoding="utf-8")
    (root / ".obsidian" / "workspace.md").write_text(PUBLIC, encoding="utf-8")
    (root / ".osh-abc.tmp").write_text("x", encoding="utf-8")
    (root / "note.md.swp").write_text("x", encoding="utf-8")
    (root / "draft.md~").write_text("x", encoding="utf-8")
    (root / "marker.md").write_text(PUBLIC + "# Marker\n", encoding="utf-8")  # proves the watcher is alive
    assert wait_for(lambda: has(index, "marker.md"))
    assert set(index.paths()) == {"seed.md", "marker.md"}


def test_hostile_file_names_do_not_stop_the_watcher(vault):
    root, index, watcher = vault
    for name in ["new\nline.md", "tab\tname.md", "x" * 200 + ".md", "quote\"'.md", "..hidden.md", "back\\slash.md"]:
        try:
            (root / name).write_text(PUBLIC + "# hostile\n", encoding="utf-8")
        except OSError:
            continue
    (root / "after.md").write_text(PUBLIC + "# After\n", encoding="utf-8")
    assert wait_for(lambda: has(index, "after.md")) and watcher.running


def test_a_failure_while_indexing_one_batch_does_not_kill_the_watcher(vault, monkeypatch):
    root, index, watcher = vault
    calls = {"n": 0}
    real = index.apply

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated indexing failure")
        return real(*args, **kwargs)

    monkeypatch.setattr(index, "apply", flaky)
    (root / "first.md").write_text(PUBLIC, encoding="utf-8")
    assert wait_for(lambda: calls["n"] >= 1)
    (root / "second.md").write_text(PUBLIC + "# Second\n", encoding="utf-8")
    assert wait_for(lambda: has(index, "second.md")) and watcher.running


def test_stop_ends_the_thread_promptly_and_is_idempotent(tmp_path):
    root = tmp_path / "v"
    root.mkdir()
    watcher = TreeWatcher(root, VaultIndex.build(root, PublishRules()), label="t", debounce_ms=150)
    watcher.start()
    watcher.start()  # a second start is a no-op
    assert wait_for(lambda: watcher.running)
    started = time.monotonic()
    watcher.stop()
    assert time.monotonic() - started < 3 and not watcher.running
    watcher.stop()
    assert [t for t in threading.enumerate() if t.name.startswith("watch-t")] == []


def test_after_stop_nothing_is_indexed_any_more(tmp_path):
    root = tmp_path / "v"
    root.mkdir()
    index = VaultIndex.build(root, PublishRules())
    watcher = TreeWatcher(root, index, label="s", debounce_ms=150)
    watcher.start()
    arm(root, index)
    (root / "while-running.md").write_text(PUBLIC, encoding="utf-8")
    assert wait_for(lambda: has(index, "while-running.md"))
    watcher.stop()
    (root / "after-stop.md").write_text(PUBLIC, encoding="utf-8")
    assert still(lambda: has(index, "after-stop.md"), 1.5)


def test_a_vault_root_that_vanishes_stops_the_watcher_quietly(tmp_path):
    root = tmp_path / "gone"
    root.mkdir()
    watcher = TreeWatcher(root, VaultIndex.build(root, PublishRules()), label="g", debounce_ms=150)
    watcher.start()
    time.sleep(0.3)
    (root).rmdir()
    watcher.stop()  # must not raise or hang whatever state the thread is in
    assert not watcher.running


# --- work avoided: ignored events must cost NOTHING (the visible result alone cannot prove that) --------------------
def spy(index: VaultIndex, monkeypatch) -> dict[str, int]:
    counts = {"apply": 0, "rebuild": 0}
    real_apply, real_rebuild = index.apply, index.rebuild

    def counting_apply(*args, **kwargs):
        counts["apply"] += 1
        return real_apply(*args, **kwargs)

    def counting_rebuild(*args, **kwargs):
        counts["rebuild"] += 1
        return real_rebuild(*args, **kwargs)

    monkeypatch.setattr(index, "apply", counting_apply)
    monkeypatch.setattr(index, "rebuild", counting_rebuild)
    return counts


def test_activity_inside_git_never_triggers_indexing_or_a_full_rescan(vault, monkeypatch):
    """Every commit creates folders under .git/objects: each would otherwise cause a whole-vault rescan."""
    root, index, _ = vault
    counts = spy(index, monkeypatch)
    for name in ("objects", "refs", "logs"):
        (root / ".git" / name / "ab").mkdir(parents=True)
        (root / ".git" / name / "ab" / "cd").write_text("x", encoding="utf-8")
    (root / ".obsidian" / "plugins" / "p").mkdir(parents=True)
    (root / ".obsidian" / "plugins" / "p" / "data.json").write_text("{}", encoding="utf-8")
    (root / "marker.md").write_text(PUBLIC + "# Marker\n", encoding="utf-8")
    assert wait_for(lambda: has(index, "marker.md"))
    assert counts["rebuild"] == 0, "folders created inside .git/.obsidian must not cause a rescan"
    assert counts["apply"] == 1, "only the marker note was applied"


def test_editor_and_atomic_write_temp_files_cost_nothing(vault, monkeypatch):
    root, index, _ = vault
    counts = spy(index, monkeypatch)
    for name in (".osh-1a2b.tmp", "note.md.swp", "draft.md~", ".#lock.md", ".DS_Store", "download.crdownload"):
        (root / name).write_text("x", encoding="utf-8")
    time.sleep(1.2)  # well past the debounce: these must not have produced a batch of their own
    assert counts == {"apply": 0, "rebuild": 0}, counts
    (root / "marker.md").write_text(PUBLIC + "# Marker\n", encoding="utf-8")
    assert wait_for(lambda: has(index, "marker.md"))
    assert counts == {"apply": 1, "rebuild": 0}, counts


def test_a_huge_batch_is_rescanned_once_instead_of_patched_note_by_note(vault, monkeypatch):
    import obsidian_share.sync.watcher as module

    monkeypatch.setattr(module, "MAX_INCREMENTAL", 10)
    root, index, _ = vault
    counts = spy(index, monkeypatch)
    for i in range(40):
        (root / f"bulk{i}.md").write_text(PUBLIC + f"# {i}\n", encoding="utf-8")
    assert wait_for(lambda: all(has(index, f"bulk{i}.md") for i in range(40)))
    assert counts["rebuild"] >= 1
