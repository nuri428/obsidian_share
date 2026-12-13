"""vault kind and wiki folder

Revision ID: 0004
Revises: 0003
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # every existing vault is an Obsidian vault: nothing about how it behaves changes
    with op.batch_alter_table("vaults", schema=None) as batch_op:
        batch_op.add_column(sa.Column("kind", sa.String(16), server_default="obsidian", nullable=False))
        batch_op.add_column(sa.Column("wiki_dir", sa.String(100), server_default="wiki", nullable=False))
        batch_op.create_check_constraint("ck_vaults_kind", "kind IN ('obsidian', 'llm_wiki')")


def downgrade() -> None:
    with op.batch_alter_table("vaults", schema=None) as batch_op:
        batch_op.drop_constraint("ck_vaults_kind", type_="check")
        batch_op.drop_column("wiki_dir")
        batch_op.drop_column("kind")
