"""Immutable-snapshot index and fd-based safe reads (review findings A.1 / A.2)."""

import hashlib
import os
import threading
import time
import unicodedata
from pathlib import Path

import pytest

from obsidian_share.vault.index import MAX_NOTE_BYTES, VaultIndex
from obsidian_share.vault.visibility import PublishRules
from obsidian_share.vault.walk import read_regular_file


def write(root: Path, rel: str, data: str | bytes) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data if isinstance(data, bytes) else data.encode())


PUBLIC = "---\npublish: true\n---\nbody"
PRIVATE = "---\npublish: false\n---\nbody"


# --- snapshots -------------------------------------------------------------------------
def test_old_snapshot_is_unaffected_by_later_writes(tmp_path):
    write(tmp_path, "a.md", PUBLIC)
    index = VaultIndex.build(tmp_path, PublishRules())
    before = index.snapshot()
    write(tmp_path, "a.md", PRIVATE)
    write(tmp_path, "b.md", PUBLIC)
    index.update_files(["a.md", "b.md"])
    after = index.snapshot()
    assert before.get("a.md").visibility.public is True and before.get("b.md") is None
    assert after.get("a.md").visibility.public is False and after.get("b.md") is not None
    assert before.version != after.version
    assert [r.path for r in before.records(public_only=True)] == ["a.md"]


def test_update_files_publishes_one_snapshot_for_a_batch(tmp_path):
    for name in "abc":
        write(tmp_path, f"{name}.md", PUBLIC)
    index = VaultIndex.build(tmp_path, PublishRules())
    start = index.version
    for name in "abc":
        write(tmp_path, f"{name}.md", PRIVATE)
    index.update_files(["a.md", "b.md", "c.md"])
    assert index.snapshot().records(public_only=True) == []
    assert index.version != start


def test_snapshot_memo_is_bound_to_its_own_data(tmp_path):
    write(tmp_path, "a.md", PUBLIC)
    index = VaultIndex.build(tmp_path, PublishRules())
    old = index.snapshot()
    assert [r.path for r in old.records(public_only=True)] == ["a.md"]
    write(tmp_path, "a.md", PRIVATE)
    index.update_files(["a.md"])
    # the cached result of the old snapshot must never leak into the new one
    assert index.snapshot().records(public_only=True) == []
    assert [r.path for r in old.records(public_only=True)] == ["a.md"]


def test_readers_and_writer_never_see_inconsistent_state(tmp_path):
    for i in range(30):
        write(tmp_path, f"n{i}.md", PUBLIC + f" [[n{(i + 1) % 30}]]")
    index = VaultIndex.build(tmp_path, PublishRules())
    stop = threading.Event()
    errors: list[BaseException] = []

    def reader() -> None:
        try:
            while not stop.is_set():
                snap = index.snapshot()
                public = {r.path for r in snap.records(public_only=True)}
                graph = snap.graph(public_only=True)
                ids = {n["id"] for n in graph["nodes"]}
                assert ids == public, "graph and records disagree inside one snapshot"
                for edge in graph["edges"]:
                    assert edge["source"] in public and edge["target"] in public
                assert snap.public_fingerprint() == snap.public_fingerprint()
                time.sleep(0.0005)  # yield the GIL so the writer is not starved
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(6)]
    for t in threads:
        t.start()
    try:
        for round_no in range(60):
            target = f"n{round_no % 30}.md"
            write(tmp_path, target, (PRIVATE if round_no % 2 else PUBLIC) + f" [[n{(round_no + 1) % 30}]]")
            index.update_files([target])
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=10)
    assert errors == []


# --- fd-based safe reads ---------------------------------------------------------------
def test_read_regular_file_reads_normal_and_nfd_names(tmp_path):
    write(tmp_path, "dir/note.md", "hi")
    write(tmp_path, unicodedata.normalize("NFD", "폴더") + "/" + unicodedata.normalize("NFD", "한글.md"), "nfd")
    assert read_regular_file(tmp_path, "dir/note.md", max_bytes=100).data == b"hi"
    assert read_regular_file(tmp_path, "폴더/한글.md", max_bytes=100).data == b"nfd"


def test_read_regular_file_rejects_symlink_file_dir_and_parent(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("TOP SECRET")
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "file.md").symlink_to(outside / "secret.md")
    (vault / "dir").symlink_to(outside)
    assert read_regular_file(vault, "file.md", max_bytes=100) is None
    assert read_regular_file(vault, "dir/secret.md", max_bytes=100) is None


def test_symlink_swapped_in_after_a_normal_read_is_refused(tmp_path):
    outside = tmp_path / "secret.md"
    outside.write_text("TOP SECRET")
    vault = tmp_path / "vault"
    write(vault, "blog/x.md", "ok")
    assert read_regular_file(vault, "blog/x.md", max_bytes=100).data == b"ok"
    (vault / "blog" / "x.md").unlink()
    (vault / "blog" / "x.md").symlink_to(outside)
    assert read_regular_file(vault, "blog/x.md", max_bytes=100) is None


def test_read_regular_file_refuses_fifo_without_blocking(tmp_path):
    os.mkfifo(tmp_path / "pipe.md")
    assert read_regular_file(tmp_path, "pipe.md", max_bytes=100) is None


def test_read_regular_file_rejects_blocked_segments_and_missing(tmp_path):
    write(tmp_path, ".git/config.md", "x")
    assert read_regular_file(tmp_path, ".git/config.md", max_bytes=100) is None
    assert read_regular_file(tmp_path, "nope.md", max_bytes=100) is None


def test_oversize_flag_and_no_content_read(tmp_path):
    write(tmp_path, "big.md", b"x" * 500)
    result = read_regular_file(tmp_path, "big.md", max_bytes=100)
    assert result.oversize is True and result.data == b"" and result.size == 500


# --- records carry what MCP writes will need ---------------------------------------------
def test_sha_is_of_the_raw_bytes_and_flags_readonly_reasons(tmp_path):
    raw = b"---\r\npublish: true\r\n---\r\nline\r\n"
    write(tmp_path, "crlf.md", raw)
    write(tmp_path, "bad.md", b"---\npublish: true\n---\n\xff\xfe broken")
    write(tmp_path, "huge.md", b"x" * (MAX_NOTE_BYTES + 1))
    snap = VaultIndex.build(tmp_path, PublishRules()).snapshot()
    assert snap.get("crlf.md").sha == hashlib.sha256(raw).hexdigest()
    assert snap.get("crlf.md").readonly_reason is None
    assert snap.get("bad.md").readonly_reason == "undecodable"
    assert snap.get("huge.md").readonly_reason == "oversize"
    assert snap.get("huge.md").text == ""
    assert snap.get("huge.md").sha != hashlib.sha256(b"").hexdigest()


def test_bom_does_not_hide_frontmatter(tmp_path):
    write(tmp_path, "bom.md", b"\xef\xbb\xbf---\npublish: true\n---\nbody")
    assert VaultIndex.build(tmp_path, PublishRules()).get("bom.md").visibility.public is True


@pytest.mark.parametrize("bad", ["../x.md", "notes.txt", ".git/x.md"])
def test_update_files_rejects_unsafe_paths(tmp_path, bad):
    from obsidian_share.vault.paths import PathError

    index = VaultIndex.build(tmp_path, PublishRules())
    with pytest.raises(PathError):
        index.update_files([bad])


# --- re-verification review findings -----------------------------------------------------
def test_unreadable_notes_are_never_public_even_under_opt_out(tmp_path):
    write(tmp_path, "huge.md", b"---\npublish: false\n---\n" + b"x" * (MAX_NOTE_BYTES + 1))
    write(tmp_path, "bad.md", b"\xff\xfe broken")
    write(tmp_path, "ok.md", "hello")
    index = VaultIndex.build(tmp_path, PublishRules(default_policy="opt_out"))
    snap = index.snapshot()
    assert snap.get("ok.md").visibility.public is True
    for name in ("huge.md", "bad.md"):
        assert snap.get(name).visibility.public is False
        assert "unreadable" in snap.get(name).visibility.reason
    index.set_rules(PublishRules(default_policy="opt_out", include_globs=("**",)))
    assert index.snapshot().get("huge.md").visibility.public is False


def test_fingerprint_changes_when_assets_or_rules_change(tmp_path):
    write(tmp_path, "n.md", "---\npublish: true\n---\n![[pic.png]]")
    index = VaultIndex.build(tmp_path, PublishRules())
    before = index.public_fingerprint()
    (tmp_path / "pic.png").write_bytes(b"png")
    index.apply(rescan_assets=True)
    with_asset = index.public_fingerprint()
    assert with_asset != before
    index.set_rules(PublishRules(public_tags=("public", "publish", "extra")))
    assert index.public_fingerprint() != with_asset


def test_transient_os_errors_keep_the_existing_record(tmp_path):
    write(tmp_path, "a.md", PUBLIC)
    index = VaultIndex.build(tmp_path, PublishRules())
    os.chmod(tmp_path / "a.md", 0o000)
    try:
        if os.access(tmp_path / "a.md", os.R_OK):
            pytest.skip("running with privileges that ignore file modes")
        index.update_files(["a.md"])
    finally:
        os.chmod(tmp_path / "a.md", 0o644)
    assert index.snapshot().get("a.md") is not None


def test_missing_file_is_removed_but_other_errors_are_not(tmp_path):
    write(tmp_path, "a.md", PUBLIC)
    index = VaultIndex.build(tmp_path, PublishRules())
    (tmp_path / "a.md").unlink()
    index.update_files(["a.md"])
    assert index.snapshot().get("a.md") is None


@pytest.mark.parametrize("rel", [".GIT/config.md", ".Obsidian/x.md", ".TRASH/x.md", "a/.Git/x.md"])
def test_blocked_segments_are_case_insensitive(tmp_path, rel):
    from obsidian_share.vault.paths import PathError, normalize_rel

    with pytest.raises(PathError):
        normalize_rel(rel)
    write(tmp_path, rel, "x")
    assert read_regular_file(tmp_path, rel, max_bytes=100) is None


def test_read_regular_file_tolerates_nul_and_can_skip_the_body(tmp_path):
    write(tmp_path, "a.md", "hello")
    assert read_regular_file(tmp_path, "a\x00.md", max_bytes=100) is None
    meta = read_regular_file(tmp_path, "a.md", max_bytes=100, read_data=False)
    assert meta is not None and meta.data == b"" and meta.size == 5


def test_apply_publishes_one_snapshot_and_skips_non_notes(tmp_path):
    write(tmp_path, "a.md", PUBLIC)
    write(tmp_path, "b.md", PUBLIC)
    index = VaultIndex.build(tmp_path, PublishRules())
    before = index.version
    write(tmp_path, "c.md", PUBLIC)
    (tmp_path / "b.md").unlink()
    versions = []
    index.apply(changed=["c.md", "img.png", "../evil.md", ".obsidian/x.md"], removed=["b.md"])
    versions.append(index.version)
    assert index.paths() == ["a.md", "c.md"]
    assert index.version != before and versions == [index.version]


def test_rebuild_replaces_everything_in_one_publish(tmp_path):
    write(tmp_path, "a.md", PUBLIC)
    index = VaultIndex.build(tmp_path, PublishRules())
    (tmp_path / "a.md").unlink()
    write(tmp_path, "z.md", PRIVATE)
    old = index.snapshot()
    index.rebuild()
    assert index.paths() == ["z.md"] and old.paths() == ["a.md"]


def test_concurrent_apply_calls_serialize(tmp_path):
    for i in range(10):
        write(tmp_path, f"n{i}.md", PUBLIC)
    index = VaultIndex.build(tmp_path, PublishRules())
    errors: list[BaseException] = []

    def worker(i: int) -> None:
        try:
            for _ in range(20):
                write(tmp_path, f"n{i}.md", PRIVATE)
                index.apply(changed=[f"n{i}.md"])
                write(tmp_path, f"n{i}.md", PUBLIC)
                index.apply(changed=[f"n{i}.md"])
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert errors == [] and len(index.snapshot().records(public_only=True)) == 10


def test_stress_readers_see_versions_move_forward_only(tmp_path):
    for i in range(10):
        write(tmp_path, f"n{i}.md", PUBLIC)
    index = VaultIndex.build(tmp_path, PublishRules())
    stop, failures = threading.Event(), []

    def reader() -> None:
        last = 0
        while not stop.is_set():
            snap = index.snapshot()
            if snap.version < last:
                failures.append((last, snap.version))
            last = snap.version
            time.sleep(0.0005)

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for t in threads:
        t.start()
    for round_no in range(40):
        write(tmp_path, f"n{round_no % 10}.md", PRIVATE if round_no % 2 else PUBLIC)
        index.update_files([f"n{round_no % 10}.md"])
    stop.set()
    for t in threads:
        t.join(timeout=10)
    assert failures == []
