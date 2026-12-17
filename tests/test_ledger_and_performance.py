"""Testes unitários e de integração do Ledger, Pluggy Sync e Performance Ward."""

from collections.abc import Generator
from datetime import date
from unittest.mock import patch

import httpx
import orjson
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.database.models import (
    Asset,
    AssetClass,
    AssetStatus,
    IncomeEvent,
    IncomeType,
    PortfolioSnapshot,
    Transaction,
    TransactionType,
)
from app.database.session import engine
from app.main import app
from app.services import ledger, performance, pluggy, pluggy_sync


@pytest.fixture(autouse=True)
def clean_pluggy() -> Generator[None, None, None]:
    """Isola o estado em memória da Pluggy entre testes."""
    pluggy.reset_runtime_state()
    yield
    pluggy.reset_runtime_state()


def test_compute_position_from_ledger_buys_partial_sell_and_reset() -> None:
    """PM soma taxas nas compras, mantém-se em venda parcial e zera ao encerrar."""
    entries = [
        ledger.LedgerEntry(
            date(2026, 1, 10), TransactionType.BUY, 10, 20.0, 200.0, 1.0
        ),
        ledger.LedgerEntry(
            date(2026, 2, 10), TransactionType.BUY, 10, 30.0, 300.0, 1.0
        ),
        ledger.LedgerEntry(
            date(2026, 3, 10), TransactionType.SELL, 5, 35.0, 175.0, 0.5
        ),
    ]

    pos = ledger.compute_position_from_ledger(entries)

    # Custo acumulado das 20 cotas = 502.0 -> PM = 25.10
    assert pos.quantity == pytest.approx(15.0)
    assert pos.avg_price == pytest.approx(25.10)
    assert pos.total_cost == pytest.approx(376.50)
    # Lucro realizado na venda de 5 cotas: (175 - 0.5) - (5 * 25.10) = 49.0
    assert pos.realized_pnl == pytest.approx(49.0)

    # Venda total zera tudo
    closed = ledger.compute_position_from_ledger(
        [
            *entries,
            ledger.LedgerEntry(
                date(2026, 4, 10), TransactionType.SELL, 15, 30.0, 450.0, 0.0
            ),
        ]
    )
    assert closed.quantity == 0.0
    assert closed.avg_price == 0.0
    assert closed.total_cost == 0.0


def test_compute_next_quota_is_neutral_to_contributions() -> None:
    """Aporte de R$ 1000 sem variação de mercado deve manter a cota em 100.0."""
    q1 = ledger.compute_next_quota(
        prev_value=1000.0, prev_quota=100.0, current_value=2000.0, net_flow=1000.0
    )
    assert q1 == pytest.approx(100.0)

    # Com ganho de +10% (2000 -> 2200 sem fluxo)
    q2 = ledger.compute_next_quota(
        prev_value=2000.0, prev_quota=q1, current_value=2200.0, net_flow=0.0
    )
    assert q2 == pytest.approx(110.0)


def test_classify_pluggy_transaction_all_real_inter_patterns() -> None:
    """Classifica corretamente compras RV, rendimentos FII, JCP/dividendos e CDB."""
    fii_meta = ledger.PluggyInvestmentMeta(
        ticker="HGLG11",
        class_name="FIIs",
        divisible=False,
        pluggy_type="EQUITY",
        pluggy_subtype="REAL_ESTATE_FUND",
    )
    stock_meta = ledger.PluggyInvestmentMeta(
        ticker="BBSE3",
        class_name="Ações",
        divisible=False,
        pluggy_type="EQUITY",
        pluggy_subtype="STOCK",
    )
    cdb_meta = ledger.PluggyInvestmentMeta(
        ticker="CDB - Inter - Pós-Fixado - 100% CDI",
        class_name="Renda Fixa",
        divisible=True,
        pluggy_type="FIXED_INCOME",
        pluggy_subtype="CDB",
    )

    # 1) FII rendimento enviado como type="SELL", description="Rendimento", qty=None
    fii_inc = ledger.classify_pluggy_transaction(
        fii_meta,
        {
            "id": "tx-inc-1",
            "type": "SELL",
            "description": "Rendimento",
            "quantity": None,
            "value": None,
            "amount": 2.34,
            "netAmount": 2.34,
            "tradeDate": "2026-11-16T00:00:00.000Z",
        },
    )
    assert isinstance(fii_inc, ledger.PluggyNormalizedIncome)
    assert fii_inc.income_type == IncomeType.RENDIMENTO_FII
    assert fii_inc.net_amount == pytest.approx(2.34)

    # 2) FII venda real (quantity > 0, description None)
    fii_sell = ledger.classify_pluggy_transaction(
        fii_meta,
        {
            "id": "tx-sell-1",
            "type": "SELL",
            "description": None,
            "quantity": 1,
            "value": 145.0,
            "amount": 145.0,
            "netAmount": 145.0,
            "tradeDate": "2026-11-10T00:00:00.000Z",
        },
    )
    assert isinstance(fii_sell, ledger.PluggyNormalizedTx)
    assert fii_sell.tx_type == TransactionType.SELL
    assert fii_sell.quantity == 1.0

    # 3) Ação compra com taxa de liquidação + emolumentos
    stock_buy = ledger.classify_pluggy_transaction(
        stock_meta,
        {
            "id": "tx-buy-1",
            "type": "BUY",
            "description": None,
            "quantity": 3,
            "value": 16.79,
            "amount": 50.37,
            "netAmount": 50.37,
            "tradeDate": "2026-11-09T00:00:00.000Z",
            "expenses": {
                "settlementFee": 0.03,
                "tradingAssetsNoticeFee": 0.01,
                "brokerageFee": 0,
            },
        },
    )
    assert isinstance(stock_buy, ledger.PluggyNormalizedTx)
    assert stock_buy.tx_type == TransactionType.BUY
    assert stock_buy.fees == pytest.approx(0.04)

    # 4) Ação provento (INTEREST)
    stock_inc = ledger.classify_pluggy_transaction(
        stock_meta,
        {
            "id": "tx-int-1",
            "type": "INTEREST",
            "description": None,
            "quantity": None,
            "amount": 1.98,
            "netAmount": 1.98,
            "tradeDate": "2026-09-03T00:00:00.000Z",
        },
    )
    assert isinstance(stock_inc, ledger.PluggyNormalizedIncome)
    assert stock_inc.income_type == IncomeType.DIVIDENDO
    assert stock_inc.net_amount == pytest.approx(1.98)

    # 5) CDB resgate com IOF
    cdb_out = ledger.classify_pluggy_transaction(
        cdb_meta,
        {
            "id": "tx-cdb-1",
            "type": "SELL",
            "quantity": 10585,
            "value": 0.01,
            "amount": 105.95,
            "netAmount": 105.87,
            "tradeDate": "2026-09-15T00:00:00.000Z",
            "expenses": {"iof": 0.08, "incomeTax": 0},
        },
    )
    assert isinstance(cdb_out, ledger.PluggyNormalizedTx)
    assert cdb_out.tx_type == TransactionType.WITHDRAW
    assert cdb_out.total_amount == pytest.approx(105.95)
    assert cdb_out.fees == pytest.approx(0.08)


def test_sync_from_pluggy_reconciles_portfolio_and_is_idempotent() -> None:
    """Sync popula ledger, consolida CDBs, preserva regras manuais e não duplica."""
    with Session(engine) as session:
        cls_acoes = AssetClass(name="Ações", target_pct=50.0, sort_order=1)
        cls_rf = AssetClass(name="Renda Fixa", target_pct=50.0, sort_order=2)
        session.add(cls_acoes)
        session.add(cls_rf)
        session.commit()
        session.refresh(cls_acoes)
        session.refresh(cls_rf)
        assert cls_acoes.id is not None and cls_rf.id is not None

        # Pré-cadastra BBAS3 com regras manuais (peso, teto, status) e CDB existente
        session.add(
            Asset(
                ticker="BBAS3",
                asset_class_id=cls_acoes.id,
                segment="Bancos",
                quantity=4.0,
                avg_price=10.0,
                current_price=17.50,
                weight=5.0,
                price_ceiling=22.0,
                status=AssetStatus.EM_REVISAO,
                notes="Minha tese",
            )
        )
        session.add(
            Asset(
                ticker="CDB - Inter - Pós-Fixado - 100% CDI",
                asset_class_id=cls_rf.id,
                divisible=True,
                balance=100.0,
                weight=25.0,
            )
        )
        session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth":
            return httpx.Response(200, content=orjson.dumps({"apiKey": "k1"}))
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
                                "quantity": 10,
                                "value": 16.68,
                                "balance": 166.8,
                                "status": "ACTIVE",
                            },
                            {
                                "id": "inv-cdb-1",
                                "type": "FIXED_INCOME",
                                "subtype": "CDB",
                                "name": "CDB - BANCO INTER S.A",
                                "issuer": "BANCO INTER S.A",
                                "rate": 100,
                                "rateType": "CDI",
                                "balance": 200.50,
                                "status": "ACTIVE",
                            },
                            {
                                "id": "inv-cdb-2",
                                "type": "FIXED_INCOME",
                                "subtype": "CDB",
                                "name": "CDB - BANCO INTER S.A",
                                "issuer": "BANCO INTER S.A",
                                "rate": 100,
                                "rateType": "CDI",
                                "balance": 300.25,
                                "status": "ACTIVE",
                            },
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
                                "id": "tx-1",
                                "type": "BUY",
                                "quantity": 4,
                                "value": 16.90,
                                "amount": 67.60,
                                "netAmount": 67.60,
                                "tradeDate": "2026-10-28T00:00:00.000Z",
                                "expenses": {"settlementFee": 0.05},
                            },
                            {
                                "id": "tx-2",
                                "type": "BUY",
                                "quantity": 6,
                                "value": 16.50,
                                "amount": 99.00,
                                "netAmount": 99.00,
                                "tradeDate": "2026-11-09T00:00:00.000Z",
                                "expenses": {"settlementFee": 0.05},
                            },
                            {
                                "id": "tx-div-1",
                                "type": "INTEREST",
                                "quantity": None,
                                "amount": 4.20,
                                "netAmount": 4.20,
                                "tradeDate": "2026-11-20T00:00:00.000Z",
                            },
                        ]
                    }
                ),
            )
        if request.url.path == "/investments/inv-cdb-1/transactions":
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "results": [
                            {
                                "id": "tx-cdb-buy-1",
                                "type": "BUY",
                                "quantity": 20000,
                                "value": 0.01,
                                "amount": 200.0,
                                "netAmount": 200.0,
                                "tradeDate": "2026-06-01T00:00:00.000Z",
                            }
                        ]
                    }
                ),
            )
        if request.url.path == "/investments/inv-cdb-2/transactions":
            return httpx.Response(200, content=orjson.dumps({"results": []}))
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    with (
        patch("app.core.config.PLUGGY_CLIENT_ID", "cli-1"),
        patch("app.core.config.PLUGGY_CLIENT_SECRET", "sec-1"),
        patch("app.core.config.PLUGGY_ITEM_ID", "item-1"),
        Session(engine) as session,
    ):
        res1 = pluggy_sync.sync_from_pluggy(session, transport=transport)
        res2 = pluggy_sync.sync_from_pluggy(session, transport=transport)

        bbas = session.exec(select(Asset).where(Asset.ticker == "BBAS3")).first()
        cdb = session.exec(
            select(Asset).where(Asset.ticker == "CDB - Inter - Pós-Fixado - 100% CDI")
        ).first()
        snaps = list(session.exec(select(PortfolioSnapshot)).all())

    assert res1.transactions_added == 3
    assert res1.income_events_added == 1
    assert res2.transactions_added == 0
    assert res2.income_events_added == 0

    assert bbas is not None
    assert bbas.quantity == pytest.approx(10.0)
    # PM fiscal: (67.60 + 0.05 + 99.00 + 0.05) / 10 = 16.67
    assert bbas.avg_price == pytest.approx(16.67)
    # Configurações manuais preservadas intactas
    assert bbas.weight == 5.0
    assert bbas.price_ceiling == 22.0
    assert bbas.status == AssetStatus.EM_REVISAO
    assert bbas.notes == "Minha tese"

    assert cdb is not None
    assert cdb.balance == pytest.approx(500.75)
    assert len(snaps) >= 5
    assert snaps[0].quota_value == pytest.approx(100.0)


def test_performance_and_ledger_v1_endpoints() -> None:
    """Endpoints /portfolio/performance e /ledger/* retornam XIRR, TWR e renda."""
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0, sort_order=1)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None

        session.add(
            Asset(
                ticker="BBAS3",
                asset_class_id=cls.id,
                quantity=10,
                avg_price=100.0,
                current_price=110.0,
            )
        )
        session.add(
            Transaction(
                external_id="tx-p1",
                ticker="BBAS3",
                asset_class="Ações",
                tx_type=TransactionType.BUY,
                trade_date=date(2025, 12, 2),
                quantity=10,
                unit_price=100.0,
                total_amount=1000.0,
                fees=0.0,
                source="pluggy",
                created_at=now,
            )
        )
        session.add(
            IncomeEvent(
                external_id="inc-p1",
                ticker="BBAS3",
                income_type=IncomeType.DIVIDENDO,
                pay_date=date(2026, 6, 1),
                net_amount=50.0,
                source="pluggy",
                created_at=now,
            )
        )
        session.add(
            PortfolioSnapshot(
                ref_date=date(2026, 11, 30),
                total_value=1050.0,
                net_flow=0.0,
                quota_value=105.0,
                created_at=now,
            )
        )
        session.add(
            PortfolioSnapshot(
                ref_date=date(2026, 12, 1),
                total_value=1100.0,
                net_flow=0.0,
                quota_value=110.0,
                created_at=now,
            )
        )
        session.commit()

        rep = performance.build_performance_report(session)
        assert rep["has_ledger"] is True

    with TestClient(app) as client:
        r_perf = client.get("/api/v1/portfolio/performance")
        assert r_perf.status_code == 200
        perf = r_perf.json()
        assert perf["summary"]["total_profit_brl"] == pytest.approx(150.0)
        assert perf["ward_style_audits"]["xirr_tir"]["value"] is not None
        assert perf["ward_style_audits"]["twr_quota"]["value"] is not None

        r_tx = client.get("/api/v1/ledger/transactions?ticker=bbas3")
        assert r_tx.status_code == 200
        assert r_tx.json()["metadata"]["count"] == 1

        r_inc = client.get("/api/v1/ledger/income?months=12")
        assert r_inc.status_code == 200
        assert r_inc.json()["total_net_brl"] == pytest.approx(50.0)

        # Tela Web /evolucao (abas proventos e transacoes + filtro ticker)
        r_web = client.get("/evolucao")
        assert r_web.status_code == 200
        assert "Crescimento Mensal de Proventos" in r_web.text
        assert "BBAS3" in r_web.text

        r_tx_tab = client.get("/evolucao?aba=transacoes&ticker=bbas3")
        assert r_tx_tab.status_code == 200
        assert "Compra" in r_tx_tab.text


def test_evolucao_page_renders_empty_state_without_ledger() -> None:
    """Tela /evolucao exibe estado vazio orientativo quando ledger está vazio."""
    with TestClient(app) as client:
        resp = client.get("/evolucao")
        assert resp.status_code == 200
        assert "Ledger ainda sem movimentações" in resp.text


def test_performance_without_ledger_returns_none_profit_and_preserves_v1_contract() -> (
    None
):
    """Com ativos na carteira mas sem ledger, total_profit_brl deve ser None."""
    with Session(engine) as session:
        cls = AssetClass(name="Renda Fixa", target_pct=100.0, sort_order=1)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        session.add(
            Asset(
                ticker="CDB - Inter - 100% CDI",
                asset_class_id=cls.id,
                divisible=True,
                balance=795.36,
            )
        )
        session.commit()

        rep = performance.build_performance_report(session)
        assert rep["has_ledger"] is False
        summary_data = rep["summary"]
        assert isinstance(summary_data, dict)
        assert summary_data["current_value_brl"] == pytest.approx(795.36)
        assert summary_data["total_profit_brl"] is None
        assert summary_data["simple_return_on_net_invested_pct"] is None

    with TestClient(app) as client:
        r_perf = client.get("/api/v1/portfolio/performance")
        assert r_perf.status_code == 200
        body = r_perf.json()
        assert body["has_ledger"] is False
        assert body["summary"]["total_profit_brl"] is None

        r_web = client.get("/evolucao")
        assert r_web.status_code == 200
        assert "Ledger ainda sem movimentações" in r_web.text


def test_performance_deducts_fees_on_sell_and_withdraw() -> None:
    """SELL e WITHDRAW descontam fees consistentemente com ledger.py."""
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0, sort_order=1)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        session.add(
            Asset(
                ticker="BBAS3",
                asset_class_id=cls.id,
                quantity=5,
                avg_price=100.0,
                current_price=100.0,
            )
        )
        session.add(
            Transaction(
                external_id="tx-buy-fee",
                ticker="BBAS3",
                asset_class="Ações",
                tx_type=TransactionType.BUY,
                trade_date=date(2026, 1, 10),
                quantity=10,
                unit_price=100.0,
                total_amount=1000.0,
                fees=5.0,
                source="pluggy",
                created_at=now,
            )
        )
        session.add(
            Transaction(
                external_id="tx-sell-fee",
                ticker="BBAS3",
                asset_class="Ações",
                tx_type=TransactionType.SELL,
                trade_date=date(2026, 2, 10),
                quantity=5,
                unit_price=120.0,
                total_amount=600.0,
                fees=4.0,
                source="pluggy",
                created_at=now,
            )
        )
        session.commit()

        rep = performance.build_performance_report(session)

    summary_data = rep["summary"]
    assert isinstance(summary_data, dict)
    # Investido: 1000 + 5 = 1005; Resgatado líquido: 600 - 4 = 596; Patrimônio: 500
    # Lucro: 500 + 596 - 1005 = 91.0
    assert summary_data["total_invested_brl"] == pytest.approx(1005.0)
    assert summary_data["total_withdrawn_brl"] == pytest.approx(596.0)
    assert summary_data["total_fees_brl"] == pytest.approx(9.0)
    assert summary_data["total_profit_brl"] == pytest.approx(91.0)
    monthly = rep["monthly_flows"]
    assert isinstance(monthly, list)
    feb = next(m for m in monthly if isinstance(m, dict) and m["month"] == "2026-02")
    assert feb["withdrawn_brl"] == pytest.approx(596.0)


def test_classify_pluggy_income_accepts_zero_quantity() -> None:
    """Proventos enviados com quantity=0.0 não são descartados."""
    fii_meta = ledger.PluggyInvestmentMeta(
        ticker="MXRF11",
        class_name="FIIs",
        divisible=False,
        pluggy_type="EQUITY",
        pluggy_subtype="REAL_ESTATE_FUND",
    )
    inc = ledger.classify_pluggy_transaction(
        fii_meta,
        {
            "id": "tx-inc-zero-qty",
            "type": "SELL",
            "description": "Rendimento mensal",
            "quantity": 0.0,
            "amount": 12.50,
            "netAmount": 12.50,
            "tradeDate": "2026-11-15T00:00:00.000Z",
        },
    )
    assert isinstance(inc, ledger.PluggyNormalizedIncome)
    assert inc.income_type == IncomeType.RENDIMENTO_FII
    assert inc.net_amount == pytest.approx(12.50)


def test_sync_from_pluggy_zeroes_redeemed_fixed_income() -> None:
    """Renda Fixa totalmente resgatada (status!=ACTIVE) tem balance zerado."""
    with Session(engine) as session:
        cls_rf = AssetClass(name="Renda Fixa", target_pct=100.0, sort_order=1)
        session.add(cls_rf)
        session.commit()
        session.refresh(cls_rf)
        assert cls_rf.id is not None
        session.add(
            Asset(
                ticker="CDB - Inter - Pós-Fixado - 100% CDI",
                asset_class_id=cls_rf.id,
                divisible=True,
                balance=500.0,
            )
        )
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
                                "id": "inv-cdb-closed",
                                "type": "FIXED_INCOME",
                                "subtype": "CDB",
                                "name": "CDB - BANCO INTER S.A",
                                "issuer": "BANCO INTER S.A",
                                "rate": 100,
                                "rateType": "CDI",
                                "balance": 0.0,
                                "status": "TOTAL_WITHDRAWAL",
                            }
                        ],
                    }
                ),
            )
        if request.url.path == "/investments/inv-cdb-closed/transactions":
            return httpx.Response(200, content=orjson.dumps({"results": []}))
        return httpx.Response(404)

    with (
        patch("app.core.config.PLUGGY_CLIENT_ID", "cli-1"),
        patch("app.core.config.PLUGGY_CLIENT_SECRET", "sec-1"),
        patch("app.core.config.PLUGGY_ITEM_ID", "item-1"),
        Session(engine) as session,
    ):
        pluggy_sync.sync_from_pluggy(session, transport=httpx.MockTransport(handler))
        cdb = session.exec(
            select(Asset).where(Asset.ticker == "CDB - Inter - Pós-Fixado - 100% CDI")
        ).first()
        assert cdb is not None
        assert cdb.balance == 0.0


def test_record_daily_snapshot_accumulates_net_flow_across_skipped_days() -> None:
    """Fluxos em dias intermediários sem sync entram no net_flow do próximo snapshot."""
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0, sort_order=1)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        session.add(
            Asset(
                ticker="BBAS3",
                asset_class_id=cls.id,
                quantity=20.0,
                avg_price=100.0,
                current_price=100.0,
            )
        )
        # Snapshot anterior em 01/12 com patrimônio 1000 e cota 100
        session.add(
            PortfolioSnapshot(
                ref_date=date(2026, 12, 1),
                total_value=1000.0,
                net_flow=0.0,
                quota_value=100.0,
                created_at=now,
            )
        )
        # Aporte feito em 02/12 (dia sem sync): +1000 (sem variação de mercado)
        session.add(
            Transaction(
                external_id="tx-gap-day",
                ticker="BBAS3",
                asset_class="Ações",
                tx_type=TransactionType.BUY,
                trade_date=date(2026, 12, 2),
                quantity=10.0,
                unit_price=100.0,
                total_amount=1000.0,
                fees=0.0,
                source="pluggy",
                created_at=now,
            )
        )
        # Provento recebido em 03/12 (dia sem sync)
        session.add(
            IncomeEvent(
                external_id="inc-gap-day",
                ticker="BBAS3",
                income_type=IncomeType.DIVIDENDO,
                pay_date=date(2026, 12, 3),
                net_amount=15.0,
                source="pluggy",
                created_at=now,
            )
        )
        session.commit()

        # Sync em 04/12: patrimônio=2000, fluxo operacional=1000, provento=15 ->
        # net_flow_eff = 1000 - 15 = 985 -> retorno = (2000 - 985)/1000 - 1 = +1.5%
        snap = pluggy_sync.record_daily_snapshot(session, ref_date=date(2026, 12, 4))
        assert snap.net_flow == pytest.approx(985.0)
        assert snap.income_received == pytest.approx(15.0)
        assert snap.quota_value == pytest.approx(101.5)


def test_reinvested_dividend_no_double_count_and_pluggy_unit_price_guard() -> None:
    """Provento reinvestido anula fluxo na cota e Pluggy não salva value como preço."""
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0, sort_order=1)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        session.add(
            Asset(
                ticker="BBAS3",
                asset_class_id=cls.id,
                quantity=11.0,
                avg_price=100.0,
                current_price=100.0,
            )
        )
        session.add(
            PortfolioSnapshot(
                ref_date=date(2026, 12, 1),
                total_value=1000.0,
                net_flow=0.0,
                quota_value=100.0,
                created_at=now,
            )
        )
        # Recebeu 100 de dividendo e reinvestiu em 1 cota a 100 -> cota 110
        session.add(
            IncomeEvent(
                external_id="inc-reinv",
                ticker="BBAS3",
                income_type=IncomeType.DIVIDENDO,
                pay_date=date(2026, 12, 2),
                net_amount=100.0,
                source="manual",
                created_at=now,
            )
        )
        session.add(
            Transaction(
                external_id="tx-reinv",
                ticker="BBAS3",
                asset_class="Ações",
                tx_type=TransactionType.BUY,
                trade_date=date(2026, 12, 2),
                quantity=1.0,
                unit_price=100.0,
                total_amount=100.0,
                fees=0.0,
                source="manual",
                created_at=now,
            )
        )
        session.commit()
        snap = pluggy_sync.record_daily_snapshot(session, ref_date=date(2026, 12, 2))
        assert snap.net_flow == pytest.approx(0.0)
        assert snap.quota_value == pytest.approx(110.0)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth":
            return httpx.Response(200, content=orjson.dumps({"apiKey": "k-px"}))
        if request.url.path == "/investments":
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "totalPages": 1,
                        "results": [
                            # value = valor total (350.0) p/ 10 cotas -> preço 35.0
                            {
                                "id": "inv-tot",
                                "type": "EQUITY",
                                "subtype": "STOCK",
                                "code": "PETR4",
                                "quantity": 10,
                                "value": 350.0,
                                "balance": 350.0,
                                "status": "ACTIVE",
                            },
                            # unitPrice explícito prevalece sobre value
                            {
                                "id": "inv-unit",
                                "type": "EQUITY",
                                "subtype": "STOCK",
                                "code": "VALE3",
                                "quantity": 5,
                                "unitPrice": 62.5,
                                "value": 312.5,
                                "balance": 312.5,
                                "status": "ACTIVE",
                            },
                        ],
                    }
                ),
            )
        return httpx.Response(200, content=orjson.dumps({"results": []}))

    with (
        patch("app.core.config.PLUGGY_CLIENT_ID", "cli-1"),
        patch("app.core.config.PLUGGY_CLIENT_SECRET", "sec-1"),
        patch("app.core.config.PLUGGY_ITEM_ID", "item-px"),
        Session(engine) as session,
    ):
        pluggy_sync.sync_from_pluggy(session, transport=httpx.MockTransport(handler))
        petr = session.exec(select(Asset).where(Asset.ticker == "PETR4")).first()
        vale = session.exec(select(Asset).where(Asset.ticker == "VALE3")).first()

    assert petr is not None and petr.current_price == pytest.approx(35.0)
    assert vale is not None and vale.current_price == pytest.approx(62.5)


def test_rebuild_portfolio_snapshots_empty_ledger_returns_zero() -> None:
    """Sem transações ou proventos no ledger, rebuild retorna 0."""
    with Session(engine) as session:
        assert ledger.rebuild_portfolio_snapshots(session) == 0
        assert session.exec(select(PortfolioSnapshot)).all() == []


def test_rebuild_portfolio_snapshots_rv_rf_cdi_income_and_idempotency() -> None:
    """Reconstrói curva TWR com RV, RF + ^CDI, proventos e faz upsert idempotente."""
    from datetime import UTC, datetime

    from app.database.models import PricePoint
    from app.services import benchmarks

    now = datetime.now(UTC)
    with Session(engine) as session:
        cls_rv = AssetClass(name="Ações", target_pct=50.0, sort_order=1)
        cls_rf = AssetClass(name="Renda Fixa", target_pct=50.0, sort_order=2)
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
                quantity=20.0,
                avg_price=20.0,
                current_price=22.0,
            )
        )
        session.add(
            Asset(
                ticker="CDB Inter 100% CDI",
                asset_class_id=cls_rf.id,
                divisible=True,
                balance=1001.0,
                rf_indexer="CDI",
                rf_rate_pct=100.0,
            )
        )

        # Histórico de preços BBAS3 e índice acumulado ^CDI (+0.1% ao dia)
        session.add_all(
            [
                PricePoint(ticker="BBAS3", ref_date=date(2026, 1, 10), close=20.0),
                PricePoint(ticker="BBAS3", ref_date=date(2026, 1, 11), close=22.0),
                PricePoint(ticker="BBAS3", ref_date=date(2026, 1, 12), close=22.0),
                PricePoint(ticker="BBAS3", ref_date=date(2026, 1, 13), close=22.0),
                PricePoint(
                    ticker=benchmarks.CDI_TICKER,
                    ref_date=date(2026, 1, 10),
                    close=100.0,
                ),
                PricePoint(
                    ticker=benchmarks.CDI_TICKER,
                    ref_date=date(2026, 1, 11),
                    close=100.1,
                ),
                PricePoint(
                    ticker=benchmarks.CDI_TICKER,
                    ref_date=date(2026, 1, 12),
                    close=100.2001,
                ),
                PricePoint(
                    ticker=benchmarks.CDI_TICKER,
                    ref_date=date(2026, 1, 13),
                    close=100.3003,
                ),
            ]
        )

        # Dia 10/01: compra 10 BBAS3 a R$ 20 (=200)
        session.add(
            Transaction(
                external_id="b3:tx:d10",
                ticker="BBAS3",
                asset_class="Ações",
                tx_type=TransactionType.BUY,
                trade_date=date(2026, 1, 10),
                quantity=10.0,
                unit_price=20.0,
                total_amount=200.0,
                fees=0.0,
                source="b3_extrato",
                created_at=now,
            )
        )
        # Dia 12/01: aporte em RF (R$ 1000) + compra 10 BBAS3 a R$ 22 (=220)
        session.add(
            Transaction(
                external_id="b3:tx:d12rf",
                ticker="CDB Inter 100% CDI",
                asset_class="Renda Fixa",
                tx_type=TransactionType.DEPOSIT,
                trade_date=date(2026, 1, 12),
                quantity=0.0,
                unit_price=0.0,
                total_amount=1000.0,
                fees=0.0,
                source="b3_extrato",
                created_at=now,
            )
        )
        session.add(
            Transaction(
                external_id="b3:tx:d12rv",
                ticker="BBAS3",
                asset_class="Ações",
                tx_type=TransactionType.BUY,
                trade_date=date(2026, 1, 12),
                quantity=10.0,
                unit_price=22.0,
                total_amount=220.0,
                fees=0.0,
                source="b3_extrato",
                created_at=now,
            )
        )
        # Dia 13/01: dividendo de R$ 14,40 (1% sobre 1440)
        session.add(
            IncomeEvent(
                external_id="b3:inc:d13",
                ticker="BBAS3",
                income_type=IncomeType.DIVIDENDO,
                pay_date=date(2026, 1, 13),
                net_amount=14.40,
                source="b3_extrato",
                created_at=now,
            )
        )
        session.commit()

        count1 = ledger.rebuild_portfolio_snapshots(session, as_of=date(2026, 1, 13))
        count2 = ledger.rebuild_portfolio_snapshots(session, as_of=date(2026, 1, 13))
        assert count1 == 4
        assert count2 == 4

        snaps = {s.ref_date: s for s in session.exec(select(PortfolioSnapshot)).all()}
        assert len(snaps) == 4
        # Dia 10: V=200, Q=100
        assert snaps[date(2026, 1, 10)].total_value == pytest.approx(200.0)
        assert snaps[date(2026, 1, 10)].quota_value == pytest.approx(100.0)
        # Dia 11: BBAS3 sobe +10% -> V=220, Q=110
        assert snaps[date(2026, 1, 11)].total_value == pytest.approx(220.0)
        assert snaps[date(2026, 1, 11)].quota_value == pytest.approx(110.0)
        # Dia 12: aportes puros (+1220) sem ganho -> V=1440, Q permanece 110
        assert snaps[date(2026, 1, 12)].total_value == pytest.approx(1440.0)
        assert snaps[date(2026, 1, 12)].quota_value == pytest.approx(110.0)
        # Dia 13: RF capitaliza +0.1% (1000 -> 1001) + dividendo 14.40 -> cota sobe
        assert snaps[date(2026, 1, 13)].total_value == pytest.approx(1441.0, abs=0.05)
        assert snaps[date(2026, 1, 13)].income_received == pytest.approx(14.40)
        assert snaps[date(2026, 1, 13)].quota_value > 111.0


def test_sync_from_pluggy_prefers_ledger_quantity_for_rented_shares(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Usa quantidade do ledger quando a Pluggy duplica ações alugadas (BTC)."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth":
            return httpx.Response(200, content=orjson.dumps({"apiKey": "k-rent"}))
        if request.url.path == "/investments":
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "totalPages": 1,
                        "results": [
                            {
                                "id": "inv-egie",
                                "type": "EQUITY",
                                "subtype": "STOCK",
                                "code": "EGIE3",
                                "quantity": 12,
                                "value": 25.95,
                                "balance": 311.4,
                                "status": "ACTIVE",
                            },
                            {
                                "id": "inv-itsa",
                                "type": "EQUITY",
                                "subtype": "STOCK",
                                "code": "ITSA3",
                                "quantity": 14,
                                "value": 13.84,
                                "balance": 193.76,
                                "status": "ACTIVE",
                            },
                        ],
                    }
                ),
            )
        if request.url.path == "/investments/inv-egie/transactions":
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "results": [
                            {
                                "id": "tx-egie-1",
                                "type": "BUY",
                                "quantity": 4,
                                "value": 28.00,
                                "amount": 112.00,
                                "netAmount": 112.00,
                                "tradeDate": "2026-10-01T00:00:00.000Z",
                            },
                            {
                                "id": "tx-egie-2",
                                "type": "BUY",
                                "quantity": 2,
                                "value": 26.50,
                                "amount": 53.00,
                                "netAmount": 53.00,
                                "tradeDate": "2026-11-01T00:00:00.000Z",
                            },
                        ]
                    }
                ),
            )
        if request.url.path == "/investments/inv-itsa/transactions":
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "results": [
                            {
                                "id": "tx-itsa-1",
                                "type": "BUY",
                                "quantity": 10,
                                "value": 12.00,
                                "amount": 120.00,
                                "netAmount": 120.00,
                                "tradeDate": "2026-10-05T00:00:00.000Z",
                            }
                        ]
                    }
                ),
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    with (
        caplog.at_level("WARNING", logger="app.services.pluggy_sync"),
        patch("app.core.config.PLUGGY_CLIENT_ID", "cli-1"),
        patch("app.core.config.PLUGGY_CLIENT_SECRET", "sec-1"),
        patch("app.core.config.PLUGGY_ITEM_ID", "item-rent"),
        Session(engine) as session,
    ):
        pluggy_sync.sync_from_pluggy(session, transport=transport)
        egie = session.exec(select(Asset).where(Asset.ticker == "EGIE3")).first()
        itsa = session.exec(select(Asset).where(Asset.ticker == "ITSA3")).first()

    assert egie is not None
    assert egie.quantity == pytest.approx(6.0)
    assert egie.avg_price == pytest.approx(27.50)

    assert itsa is not None
    assert itsa.quantity == pytest.approx(10.0)
    assert itsa.avg_price == pytest.approx(12.00)

    assert "Divergência de quantidade em EGIE3" in caplog.text
    assert "Divergência de quantidade em ITSA3" in caplog.text


def test_sync_from_pluggy_falls_back_to_pluggy_qty_without_positive_ledger(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Sem histórico ou com ledger zerado, mantém a quantidade da Pluggy."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth":
            return httpx.Response(200, content=orjson.dumps({"apiKey": "k-fb"}))
        if request.url.path == "/investments":
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "totalPages": 1,
                        "results": [
                            {
                                "id": "inv-taee",
                                "type": "EQUITY",
                                "subtype": "STOCK",
                                "code": "TAEE11",
                                "quantity": 15,
                                "value": 35.0,
                                "balance": 525.0,
                                "status": "ACTIVE",
                            },
                            {
                                "id": "inv-wizc",
                                "type": "EQUITY",
                                "subtype": "STOCK",
                                "code": "WIZC3",
                                "quantity": 20,
                                "value": 7.0,
                                "balance": 140.0,
                                "status": "ACTIVE",
                            },
                        ],
                    }
                ),
            )
        if request.url.path == "/investments/inv-taee/transactions":
            return httpx.Response(200, content=orjson.dumps({"results": []}))
        if request.url.path == "/investments/inv-wizc/transactions":
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "results": [
                            {
                                "id": "tx-wizc-1",
                                "type": "BUY",
                                "quantity": 5,
                                "value": 6.0,
                                "amount": 30.0,
                                "netAmount": 30.0,
                                "tradeDate": "2026-09-01T00:00:00.000Z",
                            },
                            {
                                "id": "tx-wizc-2",
                                "type": "SELL",
                                "quantity": 5,
                                "value": 6.5,
                                "amount": 32.5,
                                "netAmount": 32.5,
                                "tradeDate": "2026-09-15T00:00:00.000Z",
                            },
                        ]
                    }
                ),
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    with (
        caplog.at_level("WARNING", logger="app.services.pluggy_sync"),
        patch("app.core.config.PLUGGY_CLIENT_ID", "cli-1"),
        patch("app.core.config.PLUGGY_CLIENT_SECRET", "sec-1"),
        patch("app.core.config.PLUGGY_ITEM_ID", "item-fb"),
        Session(engine) as session,
    ):
        pluggy_sync.sync_from_pluggy(session, transport=transport)
        taee = session.exec(select(Asset).where(Asset.ticker == "TAEE11")).first()
        wizc = session.exec(select(Asset).where(Asset.ticker == "WIZC3")).first()

    assert taee is not None
    assert taee.quantity == pytest.approx(15.0)

    assert wizc is not None
    assert wizc.quantity == pytest.approx(20.0)
    assert "Ledger zerado para WIZC3" in caplog.text


def test_corporate_events_split_factor_inplit_and_amortization() -> None:
    """Valida SPLIT por fator, INPLIT divisor e AMORTIZATION em custo e TWR."""
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    with Session(engine) as session:
        cls_ac = AssetClass(name="Ações", target_pct=50.0, sort_order=1)
        cls_fii = AssetClass(name="FIIs", target_pct=50.0, sort_order=2)
        session.add(cls_ac)
        session.add(cls_fii)
        session.commit()
        session.refresh(cls_ac)
        session.refresh(cls_fii)
        assert cls_ac.id is not None and cls_fii.id is not None

        session.add(
            Asset(
                ticker="WEGE3",
                asset_class_id=cls_ac.id,
                quantity=0.0,
                avg_price=0.0,
                current_price=10.0,
            )
        )
        session.add(
            Asset(
                ticker="HGLG11",
                asset_class_id=cls_fii.id,
                quantity=0.0,
                avg_price=0.0,
                current_price=150.0,
            )
        )

        # WEGE3: compra 10 @ 100 -> split 10x (100 @ 10) -> inplit 5x (20 @ 50)
        session.add_all(
            [
                Transaction(
                    external_id="corp-buy-1",
                    ticker="WEGE3",
                    asset_class="Ações",
                    tx_type=TransactionType.BUY,
                    trade_date=date(2026, 1, 5),
                    quantity=10.0,
                    unit_price=100.0,
                    total_amount=1000.0,
                    fees=0.0,
                    source="manual",
                    created_at=now,
                ),
                Transaction(
                    external_id="corp-split-1",
                    ticker="WEGE3",
                    asset_class="Ações",
                    tx_type=TransactionType.SPLIT,
                    trade_date=date(2026, 1, 10),
                    quantity=0.0,
                    unit_price=10.0,
                    total_amount=0.0,
                    fees=0.0,
                    source="manual",
                    created_at=now,
                ),
                Transaction(
                    external_id="corp-inplit-1",
                    ticker="WEGE3",
                    asset_class="Ações",
                    tx_type=TransactionType.INPLIT,
                    trade_date=date(2026, 1, 15),
                    quantity=0.0,
                    unit_price=5.0,
                    total_amount=0.0,
                    fees=0.0,
                    source="manual",
                    created_at=now,
                ),
                # HGLG11: compra 10 @ 160 -> amortização de 100 -> PM cai p/ 150
                Transaction(
                    external_id="corp-fii-buy",
                    ticker="HGLG11",
                    asset_class="FIIs",
                    tx_type=TransactionType.BUY,
                    trade_date=date(2026, 1, 5),
                    quantity=10.0,
                    unit_price=160.0,
                    total_amount=1600.0,
                    fees=0.0,
                    source="manual",
                    created_at=now,
                ),
                Transaction(
                    external_id="corp-fii-amort",
                    ticker="HGLG11",
                    asset_class="FIIs",
                    tx_type=TransactionType.AMORTIZATION,
                    trade_date=date(2026, 1, 20),
                    quantity=10.0,
                    unit_price=10.0,
                    total_amount=100.0,
                    fees=0.0,
                    source="manual",
                    created_at=now,
                ),
            ]
        )
        session.commit()

        wege_txs = list(
            session.exec(select(Transaction).where(Transaction.ticker == "WEGE3")).all()
        )
        wege_pos = ledger.compute_position_from_ledger(wege_txs)
        assert wege_pos.quantity == pytest.approx(20.0)
        assert wege_pos.total_cost == pytest.approx(1000.0)
        assert wege_pos.avg_price == pytest.approx(50.0)

        hglg_txs = list(
            session.exec(
                select(Transaction).where(Transaction.ticker == "HGLG11")
            ).all()
        )
        hglg_pos = ledger.compute_position_from_ledger(hglg_txs)
        assert hglg_pos.quantity == pytest.approx(10.0)
        assert hglg_pos.total_cost == pytest.approx(1500.0)
        assert hglg_pos.avg_price == pytest.approx(150.0)

        ledger.rebuild_portfolio_snapshots(session)
        snap_amort = session.exec(
            select(PortfolioSnapshot).where(
                PortfolioSnapshot.ref_date == date(2026, 1, 20)
            )
        ).first()
        assert snap_amort is not None
        assert snap_amort.net_flow == pytest.approx(-100.0)


def test_bidirectional_dedup_b3_then_pluggy_no_duplicates() -> None:
    """Importar B3 antes da Pluggy evita duplicatas quando Pluggy sincroniza depois."""
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0, sort_order=1)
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
                current_price=27.0,
            )
        )
        # Já importado via B3
        session.add(
            Transaction(
                external_id="b3:tx:1",
                ticker="BBAS3",
                asset_class="Ações",
                tx_type=TransactionType.BUY,
                trade_date=date(2026, 10, 5),
                quantity=10.0,
                unit_price=25.0,
                total_amount=250.0,
                fees=0.0,
                source="b3_extrato",
                created_at=now,
            )
        )
        session.add(
            IncomeEvent(
                external_id="b3:inc:1",
                ticker="BBAS3",
                income_type=IncomeType.DIVIDENDO,
                pay_date=date(2026, 10, 10),
                net_amount=20.0,
                source="b3_extrato",
                created_at=now,
            )
        )
        session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth":
            return httpx.Response(200, content=orjson.dumps({"apiKey": "k-dedup"}))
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
                                "unitPrice": 27.0,
                                "value": 324.0,
                                "balance": 324.0,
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
                                "id": "pluggy-dup-buy",
                                "type": "BUY",
                                "quantity": 10,
                                "value": 25.0,
                                "amount": 250.0,
                                "netAmount": 250.0,
                                "tradeDate": "2026-10-05T00:00:00.000Z",
                            },
                            {
                                "id": "pluggy-dup-div",
                                "type": "DIVIDEND",
                                "amount": 20.0,
                                "netAmount": 20.0,
                                "tradeDate": "2026-10-10T00:00:00.000Z",
                            },
                            {
                                "id": "pluggy-new-buy",
                                "type": "BUY",
                                "quantity": 2,
                                "value": 26.0,
                                "amount": 52.0,
                                "netAmount": 52.0,
                                "tradeDate": "2026-10-12T00:00:00.000Z",
                            },
                        ]
                    }
                ),
            )
        return httpx.Response(404)

    with (
        patch("app.core.config.PLUGGY_CLIENT_ID", "cli-1"),
        patch("app.core.config.PLUGGY_CLIENT_SECRET", "sec-1"),
        patch("app.core.config.PLUGGY_ITEM_ID", "item-dedup"),
        Session(engine) as session,
    ):
        pluggy_sync.sync_from_pluggy(session, transport=httpx.MockTransport(handler))
        txs = session.exec(select(Transaction)).all()
        incs = session.exec(select(IncomeEvent)).all()

    assert len(txs) == 2
    assert len(incs) == 1
    assert {tx.external_id for tx in txs} == {"b3:tx:1", "pluggy:pluggy-new-buy"}


def test_compute_closed_positions_single_cycle_and_exclusion_when_reopened() -> None:
    """Apura ciclo único encerrado, proventos e exclui ativos ativos ou reabertos."""
    entries_by_ticker = {
        "PETR4": [
            ledger.LedgerEntry(
                trade_date=date(2025, 1, 10),
                tx_type=TransactionType.BUY,
                quantity=100.0,
                unit_price=30.0,
                total_amount=3000.0,
                fees=10.0,
            ),
            ledger.LedgerEntry(
                trade_date=date(2025, 3, 10),
                tx_type=TransactionType.SELL,
                quantity=40.0,
                unit_price=35.0,
                total_amount=1400.0,
                fees=4.0,
            ),
            ledger.LedgerEntry(
                trade_date=date(2025, 4, 20),
                tx_type=TransactionType.SELL,
                quantity=60.0,
                unit_price=40.0,
                total_amount=2400.0,
                fees=6.0,
            ),
        ],
        # Reaberto após zerar: não deve entrar
        "VALE3": [
            ledger.LedgerEntry(
                trade_date=date(2025, 1, 5),
                tx_type=TransactionType.BUY,
                quantity=10.0,
                unit_price=50.0,
                total_amount=500.0,
            ),
            ledger.LedgerEntry(
                trade_date=date(2025, 2, 5),
                tx_type=TransactionType.SELL,
                quantity=10.0,
                unit_price=60.0,
                total_amount=600.0,
            ),
            ledger.LedgerEntry(
                trade_date=date(2025, 5, 1),
                tx_type=TransactionType.BUY,
                quantity=5.0,
                unit_price=55.0,
                total_amount=275.0,
            ),
        ],
        # Sem saída: não deve entrar
        "ITUB4": [
            ledger.LedgerEntry(
                trade_date=date(2025, 1, 10),
                tx_type=TransactionType.BUY,
                quantity=50.0,
                unit_price=32.0,
                total_amount=1600.0,
            ),
        ],
    }
    incomes_by_ticker = {
        "PETR4": [
            ledger.LedgerIncome(
                pay_date=date(2025, 2, 15),
                income_type=IncomeType.DIVIDENDO,
                net_amount=120.0,
            ),
            ledger.LedgerIncome(
                pay_date=date(2025, 3, 25),
                income_type=IncomeType.JCP,
                net_amount=80.0,
            ),
        ]
    }
    meta_by_ticker = {
        "PETR4": ledger.ClosedPositionMeta(
            asset_type="acao", asset_class="Ações", divisible=False
        )
    }

    report = ledger.compute_closed_positions(
        entries_by_ticker, incomes_by_ticker, meta_by_ticker
    )
    assert report.summary.assets_count == 1
    assert len(report.items) == 1

    item = report.items[0]
    assert item.ticker == "PETR4"
    assert item.opened_at == date(2025, 1, 10)
    assert item.closed_at == date(2025, 4, 20)
    assert item.holding_days == 100
    assert item.qty_sold == pytest.approx(100.0)
    assert item.cost_sold_brl == pytest.approx(3010.0)
    assert item.proceeds_brl == pytest.approx(3790.0)
    assert item.fees_brl == pytest.approx(20.0)
    assert item.avg_buy_price == pytest.approx(30.10)
    assert item.avg_sell_price == pytest.approx(37.90)
    assert item.capital_gain_brl == pytest.approx(780.0)
    assert item.capital_gain_pct == pytest.approx(round(780.0 / 3010.0 * 100.0, 2))
    assert item.dividends_brl == pytest.approx(200.0)
    assert item.other_income_brl == pytest.approx(0.0)
    assert item.total_return_brl == pytest.approx(980.0)
    assert item.total_return_pct == pytest.approx(round(980.0 / 3010.0 * 100.0, 2))


def test_compute_closed_positions_multi_cycle_split_amort_and_rf() -> None:
    """Suporta múltiplos ciclos, split, excesso de amortização, RF e ordem DESC."""
    entries_by_ticker = {
        "HGLG11": [
            # Ciclo 1: compra 10 @ 100 (10d até venda pós split 2x -> 20 @ 50)
            ledger.LedgerEntry(
                trade_date=date(2025, 1, 1),
                tx_type=TransactionType.BUY,
                quantity=10.0,
                unit_price=100.0,
                total_amount=1000.0,
            ),
            ledger.LedgerEntry(
                trade_date=date(2025, 1, 5),
                tx_type=TransactionType.SPLIT,
                quantity=0.0,
                unit_price=2.0,
                total_amount=0.0,
            ),
            # Amortização excede custo 1000 em 50
            ledger.LedgerEntry(
                trade_date=date(2025, 1, 6),
                tx_type=TransactionType.AMORTIZATION,
                quantity=20.0,
                unit_price=52.5,
                total_amount=1050.0,
            ),
            ledger.LedgerEntry(
                trade_date=date(2025, 1, 11),
                tx_type=TransactionType.SELL,
                quantity=20.0,
                unit_price=55.0,
                total_amount=1100.0,
            ),
            # Ciclo 2 (20d depois): compra 10 @ 60, vende 10 @ 70 após 20d
            ledger.LedgerEntry(
                trade_date=date(2025, 2, 1),
                tx_type=TransactionType.BUY,
                quantity=10.0,
                unit_price=60.0,
                total_amount=600.0,
            ),
            ledger.LedgerEntry(
                trade_date=date(2025, 2, 21),
                tx_type=TransactionType.SELL,
                quantity=10.0,
                unit_price=70.0,
                total_amount=700.0,
            ),
        ],
        "CDB Teste": [
            ledger.LedgerEntry(
                trade_date=date(2025, 1, 1),
                tx_type=TransactionType.DEPOSIT,
                quantity=0.0,
                unit_price=0.0,
                total_amount=1000.0,
            ),
            ledger.LedgerEntry(
                trade_date=date(2025, 6, 1),
                tx_type=TransactionType.WITHDRAW,
                quantity=0.0,
                unit_price=0.0,
                total_amount=1080.0,
                fees=12.0,
            ),
        ],
    }
    incomes_by_ticker = {
        "HGLG11": [
            ledger.LedgerIncome(
                pay_date=date(2025, 1, 15),
                income_type=IncomeType.RENDIMENTO_FII,
                net_amount=30.0,
            ),
            ledger.LedgerIncome(
                pay_date=date(2025, 2, 15),
                income_type=IncomeType.OUTROS,
                net_amount=20.0,
            ),
        ]
    }
    meta_by_ticker = {
        "HGLG11": ledger.ClosedPositionMeta(asset_type="fii", asset_class="FIIs"),
        "CDB Teste": ledger.ClosedPositionMeta(
            asset_type="rf_titulo", asset_class="Renda Fixa", divisible=True
        ),
    }

    report = ledger.compute_closed_positions(
        entries_by_ticker, incomes_by_ticker, meta_by_ticker
    )
    assert report.summary.assets_count == 2
    assert [p.ticker for p in report.items] == ["CDB Teste", "HGLG11"]

    cdb = report.items[0]
    assert cdb.divisible is True
    assert cdb.qty_sold == 0.0
    assert cdb.cost_sold_brl == pytest.approx(1000.0)
    assert cdb.proceeds_brl == pytest.approx(1068.0)
    assert cdb.capital_gain_brl == pytest.approx(68.0)
    assert cdb.holding_days == 151

    fii = report.items[1]
    assert fii.opened_at == date(2025, 1, 1)
    assert fii.closed_at == date(2025, 2, 21)
    assert fii.holding_days == 30  # 10d ciclo 1 + 20d ciclo 2
    assert fii.qty_sold == pytest.approx(30.0)
    assert fii.cost_sold_brl == pytest.approx(600.0)
    assert fii.proceeds_brl == pytest.approx(1800.0)
    assert fii.dividends_brl == pytest.approx(30.0)
    assert fii.other_income_brl == pytest.approx(70.0)  # 50 excess amort + 20 OUTROS
    assert fii.total_return_brl == pytest.approx(1300.0)

    assert report.summary.total_cost_sold_brl == pytest.approx(1600.0)
    assert report.summary.total_proceeds_brl == pytest.approx(2868.0)
    assert report.summary.total_dividends_brl == pytest.approx(30.0)
    assert report.summary.total_other_income_brl == pytest.approx(70.0)
    assert report.summary.total_return_brl == pytest.approx(1368.0)


def test_pluggy_total_withdrawal_preserva_e_restaura_rv_do_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TOTAL_WITHDRAWAL da Pluggy não deve zerar RV quando o Ledger tem saldo ativo."""
    from datetime import UTC, datetime

    from app.services import pluggy, pluggy_sync

    now = datetime.now(UTC)
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0, band_pp=5.0, sort_order=1)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None

        # PETR4 já zerada por um sync anterior, mas com 2 compras reais no Ledger
        petr = Asset(
            ticker="PETR4",
            asset_class_id=cls.id,
            divisible=False,
            quantity=0.0,
            avg_price=41.095,
            current_price=39.79,
        )
        # XPCA11 realmente encerrada no Ledger (compra 10, venda 10)
        xpca = Asset(
            ticker="XPCA11",
            asset_class_id=cls.id,
            divisible=False,
            quantity=10.0,
            avg_price=7.56,
            current_price=6.29,
        )
        session.add(petr)
        session.add(xpca)
        session.add_all(
            [
                Transaction(
                    external_id="b3:tx:petr1",
                    ticker="PETR4",
                    asset_class="Ações",
                    tx_type=TransactionType.BUY,
                    trade_date=date(2026, 12, 7),
                    quantity=1.0,
                    unit_price=42.43,
                    total_amount=42.43,
                    fees=0.0,
                    source="b3_extrato",
                    created_at=now,
                ),
                Transaction(
                    external_id="b3:tx:petr2",
                    ticker="PETR4",
                    asset_class="Ações",
                    tx_type=TransactionType.BUY,
                    trade_date=date(2026, 12, 14),
                    quantity=1.0,
                    unit_price=39.76,
                    total_amount=39.76,
                    fees=0.0,
                    source="b3_extrato",
                    created_at=now,
                ),
                Transaction(
                    external_id="b3:tx:xpca_buy",
                    ticker="XPCA11",
                    asset_class="Ações",
                    tx_type=TransactionType.BUY,
                    trade_date=date(2026, 11, 1),
                    quantity=10.0,
                    unit_price=7.56,
                    total_amount=75.60,
                    fees=0.0,
                    source="b3_extrato",
                    created_at=now,
                ),
                Transaction(
                    external_id="b3:tx:xpca_sell",
                    ticker="XPCA11",
                    asset_class="Ações",
                    tx_type=TransactionType.SELL,
                    trade_date=date(2026, 12, 10),
                    quantity=10.0,
                    unit_price=6.30,
                    total_amount=63.00,
                    fees=0.0,
                    source="b3_extrato",
                    created_at=now,
                ),
            ]
        )
        session.commit()

        fake_invs = [
            {
                "id": "inv-petr4",
                "code": "PETR4",
                "name": "PETR4",
                "type": "EQUITY",
                "subtype": "STOCK",
                "status": "TOTAL_WITHDRAWAL",
                "quantity": 0,
                "balance": 0,
                "transactions": [],
            },
            {
                "id": "inv-xpca11",
                "code": "XPCA11",
                "name": "XPCA11",
                "type": "EQUITY",
                "subtype": "REAL_ESTATE_FUND",
                "status": "TOTAL_WITHDRAWAL",
                "quantity": 0,
                "balance": 0,
                "transactions": [],
            },
        ]
        monkeypatch.setattr(
            pluggy, "resolve_item_id", lambda explicit=None: "item-test"
        )
        monkeypatch.setattr(
            pluggy,
            "fetch_investments",
            lambda *args, **kwargs: fake_invs,
        )

        pluggy_sync.sync_from_pluggy(session)

        petr_after = session.exec(select(Asset).where(Asset.ticker == "PETR4")).first()
        xpca_after = session.exec(select(Asset).where(Asset.ticker == "XPCA11")).first()
        assert petr_after is not None
        assert petr_after.quantity == pytest.approx(2.0)
        assert petr_after.avg_price == pytest.approx(41.095)
        assert xpca_after is not None
        assert xpca_after.quantity == pytest.approx(0.0)
        assert xpca_after.avg_price == pytest.approx(0.0)
