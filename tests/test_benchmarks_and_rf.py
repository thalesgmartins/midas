"""Testes unitários de BCB SGS (CDI/IPCA), Renda Fixa CETIP e Benchmarks."""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import orjson
import pandas as pd
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlmodel import Session, select

from app.core.config import BASE_DIR
from app.database.models import (
    Asset,
    AssetClass,
    PortfolioSnapshot,
    PricePoint,
    Transaction,
    TransactionType,
)
from app.database.session import engine
from app.main import app
from app.services import analytics, benchmarks, portfolio
from app.services.rebalance import Buy, ClassReport, Plan


def test_asset_rf_cost_variation_and_apply_contribution_updates_principal() -> None:
    """Asset divisível usa principal_cost no custo/variação e soma aportes nele."""
    with Session(engine) as session:
        cls_rf = AssetClass(name="Renda Fixa", target_pct=100.0)
        session.add(cls_rf)
        session.commit()
        session.refresh(cls_rf)
        assert cls_rf.id is not None

        cdb = Asset(
            ticker="CDB - Inter - 100% CDI",
            asset_class_id=cls_rf.id,
            divisible=True,
            balance=795.36,
            principal_cost=753.17,
            rf_indexer="CDI",
            rf_rate_pct=100.0,
            rf_start_date=date(2026, 1, 2),
        )
        cdb_no_cost = Asset(
            ticker="Reserva Caixa",
            asset_class_id=cls_rf.id,
            divisible=True,
            balance=200.0,
        )
        session.add(cdb)
        session.add(cdb_no_cost)
        session.commit()
        session.refresh(cdb)
        session.refresh(cdb_no_cost)

        assert cdb.cost == pytest.approx(753.17)
        assert cdb.variation_pct is not None
        assert cdb.variation_pct == pytest.approx((795.36 / 753.17 - 1.0) * 100.0)
        assert cdb_no_cost.cost == pytest.approx(200.0)
        assert cdb_no_cost.variation_pct is None

        cls_rep = ClassReport(
            "Renda Fixa", 795.36, 100.0, 100.0, 5.0, "pp", 95, 105, 895.36, 100.0
        )
        plan = Plan(
            amount=100.0,
            total_before=795.36,
            total_after=895.36,
            classes=[cls_rep],
            buys=[Buy("CDB - Inter - 100% CDI", "Renda Fixa", 100.0, 0.0, 100.0)],
            excluded=[],
            leftover=0.0,
        )
        portfolio.apply_contribution_plan(session, plan)
        session.refresh(cdb)
        assert cdb.balance == pytest.approx(895.36)
        assert cdb.principal_cost == pytest.approx(853.17)


def test_alembic_0009_upgrade_and_downgrade(tmp_path: Path) -> None:
    """Migração 0009 cria e remove colunas RF de forma reversível em SQLite."""
    db_path = tmp_path / "mig_test.db"
    db_url = f"sqlite:///{db_path}"
    cfg = Config(str(BASE_DIR / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", db_url)

    with patch("app.core.config.DATABASE_URL", db_url):
        command.upgrade(cfg, "head")
        eng = create_engine(db_url)
        cols_up = {col["name"] for col in inspect(eng).get_columns("asset")}
        assert {
            "principal_cost",
            "rf_indexer",
            "rf_rate_pct",
            "rf_start_date",
        }.issubset(cols_up)

        command.downgrade(cfg, "0008_add_ledger_and_snapshots")
        cols_down = {col["name"] for col in inspect(eng).get_columns("asset")}
        assert "principal_cost" not in cols_down
        assert "rf_indexer" not in cols_down
        assert "rf_rate_pct" not in cols_down
        assert "rf_start_date" not in cols_down
        eng.dispose()


def test_accrue_cdi_balance_cetip_with_and_without_flows() -> None:
    """Cálculo CETIP compõe CDI diário com percentual contratado e fluxos."""
    # 3 dias úteis com CDI de 0.05% a.d. (0.0005 decimal)
    rates = [
        (date(2026, 1, 2), 0.0005),
        (date(2026, 1, 5), 0.0005),
        (date(2026, 1, 6), 0.0005),
    ]
    bal_100 = benchmarks.accrue_cdi_balance(
        initial_balance=1000.0,
        start_date=date(2026, 1, 2),
        rf_rate_pct=100.0,
        daily_cdi_rates=rates,
    )
    assert bal_100 == pytest.approx(round(1000.0 * (1.0005**3), 2))

    # 120% do CDI -> 0.0006 ao dia, com aporte de +500 no 2º dia útil
    bal_flow = benchmarks.accrue_cdi_balance(
        initial_balance=1000.0,
        start_date=date(2026, 1, 2),
        rf_rate_pct=120.0,
        daily_cdi_rates=rates,
        cash_flows=[benchmarks.RfCashFlow(ref_date=date(2026, 1, 5), amount=500.0)],
    )
    expected = ((1000.0 * 1.0006) + 500.0) * (1.0006**2)
    assert bal_flow == pytest.approx(round(expected, 2))


def test_sync_bcb_benchmarks_and_rf_update_online_and_offline_guard() -> None:
    """Sincroniza ^CDI/^IPCA no PricePoint e atualiza RF sem regredir offline."""

    def handler(request: httpx.Request) -> httpx.Response:
        if "bcdata.sgs.12" in str(request.url):
            return httpx.Response(
                200,
                content=orjson.dumps(
                    [
                        {"data": "02/01/2026", "valor": "0.05"},
                        {"data": "05/01/2026", "valor": "0.05"},
                        {"data": "06/01/2026", "valor": "0.05"},
                    ]
                ),
            )
        if "bcdata.sgs.433" in str(request.url):
            return httpx.Response(
                200,
                content=orjson.dumps(
                    [
                        {"data": "01/01/2026", "valor": "0.50"},
                        {"data": "01/02/2026", "valor": "0.40"},
                    ]
                ),
            )
        return httpx.Response(404)

    with Session(engine) as session:
        counts = benchmarks.sync_bcb_benchmarks(
            session,
            years=1,
            end_date=date(2026, 2, 10),
            transport=httpx.MockTransport(handler),
        )
        assert counts == {benchmarks.CDI_TICKER: 3, benchmarks.IPCA_TICKER: 2}

        cls_rf = AssetClass(name="Renda Fixa", target_pct=100.0)
        session.add(cls_rf)
        session.commit()
        session.refresh(cls_rf)
        assert cls_rf.id is not None

        cdb = Asset(
            ticker="CDB Inter 100%",
            asset_class_id=cls_rf.id,
            divisible=True,
            balance=1000.0,
            principal_cost=1000.0,
            rf_indexer="CDI",
            rf_rate_pct=100.0,
            rf_start_date=date(2026, 1, 2),
        )
        session.add(cdb)
        session.commit()

        # Atualização online via BCB SGS 12
        updated = benchmarks.update_fixed_income_balances(
            session,
            as_of=date(2026, 1, 6),
            transport=httpx.MockTransport(handler),
        )
        assert updated == 1
        session.refresh(cdb)
        expected_online = round(1000.0 * (1.0005**3), 2)
        assert cdb.balance == pytest.approx(expected_online)

        # Se saldo atual já estiver acima do cache e BCB estiver offline, nunca regride
        cdb.balance = 1050.0
        session.add(cdb)
        session.commit()

        def offline_handler(_req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("offline")

        updated_off = benchmarks.update_fixed_income_balances(
            session,
            as_of=date(2026, 1, 6),
            transport=httpx.MockTransport(offline_handler),
        )
        assert updated_off == 0
        session.refresh(cdb)
        assert cdb.balance == pytest.approx(1050.0)


def test_update_price_history_downloads_ifix_fallback_and_bcb_indices() -> None:
    """Baixa XFIX11.SA como fallback de IFIX e persiste ^CDI/^IPCA."""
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
                quantity=10,
                current_price=25.0,
            )
        )
        session.commit()

        idx = pd.DatetimeIndex([date(2026, 1, 2), date(2026, 1, 5)])
        main_cols = pd.MultiIndex.from_tuples(
            [("Close", "BBAS3.SA"), ("Close", "^BVSP")]
        )
        main_df = pd.DataFrame(
            [[25.0, 120000.0], [26.0, 121000.0]], columns=main_cols, index=idx
        )
        xfix_df = pd.DataFrame({"Close": [11.50, 11.80]}, index=idx)

        def fake_download(symbols: list[str], **_kwargs: object) -> pd.DataFrame:
            if symbols == ["XFIX11.SA"]:
                return xfix_df
            return main_df

        def bcb_handler(request: httpx.Request) -> httpx.Response:
            if "bcdata.sgs.12" in str(request.url):
                return httpx.Response(
                    200,
                    content=orjson.dumps(
                        [
                            {"data": "02/01/2026", "valor": "0.05"},
                            {"data": "05/01/2026", "valor": "0.05"},
                        ]
                    ),
                )
            return httpx.Response(
                200,
                content=orjson.dumps(
                    [
                        {"data": "01/01/2026", "valor": "0.45"},
                        {"data": "01/02/2026", "valor": "0.35"},
                    ]
                ),
            )

        fake_yf = SimpleNamespace(download=fake_download)
        with patch.dict("sys.modules", {"yfinance": fake_yf}):
            updated, failed = analytics.update_price_history(
                session,
                bcb_transport=httpx.MockTransport(bcb_handler),
            )

        assert updated == 1
        assert failed == []
        tickers = {p.ticker for p in session.exec(select(PricePoint)).all()}
        assert {"BBAS3", "^BVSP", "IFIX", "^CDI", "^IPCA"}.issubset(tickers)


def test_api_v1_risk_and_performance_expose_benchmarks_and_real_cdi() -> None:
    """Endpoints v1 expõem benchmarks/risk_free_source e usam ^CDI real sem ?rf."""
    now = datetime.now(UTC)
    with Session(engine) as session:
        cls_rv = AssetClass(name="Ações", target_pct=70.0)
        cls_rf = AssetClass(name="Renda Fixa", target_pct=30.0)
        session.add(cls_rv)
        session.add(cls_rf)
        session.commit()
        session.refresh(cls_rv)
        session.refresh(cls_rf)
        assert cls_rv.id is not None and cls_rf.id is not None

        session.add(
            Asset(
                ticker="BBAS3",
                asset_class_id=cls_rv.id,
                quantity=10,
                current_price=30.0,
            )
        )
        session.add(
            Asset(ticker="CDB", asset_class_id=cls_rf.id, divisible=True, balance=100.0)
        )
        session.add(
            Transaction(
                external_id="tx-b1",
                ticker="BBAS3",
                asset_class="Ações",
                tx_type=TransactionType.BUY,
                trade_date=date(2026, 1, 1),
                quantity=10,
                unit_price=25.0,
                total_amount=250.0,
                fees=0.0,
                source="pluggy",
                created_at=now,
            )
        )

        # Popula 25 snapshots + ^CDI + ^BVSP + IFIX + ^IPCA
        start = date(2026, 1, 1)
        quota = 100.0
        cdi_acc = 100.0
        ibov = 120000.0
        ifix = 3200.0
        for i in range(25):
            d = start + timedelta(days=i)
            step = 0.008 if i % 2 == 0 else -0.003
            quota *= 1.0 + step
            cdi_acc *= 1.00045
            ibov *= 1.0 + step * 0.7
            ifix *= 1.0006
            session.add(
                PortfolioSnapshot(
                    ref_date=d,
                    total_value=round(400.0 * quota / 100.0, 2),
                    quota_value=round(quota, 6),
                    created_at=now,
                )
            )
            session.add(PricePoint(ticker="^CDI", ref_date=d, close=round(cdi_acc, 6)))
            session.add(PricePoint(ticker="^BVSP", ref_date=d, close=round(ibov, 2)))
            session.add(PricePoint(ticker="IFIX", ref_date=d, close=round(ifix, 2)))
        session.add(PricePoint(ticker="^IPCA", ref_date=date(2026, 1, 1), close=100.5))
        session.add(PricePoint(ticker="^IPCA", ref_date=date(2026, 2, 1), close=101.0))
        session.commit()

        port_rets, cdi_rets = analytics.compute_portfolio_daily_series(session)
        assert len(port_rets) == 24
        assert len(cdi_rets) == 24

    with TestClient(app) as client:
        # Sem query rf -> usa série real ^CDI
        r_cdi = client.get("/api/v1/portfolio/risk")
        assert r_cdi.status_code == 200
        body_cdi = r_cdi.json()
        assert body_cdi["risk_free_source"] == "bcb_sgs_12_cdi"
        assert body_cdi["ward_style_audits"]["sharpe"]["value"] is not None
        assert (
            body_cdi["ward_style_audits"]["sharpe"]["inputs"]["risk_free_source"]
            == "cdi_daily_series"
        )
        assert body_cdi["benchmarks"]["CDI"]["return_12m_pct"] is not None
        assert body_cdi["benchmarks"]["IBOV"]["return_12m_pct"] is not None
        assert body_cdi["benchmarks"]["IFIX"]["return_12m_pct"] is not None
        assert body_cdi["benchmarks"]["IPCA"]["return_12m_pct"] is not None

        # Com query rf explícita -> respeita escalar manual
        r_manual = client.get("/api/v1/portfolio/risk?rf=0.12")
        assert r_manual.status_code == 200
        body_manual = r_manual.json()
        assert body_manual["risk_free_source"] == "manual_scalar"
        assert body_manual["metadata"]["risk_free_annual_pct"] == 12.0

        # /api/v1/portfolio/performance inclui benchmarks e risk_free_source aditivos
        r_perf = client.get("/api/v1/portfolio/performance")
        assert r_perf.status_code == 200
        perf_body = r_perf.json()
        assert perf_body["risk_free_source"] == "bcb_sgs_12_cdi"
        assert perf_body["benchmarks"]["CDI"]["return_since_start_pct"] is not None


def test_rf_prefixed_ipca_cetip_and_tax_audit_bruto_vs_liquido() -> None:
    """Valida CETIP PRE/IPCA+ (com proxy), Asset.balance bruto e IOF/IR RFB."""
    # 1) Prefixado 12% a.a. em ~252 DU: 2026-01-02 -> 2027-01-07
    bal_pre = benchmarks.accrue_prefixed_balance(
        initial_balance=1000.0,
        start_date=date(2026, 1, 2),
        annual_rate_pct=12.0,
        as_of=date(2026, 1, 7),  # 3 DU: Jan 5, Jan 6, Jan 7
    )
    assert bal_pre == pytest.approx(round(1000.0 * (1.12 ** (3.0 / 252.0)), 2))

    # 2) IPCA+ 6% a.a. com janeiro divulgado (0.5%) e fevereiro em proxy=True
    bal_ipca, proxy_flag = benchmarks.accrue_ipca_balance(
        initial_balance=1000.0,
        start_date=date(2026, 1, 2),
        real_rate_pct=6.0,
        monthly_ipca_rates=[(date(2026, 1, 1), 0.005)],
        as_of=date(2026, 2, 3),  # Jan + Feb -> Feb usa proxy
    )
    assert bal_ipca > 1005.0
    assert proxy_flag is True

    # 3) Auditoria RF bruto vs líquido (IOF 1..29d, IR regressivo e isentos)
    iof_15d = benchmarks.audit_fixed_income_position(
        gross_balance=1100.0,
        principal_cost=1000.0,
        ticker="CDB Inter 100% CDI",
        start_date=date(2026, 1, 1),
        as_of=date(2026, 1, 16),  # 15 dias -> IOF 50%, IR 22.5%
    )
    assert iof_15d.is_tax_exempt is False
    assert iof_15d.iof_rate_pct == 50.0
    assert iof_15d.iof_brl == pytest.approx(50.0)
    assert iof_15d.ir_rate_pct == 22.5
    assert iof_15d.ir_brl == pytest.approx(11.25)
    assert iof_15d.net_balance_brl == pytest.approx(1038.75)

    ir_2y = benchmarks.audit_fixed_income_position(
        gross_balance=2000.0,
        principal_cost=1000.0,
        ticker="Tesouro Selic",
        start_date=date(2024, 1, 1),
        as_of=date(2026, 1, 5),  # > 720 dias -> IOF 0%, IR 15%
    )
    assert ir_2y.iof_rate_pct == 0.0
    assert ir_2y.ir_rate_pct == 15.0
    assert ir_2y.ir_brl == pytest.approx(150.0)
    assert ir_2y.net_balance_brl == pytest.approx(1850.0)

    lci_exempt = benchmarks.audit_fixed_income_position(
        gross_balance=1100.0,
        principal_cost=1000.0,
        ticker="LCI Banco Inter 95% CDI",
        start_date=date(2026, 1, 1),
        as_of=date(2026, 1, 10),
    )
    assert lci_exempt.is_tax_exempt is True
    assert lci_exempt.tax_regime == "isento"
    assert lci_exempt.iof_brl == 0.0
    assert lci_exempt.ir_brl == 0.0
    assert lci_exempt.net_balance_brl == pytest.approx(1100.0)

    # 4) update_fixed_income_balances atualiza PRE e IPCA+ mantendo saldo bruto
    def ipca_handler(request: httpx.Request) -> httpx.Response:
        if "bcdata.sgs.433" in str(request.url):
            return httpx.Response(
                200,
                content=orjson.dumps([{"data": "01/01/2026", "valor": "0.50"}]),
            )
        return httpx.Response(404)

    with Session(engine) as session:
        cls_rf = AssetClass(name="Renda Fixa", target_pct=100.0)
        session.add(cls_rf)
        session.commit()
        session.refresh(cls_rf)
        assert cls_rf.id is not None

        pre_asset = Asset(
            ticker="CDB Prefixado 12%",
            asset_class_id=cls_rf.id,
            divisible=True,
            balance=1000.0,
            principal_cost=1000.0,
            rf_indexer="PRE",
            rf_rate_pct=12.0,
            rf_start_date=date(2026, 1, 2),
        )
        ipca_asset = Asset(
            ticker="Tesouro IPCA+ 6%",
            asset_class_id=cls_rf.id,
            divisible=True,
            balance=1000.0,
            principal_cost=1000.0,
            rf_indexer="IPCA",
            rf_rate_pct=6.0,
            rf_start_date=date(2026, 1, 2),
        )
        session.add(pre_asset)
        session.add(ipca_asset)
        session.commit()

        upd = benchmarks.update_fixed_income_balances(
            session,
            as_of=date(2026, 1, 7),
            transport=httpx.MockTransport(ipca_handler),
        )
        assert upd == 2
        session.refresh(pre_asset)
        session.refresh(ipca_asset)
        assert pre_asset.balance == pytest.approx(bal_pre)
        assert ipca_asset.balance > 1000.0
