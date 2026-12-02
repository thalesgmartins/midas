"""add ledger tables (transaction, incomeevent, portfoliosnapshot)

Revision ID: 0008_add_ledger_and_snapshots
Revises: 0007_add_market_events
Create Date: 2026-12-02 00:45:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008_add_ledger_and_snapshots"
down_revision: str | None = "0007_add_market_events"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "transaction",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("external_id", sa.String(), nullable=True),
        sa.Column("ticker", sa.String(), nullable=False),
        sa.Column("asset_class", sa.String(), nullable=False, server_default=""),
        sa.Column("tx_type", sa.String(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("quantity", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("unit_price", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("total_amount", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("fees", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("source", sa.String(), nullable=False, server_default="manual"),
        sa.Column("notes", sa.String(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_transaction_external_id", "transaction", ["external_id"], unique=True
    )
    op.create_index("ix_transaction_ticker", "transaction", ["ticker"], unique=False)
    op.create_index(
        "ix_transaction_trade_date", "transaction", ["trade_date"], unique=False
    )

    op.create_table(
        "incomeevent",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("external_id", sa.String(), nullable=True),
        sa.Column("ticker", sa.String(), nullable=False),
        sa.Column("income_type", sa.String(), nullable=False),
        sa.Column("pay_date", sa.Date(), nullable=False),
        sa.Column("net_amount", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("source", sa.String(), nullable=False, server_default="manual"),
        sa.Column("notes", sa.String(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_incomeevent_external_id", "incomeevent", ["external_id"], unique=True
    )
    op.create_index("ix_incomeevent_ticker", "incomeevent", ["ticker"], unique=False)
    op.create_index(
        "ix_incomeevent_pay_date", "incomeevent", ["pay_date"], unique=False
    )

    op.create_table(
        "portfoliosnapshot",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("ref_date", sa.Date(), nullable=False),
        sa.Column("total_value", sa.Float(), nullable=False),
        sa.Column("net_flow", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("quota_value", sa.Float(), nullable=False, server_default="100.0"),
        sa.Column("income_received", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_portfoliosnapshot_ref_date",
        "portfoliosnapshot",
        ["ref_date"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_portfoliosnapshot_ref_date", table_name="portfoliosnapshot")
    op.drop_table("portfoliosnapshot")

    op.drop_index("ix_incomeevent_pay_date", table_name="incomeevent")
    op.drop_index("ix_incomeevent_ticker", table_name="incomeevent")
    op.drop_index("ix_incomeevent_external_id", table_name="incomeevent")
    op.drop_table("incomeevent")

    op.drop_index("ix_transaction_trade_date", table_name="transaction")
    op.drop_index("ix_transaction_ticker", table_name="transaction")
    op.drop_index("ix_transaction_external_id", table_name="transaction")
    op.drop_table("transaction")
