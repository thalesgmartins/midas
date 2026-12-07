"""add asymmetric tolerance band columns to assetclass

Revision ID: 0010_add_asymmetric_bands
Revises: 0009_add_rf_fields
Create Date: 2026-12-06 18:05:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_add_asymmetric_bands"
down_revision: str | None = "0009_add_rf_fields"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Adiciona colunas opcionais de banda assimétrica em ``assetclass``."""
    with op.batch_alter_table("assetclass") as batch_op:
        batch_op.add_column(sa.Column("band_down_pp", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("band_up_pp", sa.Float(), nullable=True))


def downgrade() -> None:
    """Remove colunas opcionais de banda assimétrica de ``assetclass``."""
    with op.batch_alter_table("assetclass") as batch_op:
        batch_op.drop_column("band_up_pp")
        batch_op.drop_column("band_down_pp")
