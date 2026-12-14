"""Testes da migração Alembic 0011 e da coleta silenciosa DecisionSnapshot."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import orjson
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import Session, create_engine, select

from app.database.models import (
    Asset,
    AssetClass,
    AssetFundamentals,
    AssetType,
    DecisionSnapshot,
    PricePoint,
    Transaction,
    TransactionType,
)
from app.database.session import engine
from app.main import app
from app.services import importer, ledger, pluggy_sync, portfolio
from app.services.rebalance import Buy, ClassReport, Plan


def test_alembic_0011_upgrade_downgrade_and_asset_type_inference(
    tmp_path: Path,
) -> None:
    """Migração 0011 infere asset_type, cria parent_id/decisionsnapshot e reverte."""
    db_file = tmp_path / "mig_test.db"
    db_url = f"sqlite:///{db_file}"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)

    with patch("app.core.config.DATABASE_URL", db_url):
        command.upgrade(cfg, "0010_add_asymmetric_bands")

        temp_engine = create_engine(db_url)
        with temp_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO assetclass "
                    "(id, name, target_pct, band_pp, band_mode, sort_order) "
                    "VALUES "
                    "(1, 'Ações', 25.0, 5.0, 'pp', 1), "
                    "(2, 'FIIs', 25.0, 5.0, 'pp', 2), "
                    "(3, 'Renda Fixa', 25.0, 5.0, 'pp', 3), "
                    "(4, 'Exterior', 25.0, 5.0, 'pp', 4)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO asset "
                    "(ticker, asset_class_id, segment, quantity, avg_price, "
                    "current_price, divisible, balance, weight, status, notes) VALUES "
                    "('PETR4', 1, '', 10, 30, 35, 0, 0, 1, 'ATIVO', ''), "
                    "('HGLG11', 2, '', 5, 150, 155, 0, 0, 1, 'ATIVO', ''), "
                    "('LFTB11', 3, '', 4, 100, 102, 0, 0, 1, 'ATIVO', ''), "
                    "('AAPL34', 4, '', 3, 40, 45, 0, 0, 1, 'ATIVO', ''), "
                    "('CDB INTER', 3, '', 0, 0, 0, 1, 500, 1, 'ATIVO', '')"
                )
            )

        command.upgrade(cfg, "0011_sprint6_hierarchy_and_decision_snapshot")

        with sqlite3.connect(db_file) as sql_conn:
            inferred = dict(
                sql_conn.execute("SELECT ticker, asset_type FROM asset").fetchall()
            )
            cls_cols = [
                row[1]
                for row in sql_conn.execute("PRAGMA table_info(assetclass)").fetchall()
            ]
            snap_cols = [
                row[1]
                for row in sql_conn.execute(
                    "PRAGMA table_info(decisionsnapshot)"
                ).fetchall()
            ]

        assert inferred == {
            "PETR4": "acao",
            "HGLG11": "fii",
            "LFTB11": "etf",
            "AAPL34": "bdr",
            "CDB INTER": "rf_titulo",
        }
        assert "parent_id" in cls_cols
        assert "transaction_id" in snap_cols
        assert "portfolio_sharpe_at_trade" in snap_cols

        command.downgrade(cfg, "0010_add_asymmetric_bands")
        with sqlite3.connect(db_file) as sql_conn:
            asset_cols = [
                row[1]
                for row in sql_conn.execute("PRAGMA table_info(asset)").fetchall()
            ]
            cls_cols_after = [
                row[1]
                for row in sql_conn.execute("PRAGMA table_info(assetclass)").fetchall()
            ]
            snap_exists = sql_conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name='decisionsnapshot'"
            ).fetchall()

        assert "asset_type" not in asset_cols
        assert "parent_id" not in cls_cols_after
        assert snap_exists == []
        temp_engine.dispose()


def test_decision_snapshot_anti_lookahead_sources_and_resilience() -> None:
    """Valida coleta 1:1, fontes, idempotência, anti-look-ahead e não-aborto."""
    today_brt = datetime.now(ledger.BRT).date()
    old_date = today_brt - timedelta(days=30)
    future_date = today_brt + timedelta(days=5)

    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0, sort_order=1)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None

        bbas = Asset(
            ticker="BBAS3",
            asset_class_id=cls.id,
            asset_type=AssetType.ACAO,
            quantity=10.0,
            avg_price=24.0,
            current_price=25.0,
        )
        session.add(bbas)
        session.commit()
        session.refresh(bbas)
        assert bbas.id is not None
        session.add(
            AssetFundamentals(
                asset_id=bbas.id,
                lpa=5.0,
                vpa=25.0,
                pl=5.0,
                roe=0.20,
                payout=0.40,
                div_12m=2.5,
                div_avg_5y=2.4,
            )
        )
        # Benchmarks passados, atuais e futuros (futuro jamais pode vazar)
        for delta, close_ibov, close_cdi in (
            (-35, 118000.0, 100.0),
            (-2, 125000.0, 102.0),
            (0, 126500.0, 102.5),
            (5, 999999.0, 999.0),
        ):
            d_ref = today_brt + timedelta(days=delta)
            session.add(PricePoint(ticker="^BVSP", ref_date=d_ref, close=close_ibov))
            session.add(PricePoint(ticker="^CDI", ref_date=d_ref, close=close_cdi))
            session.add(PricePoint(ticker="BBAS3", ref_date=d_ref, close=25.0))
        session.commit()

        # 1) Transação retroativa (30d atrás) -> benchmarks ok, campos vivos None
        tx_old = Transaction(
            external_id="old-buy",
            ticker="BBAS3",
            asset_class="Ações",
            tx_type=TransactionType.BUY,
            trade_date=old_date,
            quantity=10.0,
            unit_price=24.0,
            total_amount=240.0,
            fees=0.0,
            source="b3_extrato",
            created_at=datetime.now(UTC),
        )
        # 2) Transação não BUY/SELL (DEPOSIT) -> não cria DecisionSnapshot
        tx_dep = Transaction(
            external_id="rf-dep",
            ticker="CDB",
            asset_class="Renda Fixa",
            tx_type=TransactionType.DEPOSIT,
            trade_date=today_brt,
            quantity=0.0,
            unit_price=0.0,
            total_amount=100.0,
            fees=0.0,
            source="manual",
            created_at=datetime.now(UTC),
        )
        session.add_all([tx_old, tx_dep])
        session.flush()

        snap_old = ledger.record_decision_snapshot(session, tx_old, "b3")
        snap_old_dup = ledger.record_decision_snapshot(session, tx_old, "b3")
        snap_dep = ledger.record_decision_snapshot(session, tx_dep, "manual")
        session.commit()

        assert snap_old is not None and snap_old is snap_old_dup
        assert snap_dep is None
        assert snap_old.bench_ibov_close == pytest.approx(118000.0)
        assert snap_old.bench_cdi_idx == pytest.approx(100.0)
        assert snap_old.valuation_status is None
        assert snap_old.consensus_ceiling is None
        assert snap_old.class_diff_pp is None
        assert snap_old.portfolio_sharpe_at_trade is None
        assert snap_old.expected_dy_pct is None

        # 3) apply_contribution_plan cria transação recente ("rebalance_engine")
        plan = Plan(
            amount=50.0,
            total_before=250.0,
            total_after=300.0,
            classes=[
                ClassReport(
                    "Ações", 250.0, 100.0, 100.0, 5.0, "pp", 95.0, 105.0, 300.0, 50.0
                )
            ],
            buys=[Buy("BBAS3", "Ações", units=2, price=25.0, amount=50.0)],
            excluded=[],
            leftover=0.0,
        )
        assert portfolio.apply_contribution_plan(session, plan) == 1
        snap_reb = session.exec(
            select(DecisionSnapshot).where(
                DecisionSnapshot.decision_source == "rebalance_engine"
            )
        ).first()
        assert snap_reb is not None
        assert snap_reb.bench_ibov_close == pytest.approx(126500.0)
        assert snap_reb.bench_ibov_close != pytest.approx(999999.0)
        assert snap_reb.valuation_status == "barato"
        assert snap_reb.consensus_ceiling is not None
        assert snap_reb.margin_of_safety_pct is not None
        assert snap_reb.expected_dy_pct == pytest.approx(10.0)
        assert snap_reb.class_diff_pp == pytest.approx(0.0)
        assert future_date > today_brt

    # 4) Rota web manual cria DecisionSnapshot com decision_source="manual"
    with TestClient(app) as client:
        resp = client.post(
            "/evolucao/transacoes",
            data={
                "tx_type": "sell",
                "ticker": "BBAS3",
                "asset_class": "Ações",
                "trade_date": today_brt.isoformat(),
                "quantity": "1",
                "unit_price": "26.00",
                "fees": "0",
                "total_amount": "26.00",
            },
        )
        assert resp.status_code == 200

    with Session(engine) as session:
        snap_manual = session.exec(
            select(DecisionSnapshot).where(DecisionSnapshot.decision_source == "manual")
        ).first()
        assert snap_manual is not None
        assert snap_manual.exec_price == pytest.approx(26.0)

        # 5) Falha interna em snapshot nunca aborta transação
        tx_resilient = Transaction(
            external_id="resilient-buy",
            ticker="BBAS3",
            asset_class="Ações",
            tx_type=TransactionType.BUY,
            trade_date=today_brt,
            quantity=1.0,
            unit_price=25.0,
            total_amount=25.0,
            fees=0.0,
            source="manual",
            created_at=datetime.now(UTC),
        )
        session.add(tx_resilient)
        session.flush()
        with patch(
            "app.services.ledger._benchmark_close_at_or_before",
            side_effect=RuntimeError("boom"),
        ):
            assert (
                ledger.record_decision_snapshot(session, tx_resilient, "manual") is None
            )
        session.commit()
        assert (
            session.exec(
                select(Transaction).where(Transaction.external_id == "resilient-buy")
            ).first()
            is not None
        )

    # 6) Pluggy sync cria DecisionSnapshot ("pluggy") e B3 importa ("b3")
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth":
            return httpx.Response(200, content=orjson.dumps({"apiKey": "k-snap"}))
        if request.url.path == "/investments":
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "totalPages": 1,
                        "results": [
                            {
                                "id": "inv-bbas",
                                "type": "EQUITY",
                                "subtype": "STOCK",
                                "code": "BBAS3",
                                "quantity": 12,
                                "unitPrice": 25.0,
                                "value": 300.0,
                                "balance": 300.0,
                                "status": "ACTIVE",
                            }
                        ],
                    }
                ),
            )
        if request.url.path == "/investments/inv-bbas/transactions":
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "results": [
                            {
                                "id": "pluggy-snap-tx",
                                "type": "BUY",
                                "quantity": 1,
                                "value": 25.5,
                                "amount": 25.5,
                                "netAmount": 25.5,
                                "tradeDate": f"{today_brt.isoformat()}T00:00:00.000Z",
                            }
                        ]
                    }
                ),
            )
        return httpx.Response(404)

    with (
        patch("app.core.config.PLUGGY_CLIENT_ID", "cli-1"),
        patch("app.core.config.PLUGGY_CLIENT_SECRET", "sec-1"),
        patch("app.core.config.PLUGGY_ITEM_ID", "item-snap"),
        Session(engine) as session,
    ):
        pluggy_sync.sync_from_pluggy(session, transport=httpx.MockTransport(handler))
        snap_pluggy = session.exec(
            select(DecisionSnapshot).where(DecisionSnapshot.decision_source == "pluggy")
        ).first()
        assert snap_pluggy is not None

        b3_csv = (
            "Data;Movimentação;Produto;Quantidade;Preço unitário;Valor da Operação\n"
            f"{old_date.strftime('%d/%m/%Y')};Compra;ITUB4;2;30,00;60,00\n"
        ).encode()
        res = importer.import_b3_ledger_file(session, b3_csv, "mov.csv")
        assert res.transactions_added == 1
        snap_b3 = session.exec(
            select(DecisionSnapshot).where(DecisionSnapshot.decision_source == "b3")
        ).all()
        assert len(snap_b3) >= 1
