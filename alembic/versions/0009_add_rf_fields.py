"""add fixed income cost and indexation fields to asset

Revision ID: 0009_add_rf_fields
Revises: 0008_add_ledger_and_snapshots
Create Date: 2026-12-06 16:15:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009_add_rf_fields"
down_revision: str | None = "0008_add_ledger_and_snapshots"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Adiciona colunas de principal e indexação de renda fixa em ``asset``."""
    with op.batch_alter_table("asset") as batch_op:
        batch_op.add_column(sa.Column("principal_cost", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("rf_indexer", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("rf_rate_pct", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("rf_start_date", sa.Date(), nullable=True))


def downgrade() -> None:
    """Remove colunas de principal e indexação de renda fixa de ``asset``."""
    with op.batch_alter_table("asset") as batch_op:
        batch_op.drop_column("rf_start_date")
        batch_op.drop_column("rf_rate_pct")
        batch_op.drop_column("rf_indexer")
        batch_op.drop_column("principal_cost")
