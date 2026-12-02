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
    assert cdb_out.total_amount == pytest.approx(105.87)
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
    assert len(snaps) == 1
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
