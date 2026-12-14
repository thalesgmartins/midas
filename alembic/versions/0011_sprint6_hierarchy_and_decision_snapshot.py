"""sprint 6 hierarchy (parent_id, asset_type) and decision snapshot

Revision ID: 0011_sprint6_hierarchy_and_decision_snapshot
Revises: 0010_add_asymmetric_bands
Create Date: 2026-12-13 23:05:00
"""

import unicodedata
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011_sprint6_hierarchy_and_decision_snapshot"
down_revision: str | None = "0010_add_asymmetric_bands"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KNOWN_ETF_TICKERS = frozenset(
    {
        "SMAL11",
        "SMALL11",
        "SPXI11",
        "SPXR11",
        "NASD11",
        "XINA11",
        "BOVA11",
        "BOVB11",
        "IVVB11",
        "WRLD11",
        "DIVO11",
        "NDIV11",
        "HASH11",
        "QBTC11",
        "QETH11",
        "XFIX11",
        "BOVV11",
        "ECOO11",
        "FIND11",
        "MATB11",
        "GOLD11",
        "FIXA11",
        "IMAB11",
        "IRFM11",
        "LFTB11",
        "LFTS11",
        "B5P211",
        "TECE11",
        "EURP11",
        "ACWI11",
        "PIBB11",
        "BRAX11",
        "USDB11",
        "UTEC11",
        "CHIP11",
        "BITI11",
    }
)


def _fold(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in norm if not unicodedata.combining(ch)).lower().strip()


def _infer_asset_type(ticker: str, divisible: bool, class_name: str) -> str:
    if divisible:
        return "rf_titulo"
    clean_tk = (ticker or "").strip().upper()
    cls = _fold(class_name)
    if clean_tk in _KNOWN_ETF_TICKERS or "etf" in cls:
        return "etf"
    if clean_tk.endswith(("34", "35")) or "bdr" in cls:
        return "bdr"
    if clean_tk.endswith("11") or any(
        tok in cls for tok in ("fii", "fundo imob", "fundos imob", "fiagro")
    ):
        return "fii"
    if "cripto" in cls or "crypto" in cls:
        return "cripto"
    if "renda fixa" in cls:
        return "rf_titulo"
    if "fundo" in cls:
        return "fundo"
    return "acao"


def upgrade() -> None:
    """Adiciona ``parent_id`` em ``assetclass``, ``asset_type`` em ``asset`` e
    cria tabela ``decisionsnapshot``."""
    with op.batch_alter_table("assetclass") as batch_op:
        batch_op.add_column(sa.Column("parent_id", sa.Integer(), nullable=True))
        batch_op.create_index("ix_assetclass_parent_id", ["parent_id"], unique=False)
        batch_op.create_foreign_key(
            "fk_assetclass_parent_id", "assetclass", ["parent_id"], ["id"]
        )

    with op.batch_alter_table("asset") as batch_op:
        batch_op.add_column(
            sa.Column(
                "asset_type",
                sa.String(),
                nullable=False,
                server_default="acao",
            )
        )

    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT a.id, a.ticker, a.divisible, c.name "
            "FROM asset a LEFT JOIN assetclass c ON a.asset_class_id = c.id"
        )
    ).fetchall()
    for row in rows:
        asset_id, ticker, divisible, class_name = row[0], row[1], bool(row[2]), row[3]
        inferred = _infer_asset_type(ticker or "", divisible, class_name or "")
        bind.execute(
            sa.text("UPDATE asset SET asset_type = :atype WHERE id = :id"),
            {"atype": inferred, "id": asset_id},
        )

    op.create_table(
        "decisionsnapshot",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("transaction_id", sa.Integer(), nullable=False),
        sa.Column("decision_source", sa.String(), nullable=False),
        sa.Column("exec_price", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("valuation_status", sa.String(), nullable=True),
        sa.Column("consensus_ceiling", sa.Float(), nullable=True),
        sa.Column("margin_of_safety_pct", sa.Float(), nullable=True),
        sa.Column("class_diff_pp", sa.Float(), nullable=True),
        sa.Column("bench_cdi_idx", sa.Float(), nullable=True),
        sa.Column("bench_ibov_close", sa.Float(), nullable=True),
        sa.Column("bench_ifix_close", sa.Float(), nullable=True),
        sa.Column("portfolio_sharpe_at_trade", sa.Float(), nullable=True),
        sa.Column("expected_dy_pct", sa.Float(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["transaction_id"], ["transaction.id"]),
    )
    op.create_index(
        "ix_decisionsnapshot_transaction_id",
        "decisionsnapshot",
        ["transaction_id"],
        unique=True,
    )
    op.create_index(
        "ix_decisionsnapshot_decision_source",
        "decisionsnapshot",
        ["decision_source"],
        unique=False,
    )


def downgrade() -> None:
    """Reverte ``decisionsnapshot``, ``asset.asset_type`` e ``assetclass.parent_id``."""
    op.drop_index("ix_decisionsnapshot_decision_source", table_name="decisionsnapshot")
    op.drop_index("ix_decisionsnapshot_transaction_id", table_name="decisionsnapshot")
    op.drop_table("decisionsnapshot")

    with op.batch_alter_table("asset") as batch_op:
        batch_op.drop_column("asset_type")

    with op.batch_alter_table("assetclass") as batch_op:
        batch_op.drop_constraint("fk_assetclass_parent_id", type_="foreignkey")
        batch_op.drop_index("ix_assetclass_parent_id")
        batch_op.drop_column("parent_id")
