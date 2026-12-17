"""Testes de regressão da Onda S7-1 (bugs, consistência matemática e engenharia)."""

from __future__ import annotations

import io
import time
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import httpx
import numpy as np
import orjson
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlmodel import Session, col, select

from app.database.models import (
    Asset,
    AssetClass,
    AssetType,
    MarketEvent,
    PortfolioSnapshot,
    PricePoint,
    Transaction,
    TransactionType,
)
from app.database.session import engine
from app.main import app
from app.mcp_server import MidasAPIClient, MidasClientConfig
from app.services import (
    analytics,
    benchmarks,
    events,
    importer,
    jobs,
    ledger,
    performance,
    pluggy_sync,
    scheduler,
)
from app.services.rebalance import AssetInput, ClassInput, plan_contribution
from app.services.valuation import ValuationInput, evaluate_asset


def test_pluggy_rf_gross_metadata_no_double_fee_and_cache_clear() -> None:
    """Usa grossAmount bruto RF, infere metadados e evita desconto duplo de taxas."""
    with Session(engine) as session:
        cls_ac = AssetClass(name="Ações", target_pct=50.0, sort_order=1)
        cls_rf = AssetClass(name="Renda Fixa", target_pct=50.0, sort_order=2)
        session.add_all([cls_ac, cls_rf])
        session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth":
            return httpx.Response(200, content=orjson.dumps({"apiKey": "k-rf"}))
        if request.url.path == "/investments":
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "totalPages": 1,
                        "results": [
                            {
                                "id": "inv-ipca",
                                "type": "FIXED_INCOME",
                                "subtype": "CDB",
                                "name": "CDB IPCA+ Inter",
                                "issuer": "Banco Inter",
                                "rateType": "IPCA",
                                "rate": 6.5,
                                "fixedAnnualRate": 6.5,
                                "issueDate": "2026-01-05T00:00:00.000Z",
                                "amountOriginal": 1000.0,
                                "grossAmount": 1120.0,
                                "balance": 1095.0,
                                "status": "ACTIVE",
                            },
                            {
                                "id": "inv-cdb-out",
                                "type": "FIXED_INCOME",
                                "subtype": "LCI",
                                "name": "LCI Resgatado",
                                "issuer": "Banco XP",
                                "status": "TOTAL_WITHDRAWAL",
                            },
                        ],
                    }
                ),
            )
        if request.url.path == "/investments/inv-ipca/transactions":
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "results": [
                            {
                                "id": "tx-ipca-buy",
                                "type": "BUY",
                                "amount": 1000.0,
                                "netAmount": 1000.0,
                                "tradeDate": "2026-01-05T00:00:00.000Z",
                            }
                        ]
                    }
                ),
            )
        if request.url.path == "/investments/inv-cdb-out/transactions":
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "results": [
                            {
                                "id": "tx-out-dep",
                                "type": "BUY",
                                "amount": 200.0,
                                "netAmount": 200.0,
                                "tradeDate": "2026-01-10T00:00:00.000Z",
                            },
                            {
                                "id": "tx-out-wd",
                                "type": "SELL",
                                "amount": 220.0,
                                "netAmount": 215.0,
                                "tradeDate": "2026-02-10T00:00:00.000Z",
                                "expenses": {"incomeTax": 5.0},
                            },
                        ]
                    }
                ),
            )
        return httpx.Response(404)

    with (
        patch("app.core.config.PLUGGY_CLIENT_ID", "cli-1"),
        patch("app.core.config.PLUGGY_CLIENT_SECRET", "sec-1"),
        patch("app.core.config.PLUGGY_ITEM_ID", "item-rf"),
        patch("app.services.analytics.clear_risk_cache") as clr_risk,
        patch("app.services.performance.clear_performance_cache") as clr_perf,
        Session(engine) as session,
    ):
        pluggy_sync.sync_from_pluggy(session, transport=httpx.MockTransport(handler))
        assert clr_risk.call_count >= 1
        assert clr_perf.call_count >= 1

        rf_asset = session.exec(
            select(Asset).where(Asset.ticker == "CDB - Banco Inter - 6% IPCA")
        ).first()
        assert rf_asset is not None
        assert rf_asset.balance == pytest.approx(1120.0)
        assert rf_asset.principal_cost == pytest.approx(1000.0)
        assert rf_asset.rf_indexer == "IPCA"
        assert rf_asset.rf_rate_pct == pytest.approx(6.5)
        assert rf_asset.rf_start_date == date(2026, 1, 5)

        wd_tx = session.exec(
            select(Transaction).where(Transaction.external_id == "pluggy:tx-out-wd")
        ).first()
        assert wd_tx is not None
        assert wd_tx.total_amount == pytest.approx(220.0)
        assert wd_tx.fees == pytest.approx(5.0)

        perf = performance.build_performance_report(session)
        assert perf["summary"]["total_withdrawn_brl"] == pytest.approx(215.0)
        assert perf["summary"]["total_fees_brl"] == pytest.approx(5.0)


def test_scheduler_and_aporte_aplicar_invalidate_caches() -> None:
    """Jobs do scheduler e /aporte/aplicar limpam caches de risco e performance."""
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
                quantity=10.0,
                avg_price=20.0,
                current_price=25.0,
                weight=1.0,
            )
        )
        session.commit()

    with (
        patch("app.services.quotes.update_quotes", return_value=(1, [])),
        patch("app.services.benchmarks.update_fixed_income_balances", return_value=0),
        patch("app.services.analytics.update_price_history", return_value=(1, [])),
        patch("app.services.analytics.clear_risk_cache") as clr_risk,
        patch("app.services.performance.clear_performance_cache") as clr_perf,
        Session(engine) as session,
    ):
        scheduler.run_quotes_job(session, lambda _d, _t: None)
        scheduler.run_rf_recalc_job(session, lambda _d, _t: None)
        scheduler.run_risk_job(session, lambda _d, _t: None)
        assert clr_risk.call_count == 3
        assert clr_perf.call_count == 3

    with (
        patch("app.services.analytics.clear_risk_cache") as clr_risk,
        patch("app.services.performance.clear_performance_cache") as clr_perf,
        TestClient(app) as client,
    ):
        resp = client.post("/aporte/aplicar", data={"valor": "100"})
        assert resp.status_code == 200
        assert clr_risk.call_count >= 1
        assert clr_perf.call_count >= 1


def test_rebalance_subclasses_band_scaling_and_direct_excluded() -> None:
    """Sub-classes escalam banda relativa e descontam ativos diretos no pai."""
    classes = [
        ClassInput("FIIs", 100.0, 10.0),
        ClassInput("Tijolo", 50.0, 10.0, parent_name="FIIs"),
        ClassInput("Papel", 50.0, 10.0, parent_name="FIIs"),
    ]
    # Tijolo tem banda relativa [40%, 60%] sobre pai 100% -> [40%, 60%] global.
    # Pai FIIs com meta 40% e subclasse 50% (+/-10pp relativa) -> [16%, 24%] global.
    classes_40 = [
        ClassInput("Ações", 60.0, 5.0),
        ClassInput("FIIs", 40.0, 5.0),
        ClassInput("Tijolo", 50.0, 10.0, parent_name="FIIs"),
        ClassInput("Papel", 50.0, 10.0, parent_name="FIIs"),
    ]
    assets = [
        AssetInput("ITUB4", "Ações", 600.0, 30.0),
        AssetInput("MXRF_DIR", "FIIs", 100.0, 10.0, frozen=True),
        AssetInput("HGLG11", "Tijolo", 100.0, 100.0),
        AssetInput("KNCR11", "Papel", 100.0, 100.0),
    ]
    plan = plan_contribution(200.0, classes_40, assets)
    tijolo_rep = next(c for c in plan.classes if c.name == "Tijolo")
    assert tijolo_rep.band_low == pytest.approx(16.0)
    assert tijolo_rep.band_high == pytest.approx(24.0)
    assert plan.leftover == pytest.approx(0.0)
    total_spent = sum(b.amount for b in plan.buys)
    assert total_spent == pytest.approx(200.0)

    # Verifica também com FIIs 100%
    assets_single = [
        AssetInput("HGLG11", "Tijolo", 100.0, 100.0),
        AssetInput("KNCR11", "Papel", 100.0, 100.0),
    ]
    plan_single = plan_contribution(200.0, classes, assets_single)
    assert sum(b.amount for b in plan_single.buys) == pytest.approx(200.0)


def test_analytics_seed_42_excess_corr_and_pure_dy_without_cdi() -> None:
    """Seed 42 unificada, corr(e_i, e_p) no Sharpe e DY estritamente de RV."""
    with Session(engine) as session:
        c_ac = AssetClass(name="Ações", target_pct=80.0, sort_order=1)
        c_rf = AssetClass(name="Renda Fixa", target_pct=20.0, sort_order=2)
        session.add_all([c_ac, c_rf])
        session.commit()
        session.refresh(c_ac)
        session.refresh(c_rf)
        assert c_ac.id is not None and c_rf.id is not None

        a1 = Asset(
            ticker="ITSA4",
            asset_class_id=c_ac.id,
            quantity=80.0,
            avg_price=10.0,
            current_price=10.0,
        )
        rf = Asset(
            ticker="CDB",
            asset_class_id=c_rf.id,
            divisible=True,
            balance=200.0,
            rf_indexer="CDI",
            rf_rate_pct=100.0,
        )
        session.add_all([a1, rf])

        start = date(2026, 1, 2)
        p1, cdi = 10.0, 100.0
        for i in range(40):
            d = start + timedelta(days=i)
            p1 *= 1.01 if i % 2 == 0 else 0.992
            cdi *= 1.0005
            session.add(PricePoint(ticker="ITSA4", ref_date=d, close=round(p1, 4)))
            session.add(PricePoint(ticker="^CDI", ref_date=d, close=round(cdi, 6)))
        session.commit()

        rep = analytics.build_risk_report(session)
        assert rep.bootstrap_seed == 42
        rf_sc = next(
            s
            for s in rep.sharpe_regularization_scenarios
            if s.target == "Renda Fixa (CDI)"
        )
        # Sem DY de proventos cadastrado em ITSA4, CDI não infla DY após aporte RF
        assert rf_sc.delta_dy_pp == 0.0
        assert rep.sharpe_attribution[0].corr_with_portfolio == pytest.approx(
            1.0, abs=0.05
        )
        assert np.isfinite(rep.var_95_30d_pct)


def test_valuation_recalculates_pl_and_pvp_from_current_price() -> None:
    """evaluate_asset recalcula P/L e P/VP ao vivo quando há LPA/VPA e preço."""
    res = evaluate_asset(
        ValuationInput(
            ticker="BBAS3",
            class_name="Ações",
            current_price=50.0,
            avg_price=25.0,
            quantity=10.0,
            lpa=5.0,
            vpa=25.0,
            pl=99.0,  # valor congelado obsoleto deve ser recalculado
            pvp=88.0,
            roe=0.20,
            payout=0.40,
            div_12m=2.0,
            div_avg_5y=2.0,
        )
    )
    assert res.pl == pytest.approx(10.0)
    assert res.pvp == pytest.approx(2.0)


def test_benchmarks_updates_existing_ipca_and_rebuild_supports_pre_ipca() -> None:
    """update_fixed_income_balances atualiza ^IPCA e rebuild corrige PRE/IPCA."""
    with Session(engine) as session:
        c_rf = AssetClass(name="Renda Fixa", target_pct=100.0)
        session.add(c_rf)
        session.commit()
        session.refresh(c_rf)
        assert c_rf.id is not None

        # Pré-popula ^IPCA até Ago/2026
        session.add_all(
            [
                PricePoint(ticker="^IPCA", ref_date=date(2026, 7, 1), close=100.5),
                PricePoint(ticker="^IPCA", ref_date=date(2026, 8, 1), close=101.0),
                Asset(
                    ticker="Tesouro IPCA+",
                    asset_class_id=c_rf.id,
                    asset_type=AssetType.RF_TITULO,
                    divisible=True,
                    balance=1000.0,
                    principal_cost=1000.0,
                    rf_indexer="IPCA",
                    rf_rate_pct=6.0,
                    rf_start_date=date(2026, 7, 1),
                ),
                Asset(
                    ticker="CDB Pre 12%",
                    asset_class_id=c_rf.id,
                    asset_type=AssetType.RF_TITULO,
                    divisible=True,
                    balance=1000.0,
                    principal_cost=1000.0,
                    rf_indexer="PRE",
                    rf_rate_pct=12.0,
                    rf_start_date=date(2026, 7, 1),
                ),
                Transaction(
                    external_id="rf-ipca-dep",
                    ticker="Tesouro IPCA+",
                    asset_class="Renda Fixa",
                    tx_type=TransactionType.DEPOSIT,
                    trade_date=date(2026, 7, 1),
                    quantity=0.0,
                    unit_price=0.0,
                    total_amount=1000.0,
                    source="manual",
                    created_at=datetime.now(UTC),
                ),
                Transaction(
                    external_id="rf-pre-dep",
                    ticker="CDB Pre 12%",
                    asset_class="Renda Fixa",
                    tx_type=TransactionType.DEPOSIT,
                    trade_date=date(2026, 7, 1),
                    quantity=0.0,
                    unit_price=0.0,
                    total_amount=1000.0,
                    source="manual",
                    created_at=datetime.now(UTC),
                ),
            ]
        )
        session.commit()

        bcb_payload = orjson.dumps(
            [
                {"data": "01/07/2026", "valor": "0.50"},
                {"data": "01/08/2026", "valor": "0.50"},
                {"data": "01/09/2026", "valor": "0.40"},
            ]
        )
        transport = httpx.MockTransport(
            lambda _req: httpx.Response(200, content=bcb_payload)
        )
        updated = benchmarks.update_fixed_income_balances(
            session, as_of=date(2026, 9, 15), transport=transport
        )
        assert updated == 2

        ipca_pts = list(
            session.exec(
                select(PricePoint)
                .where(PricePoint.ticker == "^IPCA")
                .order_by(col(PricePoint.ref_date))
            ).all()
        )
        assert [p.ref_date for p in ipca_pts] == [
            date(2026, 7, 1),
            date(2026, 8, 1),
            date(2026, 9, 1),
        ]
        assert ipca_pts[-1].close == pytest.approx(101.0 * 1.004, abs=1e-4)

        written = ledger.rebuild_portfolio_snapshots(session, as_of=date(2026, 9, 15))
        assert written > 5
        last_snap = session.exec(
            select(PortfolioSnapshot).where(
                PortfolioSnapshot.ref_date == date(2026, 9, 15)
            )
        ).first()
        assert last_snap is not None
        assert last_snap.total_value > 2040.0
        assert last_snap.quota_value > 102.0


def test_events_sql_pagination_upload_15mb_importer_zero_avg_jobs_lock_mcp() -> None:
    """Valida paginação SQL de eventos, limite 15MB, avg_price=0 B3, lock e MCP."""
    with Session(engine) as session:
        now = datetime.now(UTC)
        for i in range(25):
            session.add(
                MarketEvent(
                    protocol=f"SQL-EV-{i:03d}",
                    ticker="PETR4" if i % 2 == 0 else "VALE3",
                    company_name="Empresa",
                    category="Fato Relevante" if i < 10 else "Comunicado",
                    subject=f"Assunto {i}",
                    published_at=date(2026, 1, 1) + timedelta(days=i),
                    document_url=f"https://rad.cvm.gov.br/{i}",
                    is_read=(i % 3 == 0),
                    created_at=now,
                )
            )
        cls = AssetClass(name="Ações", target_pct=100.0)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        session.add(
            Asset(
                ticker="BBAS3",
                asset_class_id=cls.id,
                quantity=10.0,
                avg_price=25.0,
                current_price=25.0,
            )
        )
        session.commit()

        rep1 = events.events_report(session, page=1)
        rep2 = events.events_report(session, page=2)
        assert rep1.total_count == 25
        assert len(rep1.events) == 20
        assert len(rep2.events) == 5
        assert rep1.fatos_count == 10
        assert rep1.tickers == ["PETR4", "VALE3"]
        rep_filt = events.events_report(
            session, ticker_filter="PETR4", only_unread=True
        )
        assert all(e.ticker == "PETR4" and not e.is_read for e in rep_filt.events)

        # B3 ledger zerando posição deve zerar avg_price (alinhado ao ledger)
        wb = Workbook()
        ws = wb.active
        assert ws is not None
        ws.append(
            [
                "Data do Negócio",
                "Tipo de Movimentação",
                "Movimentação",
                "Código de Negociação",
                "Quantidade",
                "Preço",
                "Valor",
            ]
        )
        ws.append(["02/01/2026", "Compra", "Compra", "BBAS3", 10, 20.0, 200.0])
        ws.append(["05/01/2026", "Venda", "Venda", "BBAS3", 10, 22.0, 220.0])
        buf = io.BytesIO()
        wb.save(buf)
        importer.import_b3_ledger_file(session, buf.getvalue(), "b3.xlsx")
        bbas = session.exec(select(Asset).where(Asset.ticker == "BBAS3")).first()
        assert bbas is not None
        assert bbas.quantity == 0.0
        assert bbas.avg_price == 0.0

    # Upload > 15MB em POST /importar retorna 422
    with TestClient(app) as client:
        oversized = b"x" * (15 * 1024 * 1024 + 5)
        resp = client.post(
            "/importar",
            files={"arquivo": ("grande.csv", oversized, "text/csv")},
        )
        assert resp.status_code == 422
        assert "15 MB" in resp.text

    # MidasAPIClient reutiliza httpx.Client persistente
    calls = 0

    def _mcp_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, content=orjson.dumps({"ok": True}))

    mcp_client = MidasAPIClient(
        cfg=MidasClientConfig(base_url="http://midas.local"),
        transport=httpx.MockTransport(_mcp_handler),
    )
    first_res = mcp_client.request_json("GET", "/api/v1/health")
    client_instance = mcp_client._client
    second_res = mcp_client.request_json("GET", "/api/v1/health")
    assert first_res == {"ok": True} and second_res == {"ok": True}
    assert calls == 2
    assert client_instance is not None
    assert mcp_client._client is client_instance
    mcp_client.close()
    assert mcp_client._client is None

    # jobs.get_write_lock serializa execuções concorrentes
    jobs.reset_all()
    active_workers = 0
    max_parallel = 0

    def _slow_writer(_session: Session, _cb: object) -> str:
        nonlocal active_workers, max_parallel
        active_workers += 1
        max_parallel = max(max_parallel, active_workers)
        time.sleep(0.05)
        active_workers -= 1
        return "ok"

    jobs.trigger("job_a", _slow_writer)
    jobs.trigger("job_b", _slow_writer)
    for _ in range(40):
        if (
            jobs.get_state("job_a").status == "done"
            and jobs.get_state("job_b").status == "done"
        ):
            break
        time.sleep(0.02)
    assert jobs.get_state("job_a").status == "done"
    assert jobs.get_state("job_b").status == "done"
    assert max_parallel == 1
