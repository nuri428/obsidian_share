"""Run Alembic migrations programmatically, with a backup of the database file first."""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

log = logging.getLogger(__name__)
MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def _config(url: str) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))  # configparser interpolation
    return config


def head_revision() -> str | None:
    return ScriptDirectory.from_config(_config("sqlite://")).get_current_head()


def current_revision(url: str) -> str | None:
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            return MigrationContext.configure(connection).get_current_revision()
    finally:
        engine.dispose()


def _database_file(url: str) -> Path | None:
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite" or not parsed.database or parsed.database == ":memory:":
        return None
    return Path(parsed.database)


def _backup_sqlite(source: Path, target: Path) -> None:
    """Consistent copy including data still in the WAL (a plain file copy would miss it)."""
    with sqlite3.connect(source) as src, sqlite3.connect(target) as dst:
        src.backup(dst)
    dst.close()
    src.close()


class DatabaseTooNewError(RuntimeError):
    """The database was written by a newer version of this software (an older image was started on it)."""


MAX_BACKUPS = 5


def _knows(revision: str) -> bool:
    try:
        return ScriptDirectory.from_config(_config("sqlite://")).get_revision(revision) is not None
    except Exception:  # noqa: BLE001 - alembic raises several types for an unknown revision
        return False


def upgrade(url: str) -> None:
    """Bring the database to the latest revision. An existing database that is not already
    current is copied to ``<db>.bak-<revision>-<time>`` first (once per revision, the newest
    ``MAX_BACKUPS`` are kept), so a bad migration can be undone. A database that is NEWER than this
    software is refused before anything is written: an older image started on it would otherwise
    back it up again at every restart of a crash loop."""
    file = _database_file(url)
    if file is not None and file.exists() and file.stat().st_size > 0:
        current = current_revision(url)
        if current is not None and not _knows(current):
            raise DatabaseTooNewError(
                f"the database is at revision {current}, which this version ({head_revision()}) does not know: it was written "
                f"by a NEWER release. Start the newer release again, or restore a backup (<db>.bak-*) and keep it"
            )
        if current != head_revision():
            label = current or "unversioned"
            if not any(file.parent.glob(f"{file.name}.bak-{label}-*")):
                backup = file.with_name(f"{file.name}.bak-{label}-{int(time.time())}")
                _backup_sqlite(file, backup)
                log.info("database backed up to %s before migrating", backup.name)
            for stale in sorted(file.parent.glob(f"{file.name}.bak-*"), key=lambda p: p.stat().st_mtime, reverse=True)[MAX_BACKUPS:]:
                stale.unlink(missing_ok=True)
    command.upgrade(_config(url), "head")
