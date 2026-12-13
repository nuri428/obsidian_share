"""Operations behaviour found by the 0.1.0 deployment review: origins, logging, upgrades, shutdown."""

import logging
import threading
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from obsidian_share.core.config import AppSettings
from obsidian_share.core.logging import FORMAT, configure_logging
from obsidian_share.core.version import PRODUCT_VERSION, render_fingerprint
from obsidian_share.db import migrate
from obsidian_share.sync.gitcmd import GitError, GitRunner

KEY = "k3Jx9Zq1Vw7Lm2Rt8Nb5Hc4Ds6Gf0Aa-pYe_UiOo"


def settings(**overrides) -> AppSettings:
    return AppSettings(_env_file=None, secret_key=KEY, **overrides)


# --- origins ---------------------------------------------------------------------------------------------------------------
def test_a_loopback_base_url_also_accepts_its_loopback_aliases_but_a_real_domain_accepts_only_itself():
    local = settings(base_url="http://localhost:8000")
    assert local.allowed_origins == ("http://localhost:8000", "http://127.0.0.1:8000", "http://[::1]:8000")
    assert "127.0.0.1:8000" in local.allowed_hosts
    assert settings(base_url="https://vault.example.com").allowed_origins == ("https://vault.example.com",)
    assert settings(base_url="http://192.168.1.5:8000").allowed_origins == ("http://192.168.1.5:8000",), "a LAN address is not an alias of anything"


def test_extra_origins_are_allowed_besides_base_url_without_duplicates_and_feed_the_host_list():
    funnel = settings(
        base_url="https://box.tail1.ts.net",
        extra_origins="https://box.tail1.ts.net:8443/, http://100.1.2.3:8000 ,https://box.tail1.ts.net",
    )
    assert funnel.allowed_origins == ("https://box.tail1.ts.net", "https://box.tail1.ts.net:8443", "http://100.1.2.3:8000")
    assert funnel.allowed_hosts == ("box.tail1.ts.net", "box.tail1.ts.net:8443", "100.1.2.3:8000")
    assert settings(base_url="https://vault.example.com").allowed_origins == ("https://vault.example.com",), "unset adds nothing"
    assert funnel.cookie_secure is True, "the cookie policy still follows BASE_URL, not the extras"


@pytest.mark.parametrize("value", ["box.tail1.ts.net", "ftp://box", "https://box/admin", "https://box?x=1", "https://", "https://a b"])
def test_an_extra_origin_must_be_a_bare_http_origin(value):
    with pytest.raises(ValidationError, match="EXTRA_ORIGINS"):
        settings(extra_origins=value)


# --- configuration is checked at start-up, with the variable's own name -------------------------------------------------------
@pytest.mark.parametrize("value", ["caddy", "10.0.0.1, proxy.internal", "999.1.1.1", "10.0.0.0/99"])
def test_trusted_proxies_must_be_addresses_or_ranges_not_host_names(value):
    with pytest.raises(ValidationError, match="TRUSTED_PROXIES"):
        settings(trusted_proxies=value)


def test_trusted_proxies_accepts_addresses_and_ranges():
    assert settings(trusted_proxies="172.30.0.2, 10.0.0.0/8, ::1").trusted_proxies


def test_log_level_is_normalised_and_checked():
    assert settings(log_level="warning").log_level == "WARNING"
    with pytest.raises(ValidationError, match="LOG_LEVEL"):
        settings(log_level="chatty")


def test_every_log_line_has_a_time_a_level_and_a_logger_name(capsys):
    configure_logging("INFO")
    logging.getLogger("obsidian_share.demo").warning("something happened")
    logging.getLogger("obsidian_share.demo").debug("not shown at INFO")
    err = capsys.readouterr().err
    assert "WARNING obsidian_share.demo: something happened" in err and "not shown" not in err
    assert FORMAT.startswith("%(asctime)s %(levelname)s %(name)s")


# --- one product version, and a fingerprint of what the site renders ---------------------------------------------------------
def test_the_render_fingerprint_changes_with_a_template_or_a_static_file(tmp_path):
    (tmp_path / "templates").mkdir()
    (tmp_path / "static").mkdir()
    (tmp_path / "templates" / "note.html").write_text("<p>v1</p>", encoding="utf-8")
    (tmp_path / "static" / "app.css").write_text("a{}", encoding="utf-8")
    first = render_fingerprint(tmp_path)
    assert render_fingerprint(tmp_path) == first
    (tmp_path / "templates" / "note.html").write_text("<p>v2</p>", encoding="utf-8")
    assert render_fingerprint(tmp_path) != first
    assert PRODUCT_VERSION and PRODUCT_VERSION != "0+unknown", "the installed package reports its own version"


# --- database upgrades ----------------------------------------------------------------------------------------------------------
def _database_at(tmp_path: Path, revision: str) -> tuple[str, Path]:
    from alembic import command

    file = tmp_path / "app.db"
    url = f"sqlite:///{file}"
    command.upgrade(migrate._config(url), revision)
    return url, file


def test_a_database_from_a_newer_release_is_refused_before_anything_is_written(tmp_path):
    import sqlite3

    url, file = _database_at(tmp_path, "head")
    with sqlite3.connect(file) as connection:
        connection.execute("UPDATE alembic_version SET version_num = '0099'")
    with pytest.raises(migrate.DatabaseTooNewError, match="NEWER"):
        migrate.upgrade(url)
    assert not list(tmp_path.glob("app.db.bak-*")), "a crash loop must not fill the disk with backups"


def test_an_upgrade_is_backed_up_before_it_runs_and_only_the_newest_backups_are_kept(tmp_path, monkeypatch):
    import itertools

    from alembic import command

    ticks = itertools.count(1_700_000_000)  # every call is a new second: two backups could never overwrite each other
    monkeypatch.setattr(migrate.time, "time", lambda: next(ticks))
    url, _file = _database_at(tmp_path, "0002")
    migrate.upgrade(url)
    assert len(list(tmp_path.glob("app.db.bak-0002-*"))) == 1, "backed up before the upgrade"
    assert not list(tmp_path.glob(".app.db.backup-*")), "the temporary copy is gone"
    for index in range(8):
        (tmp_path / f"app.db.bak-old{index}-{index}").write_bytes(b"x")
    command.downgrade(migrate._config(url), "0001")
    migrate.upgrade(url)
    assert len(list(tmp_path.glob("app.db.bak-*"))) == migrate.MAX_BACKUPS, "exactly the newest ones remain"


def test_a_restored_database_with_new_data_gets_its_own_backup_even_at_a_revision_that_was_backed_up_before(tmp_path, monkeypatch):
    import itertools
    import sqlite3

    ticks = itertools.count(1_700_000_000)
    monkeypatch.setattr(migrate.time, "time", lambda: next(ticks))
    _url, file = _database_at(tmp_path, "0002")
    migrate._backup_once(file, "0002")
    migrate._backup_once(file, "0002")
    assert len(list(tmp_path.glob("app.db.bak-0002-*"))) == 1, "the same unchanged database is copied once (a crash loop)"
    with sqlite3.connect(file) as connection:
        connection.execute("CREATE TABLE operator_notes (text TEXT)")
        connection.execute("INSERT INTO operator_notes VALUES ('data written after the first backup')")
    migrate._backup_once(file, "0002")
    assert len(list(tmp_path.glob("app.db.bak-0002-*"))) == 2, "new data: a new recovery point, not a skipped one"


def test_an_interrupted_backup_never_passes_for_one(tmp_path, monkeypatch):
    _url, file = _database_at(tmp_path, "0002")

    def fail_halfway(source, target):
        target.write_bytes(b"half a database")
        raise OSError("disk full (simulated)")

    monkeypatch.setattr(migrate, "_backup_sqlite", fail_halfway)
    with pytest.raises(OSError, match="disk full"):
        migrate._backup_once(file, "0002")
    assert not list(tmp_path.glob("app.db.bak-*")) and not list(tmp_path.glob(".app.db.backup-*")), "no partial file is left to be mistaken for a backup"
    monkeypatch.undo()
    migrate._backup_once(file, "0002")
    assert len(list(tmp_path.glob("app.db.bak-0002-*"))) == 1, "and the next attempt is not blocked by the failed one"


# --- git commands can be stopped at shutdown ---------------------------------------------------------------------------------
def test_a_running_git_command_is_stopped_when_the_server_shuts_down(tmp_path):
    runner = GitRunner(home=tmp_path / "home")
    outcome: list[object] = []

    def slow() -> None:
        started = time.monotonic()
        try:
            runner.run(None, "-c", "alias.slow=!sleep 30", "slow", timeout=60, interruptible=True)
        except GitError as exc:
            outcome.append((str(exc), time.monotonic() - started))

    worker = threading.Thread(target=slow)
    worker.start()
    deadline = time.monotonic() + 5
    while not runner._running and time.monotonic() < deadline:
        time.sleep(0.02)
    time.sleep(0.3)  # git is running its alias; stopping a command that has only just been spawned is the next test
    assert runner.abort_running() == 1
    worker.join(timeout=10)
    assert not worker.is_alive(), "the command ended instead of running its 30 seconds"
    assert outcome and outcome[0][1] < 10 and "shutting down" in outcome[0][0]


def test_aborting_git_commands_does_not_poison_the_runner_for_later_commands(tmp_path):
    """A vault can be switched off and on again: the SAME runner must work afterwards."""
    runner = GitRunner(home=tmp_path / "home")
    assert runner.abort_running() == 0  # nothing running
    assert runner.run(None, "--version").returncode == 0


def test_a_command_whose_process_group_does_not_exist_yet_is_still_stopped(tmp_path, monkeypatch):
    """Popen has returned but the child has not made its own process group yet: killpg finds nothing, so the
    runner must signal the child directly."""
    from obsidian_share.sync import gitcmd

    def no_such_group(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(gitcmd.os, "killpg", no_such_group)
    runner = GitRunner(home=tmp_path / "home")
    results: list[str] = []

    def slow() -> None:
        try:
            runner.run(None, "-c", "alias.slow=!sleep 30", "slow", timeout=60, interruptible=True)
        except GitError as exc:
            results.append(str(exc))

    worker = threading.Thread(target=slow)
    worker.start()
    while not runner._running:
        time.sleep(0.001)
    runner.abort_running()  # at once: git has not spawned anything yet, only its own process needs to go
    worker.join(timeout=10)
    assert not worker.is_alive() and results and "shutting down" in results[0]


# --- what an operator is told when a clone fails ------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "stderr,expected",
    [
        ("fatal: Remote branch release not found in upstream origin", "'release' 브랜치가 없습니다"),
        ("remote: Repository not found.\nfatal: repository 'https://x/y.git/' not found", "저장소를 찾을 수 없습니다"),
        ("fatal: 'nowhere' does not appear to be a git repository", "저장소를 찾을 수 없습니다"),
        ("fatal: Authentication failed for 'https://x/y.git/'", "인증에 실패했습니다"),
        ("fatal: unable to access 'https://x/y.git/': Could not resolve host: x", "연결할 수 없습니다"),
        ("fatal: something nobody has seen before", "서버 로그"),
    ],
)
def test_a_failed_clone_names_the_cause_an_operator_can_act_on(stderr, expected):
    from obsidian_share.vault.source import describe_clone_failure

    message = describe_clone_failure(stderr, "release")
    assert expected in message
    assert "fatal" not in message and "https://" not in message, "git's own text (hosts, paths) never reaches the page"


def test_a_backup_that_is_not_a_usable_database_is_refused_and_never_kept(tmp_path, monkeypatch):
    _url, file = _database_at(tmp_path, "0002")

    def writes_garbage(source, target):
        target.write_bytes(b"this is not an sqlite database " * 40)

    monkeypatch.setattr(migrate, "_backup_sqlite", writes_garbage)
    with pytest.raises(Exception, match="not a database|malformed|integrity"):
        migrate._backup_once(file, "0002")
    assert not list(tmp_path.glob("app.db.bak-*")) and not list(tmp_path.glob(".app.db.backup-*"))
