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
