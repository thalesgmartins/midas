"""sprint 7 daily briefing table

Revision ID: 0012_sprint7_daily_briefing
Revises: 0011_sprint6_hierarchy_and_decision_snapshot
Create Date: 2026-12-16 21:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012_sprint7_daily_briefing"
down_revision: str | None = "0011_sprint6_hierarchy_and_decision_snapshot"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Cria a tabela ``dailybriefing`` para análise diária da carteira por IA."""
    op.create_table(
        "dailybriefing",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("ref_date", sa.Date(), nullable=False),
        sa.Column("summary_md", sa.String(), nullable=False),
        sa.Column("highlights_json", sa.String(), nullable=False, server_default="[]"),
        sa.Column("provider", sa.String(), nullable=False, server_default=""),
        sa.Column("model", sa.String(), nullable=False, server_default=""),
        sa.Column("sent_telegram", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_dailybriefing_ref_date",
        "dailybriefing",
        ["ref_date"],
        unique=True,
    )


def downgrade() -> None:
    """Remove a tabela ``dailybriefing`` e seu índice único."""
    op.drop_index("ix_dailybriefing_ref_date", table_name="dailybriefing")
    op.drop_table("dailybriefing")
