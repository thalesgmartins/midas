"""Testes unitários das agregações, relatórios e aplicação de aportes."""

from sqlmodel import Session, select

from app.database.models import (
    Asset,
    AssetClass,
    AssetFundamentals,
    AssetStatus,
    Transaction,
    TransactionType,
)
from app.database.session import engine
from app.services import portfolio
from app.services.rebalance import Buy, ClassReport, Plan


def test_summary_classe_valor_zero_sem_zero_division() -> None:
    """Garante que classes com valor total zero não gerem ZeroDivisionError."""
    with Session(engine) as session:
        cls_rv = AssetClass(name="Ações", target_pct=50.0)
        cls_rf = AssetClass(name="Renda Fixa", target_pct=50.0)
        session.add(cls_rv)
        session.add(cls_rf)
        session.commit()
        session.refresh(cls_rv)
        session.refresh(cls_rf)
        assert cls_rv.id is not None and cls_rf.id is not None

        session.add(
            Asset(
                ticker="PETR4",
                asset_class_id=cls_rv.id,
                segment="Energia",
                quantity=10.0,
                current_price=0.0,
                weight=1.0,
            )
        )
        session.add(
            Asset(
                ticker="CDB",
                asset_class_id=cls_rf.id,
                segment="Renda Fixa",
                divisible=True,
                balance=0.0,
                weight=1.0,
            )
        )
        session.commit()

        res = portfolio.summary(session)
        assert res.total == 0.0
        assert res.segments["Ações"] == [("Energia", 0.0, 0.0)]
        # Ativo RF zerado (balance <= 0.01) fica oculto das visões ativas
        assert "Renda Fixa" not in res.segments
        assert res.asset_count == 1


def test_group_ideal_zero_para_peso_negativo_ou_em_revisao() -> None:
    """Garante que peso <= 0 ou ativo em revisão tenham ideal igual a zero."""
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=40.0)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None

        session.add(
            Asset(
                ticker="ITSA4",
                asset_class_id=cls.id,
                quantity=10.0,
                current_price=10.0,
                weight=2.0,
                status=AssetStatus.ATIVO,
            )
        )
        session.add(
            Asset(
                ticker="NEG3",
                asset_class_id=cls.id,
                quantity=5.0,
                current_price=10.0,
                weight=-1.0,
                status=AssetStatus.ATIVO,
            )
        )
        session.add(
            Asset(
                ticker="REV3",
                asset_class_id=cls.id,
                quantity=5.0,
                current_price=10.0,
                weight=3.0,
                status=AssetStatus.EM_REVISAO,
            )
        )
        session.commit()

        res = portfolio.summary(session)
        by_ticker = {r.asset.ticker: r for r in res.groups[0].rows}
        assert by_ticker["ITSA4"].ideal == 40.0
        assert by_ticker["NEG3"].ideal == 0.0
        assert by_ticker["REV3"].ideal == 0.0


def test_valuation_report_classifica_nomes_amplos_e_conta_justo() -> None:
    """Valida classificação ampla de classes e contagem de margem igual a 0.0."""
    with Session(engine) as session:
        c_fii = AssetClass(name="Fundo Imobiliário", target_pct=25.0)
        c_fiagro = AssetClass(name="Fiagro", target_pct=15.0)
        c_stock = AssetClass(name="Stock", target_pct=25.0)
        c_bdr = AssetClass(name="BDR", target_pct=15.0)
        c_etf = AssetClass(name="ETFs", target_pct=20.0)
        for cls in (c_fii, c_fiagro, c_stock, c_bdr, c_etf):
            session.add(cls)
        session.commit()
        for cls in (c_fii, c_fiagro, c_stock, c_bdr, c_etf):
            session.refresh(cls)
            assert cls.id is not None

        a_fii = Asset(
            ticker="HGLG11",
            asset_class_id=c_fii.id,  # type: ignore[arg-type]
            quantity=10.0,
            current_price=100.0,
            price_ceiling=100.0,
        )
        a_fiagro = Asset(
            ticker="XPCA11",
            asset_class_id=c_fiagro.id,  # type: ignore[arg-type]
            quantity=10.0,
            current_price=10.0,
        )
        a_stock = Asset(
            ticker="AAPL",
            asset_class_id=c_stock.id,  # type: ignore[arg-type]
            quantity=2.0,
            current_price=200.0,
        )
        a_bdr = Asset(
            ticker="AAPL34",
            asset_class_id=c_bdr.id,  # type: ignore[arg-type]
            quantity=5.0,
            current_price=50.0,
        )
        a_etf = Asset(
            ticker="IVVB11",
            asset_class_id=c_etf.id,  # type: ignore[arg-type]
            quantity=1.0,
            current_price=300.0,
        )
        for asset in (a_fii, a_fiagro, a_stock, a_bdr, a_etf):
            session.add(asset)
        session.commit()
        session.refresh(a_stock)
        assert a_stock.id is not None
        session.add(
            AssetFundamentals(
                asset_id=a_stock.id,
                lpa=20.0,
                vpa=100.0,
                div_12m=15.0,
                div_avg_5y=15.0,
            )
        )
        session.commit()

        rep = portfolio.valuation_report(session)
        assert {r.ticker for r in rep.fiis} == {"HGLG11", "XPCA11"}
        assert {r.ticker for r in rep.stocks} == {"AAPL", "AAPL34"}
        assert {r.ticker for r in rep.others} == {"IVVB11"}
        hglg = next(r for r in rep.fiis if r.ticker == "HGLG11")
        assert hglg.margin_of_safety_pct == 0.0
        assert hglg.status == "justo"
        assert rep.opportunity_count == 2
        assert rep.evaluated_count == 2


def test_apply_contribution_plan_atualiza_pm_e_saldo() -> None:
    """Valida atualização de quantidade, preço médio ponderado e saldo de RF."""
    with Session(engine) as session:
        c_rv = AssetClass(name="Ações", target_pct=50.0)
        c_rf = AssetClass(name="Renda Fixa", target_pct=50.0)
        session.add(c_rv)
        session.add(c_rf)
        session.commit()
        session.refresh(c_rv)
        session.refresh(c_rf)
        assert c_rv.id is not None and c_rf.id is not None

        session.add(
            Asset(
                ticker="NEW3",
                asset_class_id=c_rv.id,
                quantity=0.0,
                avg_price=0.0,
                current_price=20.0,
            )
        )
        session.add(
            Asset(
                ticker="OLD3",
                asset_class_id=c_rv.id,
                quantity=10.0,
                avg_price=10.0,
                current_price=20.0,
            )
        )
        session.add(
            Asset(
                ticker="CDB",
                asset_class_id=c_rf.id,
                divisible=True,
                balance=500.0,
            )
        )
        session.commit()

        cls_rep = ClassReport(
            "Ações",
            200.0,
            28.6,
            50.0,
            5.0,
            "pp",
            45.0,
            55.0,
            550.0,
            350.0,
        )
        plan = Plan(
            amount=400.0,
            total_before=700.0,
            total_after=1100.0,
            classes=[cls_rep],
            buys=[
                Buy("NEW3", "Ações", units=5, price=20.0, amount=100.0),
                Buy("OLD3", "Ações", units=10, price=20.0, amount=200.0),
                Buy("CDB", "Renda Fixa", units=100.0, price=0.0, amount=100.0),
            ],
            excluded=[],
            leftover=0.0,
        )
        updated = portfolio.apply_contribution_plan(session, plan)
        assert updated == 3

        _, assets = portfolio.load(session)
        by_t = {a.ticker: a for a in assets}
        assert by_t["NEW3"].quantity == 5.0
        assert by_t["NEW3"].avg_price == 20.0
        assert by_t["OLD3"].quantity == 20.0
        assert by_t["OLD3"].avg_price == 15.0
        assert by_t["CDB"].balance == 600.0

        txs = list(session.exec(select(Transaction)).all())
        assert len(txs) == 3
        tx_by_ticker = {tx.ticker: tx for tx in txs}
        assert tx_by_ticker["NEW3"].tx_type == TransactionType.BUY
        assert tx_by_ticker["NEW3"].quantity == 5.0
        assert tx_by_ticker["NEW3"].unit_price == 20.0
        assert tx_by_ticker["NEW3"].total_amount == 100.0
        assert tx_by_ticker["NEW3"].source == "aporte"
        assert tx_by_ticker["OLD3"].tx_type == TransactionType.BUY
        assert tx_by_ticker["OLD3"].quantity == 10.0
        assert tx_by_ticker["OLD3"].total_amount == 200.0
        assert tx_by_ticker["OLD3"].source == "aporte"
        assert tx_by_ticker["CDB"].tx_type == TransactionType.DEPOSIT
        assert tx_by_ticker["CDB"].quantity == 0.0
        assert tx_by_ticker["CDB"].total_amount == 100.0
        assert tx_by_ticker["CDB"].source == "aporte"


def test_asset_type_governs_valuation_for_etf_in_rf_or_exterior_class() -> None:
    """AssetType garante que LFTB11 em RF e WRLD11 em Exterior não virem FIIs."""
    from app.database.models import AssetType

    with Session(engine) as session:
        c_rf = AssetClass(name="Renda Fixa", target_pct=40.0)
        c_ext = AssetClass(name="Exterior", target_pct=30.0)
        c_div = AssetClass(name="Dividendos", target_pct=30.0)
        session.add_all([c_rf, c_ext, c_div])
        session.commit()
        for cls in (c_rf, c_ext, c_div):
            session.refresh(cls)
            assert cls.id is not None

        lftb = Asset(
            ticker="LFTB11",
            asset_class_id=c_rf.id,  # type: ignore[arg-type]
            asset_type=AssetType.ETF,
            quantity=10.0,
            avg_price=100.0,
            current_price=105.0,
        )
        wrld = Asset(
            ticker="WRLD11",
            asset_class_id=c_ext.id,  # type: ignore[arg-type]
            asset_type=AssetType.ETF,
            quantity=5.0,
            avg_price=110.0,
            current_price=120.0,
        )
        petr = Asset(
            ticker="PETR4",
            asset_class_id=c_div.id,  # type: ignore[arg-type]
            asset_type=AssetType.ACAO,
            quantity=20.0,
            avg_price=30.0,
            current_price=32.0,
        )
        session.add_all([lftb, wrld, petr])
        session.commit()
        session.refresh(petr)
        assert petr.id is not None
        session.add(
            AssetFundamentals(
                asset_id=petr.id,
                lpa=8.0,
                vpa=30.0,
                pl=4.0,
                roe=0.25,
                payout=0.5,
                div_12m=4.5,
                div_avg_5y=4.2,
            )
        )
        session.commit()

        rep = portfolio.valuation_report(session)
        assert {r.ticker for r in rep.fiis} == set()
        assert {r.ticker for r in rep.others} == {"LFTB11", "WRLD11"}
        assert {r.ticker for r in rep.stocks} == {"PETR4"}
        petr_val = rep.stocks[0]
        assert petr_val.bazin is not None
        assert petr_val.graham is not None


def test_zeroed_assets_hidden_from_active_views_but_kept_in_db_and_metas() -> None:
    """Ativos zerados são filtrados de summary/valuation/motor mas preservados."""
    from fastapi.testclient import TestClient

    from app.main import app

    with Session(engine) as session:
        c_rv = AssetClass(name="Ações", target_pct=50.0)
        c_rf = AssetClass(name="Renda Fixa", target_pct=50.0)
        session.add_all([c_rv, c_rf])
        session.commit()
        session.refresh(c_rv)
        session.refresh(c_rf)
        assert c_rv.id is not None and c_rf.id is not None

        session.add_all(
            [
                Asset(
                    ticker="WEGE3",
                    asset_class_id=c_rv.id,
                    quantity=10.0,
                    avg_price=40.0,
                    current_price=45.0,
                    weight=1.0,
                ),
                Asset(
                    ticker="OIBR3",
                    asset_class_id=c_rv.id,
                    quantity=0.0,
                    avg_price=0.0,
                    current_price=1.0,
                    weight=1.0,
                ),
                Asset(
                    ticker="CDB Encerrado",
                    asset_class_id=c_rf.id,
                    divisible=True,
                    balance=0.0,
                    weight=1.0,
                ),
            ]
        )
        session.commit()

        sum_rep = portfolio.summary(session)
        active_tickers = {r.asset.ticker for g in sum_rep.groups for r in g.rows}
        assert active_tickers == {"WEGE3"}
        assert sum_rep.asset_count == 1

        val_rep = portfolio.valuation_report(session)
        assert [r.ticker for r in val_rep.stocks] == ["WEGE3"]

        _, eng_assets = portfolio.to_engine_inputs(session)
        assert [a.ticker for a in eng_assets] == ["WEGE3"]

    with TestClient(app) as client:
        metas_ativos = client.get("/metas?aba=ativos")
        assert metas_ativos.status_code == 200
        assert "WEGE3" in metas_ativos.text
        assert "OIBR3" in metas_ativos.text
        assert "CDB Encerrado" in metas_ativos.text
