"""Alembic environment (online mode only; the URL is passed programmatically)."""

from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine

from obsidian_share.db.models import Base

config = context.config
target_metadata = Base.metadata


def run_migrations_online() -> None:
    configured = config.get_main_option("sqlalchemy.url")
    if configured is None:
        raise RuntimeError("alembic: sqlalchemy.url is not configured")
    engine = create_engine(configured.replace("%%", "%"))
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, render_as_batch=True)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


run_migrations_online()
