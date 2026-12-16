"""Testes de integração da API JSON v1 e da autenticação Bearer token."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.database.models import (
    Asset,
    AssetClass,
    AssetFundamentals,
    AssetStatus,
    BandMode,
    MarketEvent,
    PricePoint,
    Transaction,
    TransactionType,
    WatchlistAsset,
)
from app.database.session import engine
from app.main import app


def _seed_sample_portfolio() -> None:
    """Popula carteira mínima isolada para testar todos os endpoints v1."""
    with Session(engine) as session:
        cls_acoes = AssetClass(
            name="Ações",
            target_pct=50.0,
            band_pp=5.0,
            band_mode=BandMode.PP,
            sort_order=1,
        )
        cls_rf = AssetClass(
            name="Renda Fixa",
            target_pct=50.0,
            band_pp=5.0,
            band_mode=BandMode.PP,
            sort_order=2,
        )
        session.add(cls_acoes)
        session.add(cls_rf)
        session.commit()
        session.refresh(cls_acoes)
        session.refresh(cls_rf)
        assert cls_acoes.id is not None
        assert cls_rf.id is not None

        bbas = Asset(
            ticker="BBAS3",
            asset_class_id=cls_acoes.id,
            segment="Bancos",
            quantity=100.0,
            avg_price=24.0,
            current_price=25.0,
            divisible=False,
            weight=1.0,
            status=AssetStatus.ATIVO,
            price_updated_at=datetime.now(UTC),
        )
        cdb = Asset(
            ticker="CDB - Inter - Pós-Fixado - 100% CDI",
            asset_class_id=cls_rf.id,
            segment="Renda Fixa · Pós-fixado",
            divisible=True,
            balance=7500.0,
            weight=1.0,
            status=AssetStatus.ATIVO,
        )
        session.add(bbas)
        session.add(cdb)
        session.commit()
        session.refresh(bbas)
        assert bbas.id is not None

        session.add(
            AssetFundamentals(
                asset_id=bbas.id,
                lpa=6.0,
                vpa=30.0,
                pl=4.17,
                pvp=0.83,
                roe=0.20,
                payout=0.40,
                div_12m=2.40,
                div_avg_5y=2.10,
                updated_at=datetime.now(UTC),
            )
        )
        session.add(
            WatchlistAsset(
                ticker="TAEE11",
                class_name="Ações",
                segment="Energia",
                is_perennial=True,
                in_watchlist=True,
                current_price=35.0,
                lpa=4.2,
                vpa=20.0,
                pl=8.3,
                pvp=1.75,
                roe=0.21,
                payout=0.70,
                div_12m=3.1,
                div_avg_5y=2.9,
                profit_margin=0.40,
                debt_to_equity=110.0,
                drawdown_52w=-5.0,
                updated_at=datetime.now(UTC),
            )
        )

        base = date.today() - timedelta(days=10)
        for idx, price in enumerate([23.0, 23.5, 24.0, 23.8, 24.5, 25.0]):
            session.add(
                PricePoint(
                    ticker="BBAS3",
                    ref_date=base + timedelta(days=idx),
                    close=price,
                )
            )
            session.add(
                PricePoint(
                    ticker="^BVSP",
                    ref_date=base + timedelta(days=idx),
                    close=120000.0 + idx * 500.0,
                )
            )

        session.add(
            MarketEvent(
                protocol="PROTO-API-001",
                ticker="BBAS3",
                company_name="Banco do Brasil",
                category="Fato Relevante",
                subject="Pagamento de JCP",
                published_at=date.today() - timedelta(days=2),
                document_url="https://cvm.example/doc1",
                is_read=False,
                created_at=datetime.now(UTC),
            )
        )
        session.commit()


def test_api_v1_bearer_auth_and_fail_closed() -> None:
    """API v1 exige Bearer token quando configurado e bloqueia sem token com OAuth."""
    _seed_sample_portfolio()

    with (
        patch("app.core.config.MIDAS_API_TOKEN", "segredo-super-forte"),
        TestClient(app, follow_redirects=False) as client,
    ):
        r_no_auth = client.get("/api/v1/health")
        assert r_no_auth.status_code == 401
        assert r_no_auth.headers["content-type"].startswith("application/json")

        r_wrong = client.get(
            "/api/v1/health", headers={"Authorization": "Bearer errado"}
        )
        assert r_wrong.status_code == 401

        r_ok = client.get(
            "/api/v1/health",
            headers={"Authorization": "Bearer segredo-super-forte"},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["status"] == "ok"

    # Fail-closed: OAuth ativo e MIDAS_API_TOKEN vazio -> 401 JSON (sem redirect)
    with (
        patch("app.core.config.is_auth_enabled", return_value=True),
        patch("app.core.config.MIDAS_API_TOKEN", ""),
        TestClient(app, follow_redirects=False) as client,
    ):
        r_blocked = client.get("/api/v1/portfolio/snapshot")
        assert r_blocked.status_code == 401
        assert "MIDAS_API_TOKEN" in r_blocked.json()["detail"]


def test_api_v1_snapshot_and_contribution_simulation() -> None:
    """Snapshot e simulação de aporte retornam números determinísticos."""
    _seed_sample_portfolio()

    with TestClient(app) as client:
        snap_resp = client.get("/api/v1/portfolio/snapshot")
        assert snap_resp.status_code == 200
        snap = snap_resp.json()
        assert snap["metadata"]["source"] == "midas-api-v1"
        assert snap["summary"]["total_value_brl"] == pytest.approx(10000.0)
        assert len(snap["classes"]) == 2

        sim_resp = client.post(
            "/api/v1/contributions/simulate", json={"amount": 1000.0}
        )
        assert sim_resp.status_code == 200
        plan = sim_resp.json()["plan"]
        assert len(plan["buys"]) == 1
        assert plan["buys"][0]["ticker"] == "BBAS3"
        assert plan["buys"][0]["units"] == 40

        bad_resp = client.post("/api/v1/contributions/simulate", json={"amount": -50.0})
        assert bad_resp.status_code == 422


def test_api_v1_asset_dossier_risk_events_and_screener() -> None:
    """Dossiê, risco (com Sharpe/Sortino), eventos e screener respondem em JSON."""
    _seed_sample_portfolio()

    with TestClient(app) as client:
        asset_resp = client.get("/api/v1/assets/bbas3")
        assert asset_resp.status_code == 200
        asset_data = asset_resp.json()
        assert asset_data["in_portfolio"] is True
        assert asset_data["valuation"]["graham"] is not None
        assert len(asset_data["recent_events"]) == 1

        # Ticker com espaços e acentos (renda fixa)
        cdb_resp = client.get("/api/v1/assets/CDB - Inter - Pós-Fixado - 100%25 CDI")
        assert cdb_resp.status_code == 200
        assert cdb_resp.json()["in_portfolio"] is True
        assert cdb_resp.json()["position"]["divisible"] is True

        risk_resp = client.get("/api/v1/portfolio/risk?rf=0.105")
        assert risk_resp.status_code == 200
        risk_data = risk_resp.json()
        assert risk_data["ward_style_audits"]["sharpe"]["value"] is not None
        assert risk_data["ward_style_audits"]["sortino"]["value"] is not None

        bad_rf = client.get("/api/v1/portfolio/risk?rf=2.5")
        assert bad_rf.status_code == 422

        ev_resp = client.get("/api/v1/events?days=15&unread_only=true&ticker=bbas3")
        assert ev_resp.status_code == 200
        ev_data = ev_resp.json()
        assert ev_data["metadata"]["count"] == 1
        assert ev_data["events"][0]["ticker"] == "BBAS3"

        sc_resp = client.get("/api/v1/screener?escopo=watchlist")
        assert sc_resp.status_code == 200
        sc_data = sc_resp.json()
        assert sc_data["metadata"]["count"] == 1
        assert sc_data["items"][0]["ticker"] == "TAEE11"


def test_api_v1_snapshot_provenance_risk_audits_and_ledger_reconciliation() -> None:
    """Snapshot, risco e reconciliação expõem proveniência e auditorias Ward."""
    now = datetime.now(UTC)
    with Session(engine) as session:
        cls_ac = AssetClass(name="Ações", target_pct=50.0, sort_order=1)
        cls_rf = AssetClass(name="Renda Fixa", target_pct=50.0, sort_order=2)
        session.add(cls_ac)
        session.add(cls_rf)
        session.commit()
        session.refresh(cls_ac)
        session.refresh(cls_rf)
        assert cls_ac.id is not None and cls_rf.id is not None

        bbas = Asset(
            ticker="BBAS3",
            asset_class_id=cls_ac.id,
            segment="Bancos",
            quantity=10.0,
            avg_price=20.0,
            current_price=25.0,
            price_updated_at=now,
        )
        cdb = Asset(
            ticker="LCI Banco Inter",
            asset_class_id=cls_rf.id,
            segment="Renda Fixa",
            divisible=True,
            balance=1050.0,
            principal_cost=1000.0,
            rf_indexer="CDI",
            rf_rate_pct=95.0,
            rf_start_date=date(2026, 1, 2),
            price_updated_at=now,
        )
        session.add(bbas)
        session.add(cdb)
        session.commit()
        session.refresh(bbas)
        assert bbas.id is not None
        session.add(
            AssetFundamentals(
                asset_id=bbas.id,
                lpa=5.0,
                vpa=25.0,
                roe=0.20,
                payout=0.40,
                div_12m=2.0,
                div_avg_5y=1.8,
                updated_at=now,
            )
        )
        session.add(
            Transaction(
                external_id="rec-tx-1",
                ticker="BBAS3",
                asset_class="Ações",
                tx_type=TransactionType.BUY,
                trade_date=date(2026, 1, 2),
                quantity=15.0,
                unit_price=20.0,
                total_amount=300.0,
                fees=0.0,
                source="b3_extrato",
                created_at=now,
            )
        )
        session.add(
            Transaction(
                external_id="rec-tx-2",
                ticker="BBAS3",
                asset_class="Ações",
                tx_type=TransactionType.SELL,
                trade_date=date(2026, 2, 2),
                quantity=5.0,
                unit_price=24.0,
                total_amount=120.0,
                fees=0.0,
                source="pluggy",
                created_at=now,
            )
        )
        session.add(
            Transaction(
                external_id="rec-rf-1",
                ticker="LCI Banco Inter",
                asset_class="Renda Fixa",
                tx_type=TransactionType.DEPOSIT,
                trade_date=date(2026, 1, 2),
                quantity=0.0,
                unit_price=0.0,
                total_amount=1000.0,
                fees=0.0,
                source="b3_extrato",
                created_at=now,
            )
        )
        start = date(2026, 1, 2)
        px = 20.0
        for i in range(25):
            px *= 1.01 if i % 2 == 0 else 0.992
            session.add(
                PricePoint(
                    ticker="BBAS3",
                    ref_date=start + timedelta(days=i),
                    close=round(px, 4),
                )
            )
            session.add(
                PricePoint(
                    ticker="^BVSP",
                    ref_date=start + timedelta(days=i),
                    close=120000.0 + i * 200.0,
                )
            )
        session.commit()

    with TestClient(app) as client:
        snap = client.get("/api/v1/portfolio/snapshot").json()
        assert "concentration_alerts" in snap
        assert len(snap["concentration_alerts"]) >= 1
        positions = {
            p["ticker"]: p for cls in snap["classes"] for p in cls["positions"]
        }
        bbas_pos = positions["BBAS3"]
        assert bbas_pos["provenance"]["pm_source"] == "ledger"
        assert bbas_pos["provenance"]["price_source"] == "market_quote"
        assert bbas_pos["provenance"]["ledger_reconciled"] is True
        assert bbas_pos["provenance"]["realized_pnl_brl"] == pytest.approx(20.0)
        assert bbas_pos["valuation"]["audit"]["bazin_div_source"] == "div_avg_5y"
        assert bbas_pos["valuation"]["audit"]["methods_used"] == [
            "graham",
            "bazin",
            "lynch",
        ]

        lci_pos = positions["LCI Banco Inter"]
        assert lci_pos["rf_indexer"] == "CDI"
        assert lci_pos["rf_audit"]["is_tax_exempt"] is True
        assert lci_pos["rf_audit"]["gross_balance_brl"] == pytest.approx(1050.0)
        assert lci_pos["rf_audit"]["net_balance_brl"] == pytest.approx(1050.0)
        assert lci_pos["provenance"]["ledger_reconciled"] is True

        risk = client.get("/api/v1/portfolio/risk").json()
        assert risk["provenance"]["var_horizon_trading_days"] == 21
        assert risk["provenance"]["bootstrap_simulations"] == 1000
        assert risk["provenance"]["bootstrap_seed"] == 99
        audits = risk["ward_style_audits"]
        for key in ("var_95_30d", "portfolio_vol", "portfolio_beta", "risk_parity_rc"):
            assert key in audits
            assert audits[key]["formula"]
            assert audits[key]["value"] is not None

        rec = client.get("/api/v1/ledger/reconciliation").json()
        assert rec["summary"]["matched_count"] == 2
        assert rec["summary"]["divergent_count"] == 0
        assert rec["summary"]["total_realized_pnl_brl"] == pytest.approx(20.0)

        tx_filt = client.get(
            "/api/v1/ledger/transactions?tx_type=sell&source=pluggy&offset=0&limit=10"
        ).json()
        assert tx_filt["metadata"]["count"] == 1
        assert tx_filt["transactions"][0]["tx_type"] == "sell"

        assert bbas_pos["asset_type"] == "acao"
        assert "parent_class_name" in bbas_pos
        assert "parent_class_name" in snap["classes"][0]
        assert "sharpe_attribution" in risk
        assert "sharpe_regularization_scenarios" in risk
        assert "pulverization_alerts" in risk
        assert len(risk["sharpe_attribution"]) >= 1
        assert any(
            sc["target"] == "Renda Fixa (CDI)"
            for sc in risk["sharpe_regularization_scenarios"]
        )


def test_api_v1_portfolio_performance_exposes_closed_positions() -> None:
    """GET /api/v1/portfolio/performance inclui closed_positions (summary e items)."""
    from datetime import UTC, date, datetime

    from sqlmodel import Session

    from app.database.models import (
        Asset,
        AssetClass,
        AssetType,
        IncomeEvent,
        IncomeType,
        Transaction,
        TransactionType,
    )
    from app.database.session import engine
    from app.main import app

    now = datetime.now(UTC)
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None

        session.add(
            Asset(
                ticker="BBAS3",
                asset_class_id=cls.id,
                asset_type=AssetType.ACAO,
                quantity=10.0,
                avg_price=20.0,
                current_price=25.0,
            )
        )
        session.add(
            Asset(
                ticker="PETR4",
                asset_class_id=cls.id,
                asset_type=AssetType.ACAO,
                quantity=0.0,
                avg_price=0.0,
                current_price=36.0,
            )
        )
        session.add_all(
            [
                Transaction(
                    external_id="cp-bbas-buy",
                    ticker="BBAS3",
                    asset_class="Ações",
                    tx_type=TransactionType.BUY,
                    trade_date=date(2026, 1, 5),
                    quantity=10.0,
                    unit_price=20.0,
                    total_amount=200.0,
                    fees=0.0,
                    source="b3_extrato",
                    created_at=now,
                ),
                Transaction(
                    external_id="cp-petr-buy",
                    ticker="PETR4",
                    asset_class="Ações",
                    tx_type=TransactionType.BUY,
                    trade_date=date(2026, 1, 10),
                    quantity=10.0,
                    unit_price=30.0,
                    total_amount=300.0,
                    fees=0.0,
                    source="b3_extrato",
                    created_at=now,
                ),
                Transaction(
                    external_id="cp-petr-sell",
                    ticker="PETR4",
                    asset_class="Ações",
                    tx_type=TransactionType.SELL,
                    trade_date=date(2026, 2, 10),
                    quantity=10.0,
                    unit_price=36.0,
                    total_amount=360.0,
                    fees=5.0,
                    source="b3_extrato",
                    created_at=now,
                ),
                IncomeEvent(
                    external_id="cp-petr-div",
                    ticker="PETR4",
                    income_type=IncomeType.DIVIDENDO,
                    pay_date=date(2026, 1, 25),
                    net_amount=15.0,
                    source="b3_extrato",
                    created_at=now,
                ),
            ]
        )
        session.commit()

    with TestClient(app) as client:
        perf = client.get("/api/v1/portfolio/performance")
        assert perf.status_code == 200
        body = perf.json()
        assert "closed_positions" in body
        cp = body["closed_positions"]
        assert cp["summary"]["assets_count"] == 1
        assert cp["summary"]["total_cost_sold_brl"] == pytest.approx(300.0)
        assert cp["summary"]["total_proceeds_brl"] == pytest.approx(355.0)
        assert cp["summary"]["total_capital_gain_brl"] == pytest.approx(55.0)
        assert cp["summary"]["total_dividends_brl"] == pytest.approx(15.0)
        assert cp["summary"]["total_return_brl"] == pytest.approx(70.0)
        assert len(cp["items"]) == 1
        assert cp["items"][0]["ticker"] == "PETR4"
        assert cp["items"][0]["holding_days"] == 31
        assert body["summary"]["total_invested_brl"] == pytest.approx(500.0)
