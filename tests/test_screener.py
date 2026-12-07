"""Testes unitários do Screener de oportunidades e Watchlist."""

from sqlmodel import Session

from app.database.models import Asset, AssetClass, WatchlistAsset
from app.database.session import engine
from app.services.screener import (
    add_candidate,
    risk_flags,
    score_candidate,
    screener_report,
    toggle_watchlist,
)
from app.services.valuation import ValuationInput, evaluate_asset


def test_score_acao_perene_com_margem_e_qualidade() -> None:
    """Valida: Score acao perene com margem e qualidade."""
    rec = WatchlistAsset(
        ticker="TAEE11",
        class_name="Ações",
        segment="Energia",
        is_perennial=True,
        current_price=30.0,
        lpa=4.5,
        vpa=20.0,
        pl=6.7,
        roe=0.22,
        payout=0.50,
        div_12m=3.20,
        div_avg_5y=3.00,
        profit_margin=0.45,
        debt_to_equity=70.0,
        drawdown_52w=-5.0,
    )
    val = evaluate_asset(
        ValuationInput(
            ticker=rec.ticker,
            class_name=rec.class_name,
            current_price=30.0,
            lpa=rec.lpa,
            vpa=rec.vpa,
            pl=rec.pl,
            roe=rec.roe,
            payout=rec.payout,
            div_12m=rec.div_12m,
            div_avg_5y=rec.div_avg_5y,
        )
    )
    assert risk_flags(rec, val) == []
    assert score_candidate(rec, val) >= 85


def test_value_trap_penalizado_e_sinalizado() -> None:
    """Valida: Value trap penalizado e sinalizado."""
    trap = WatchlistAsset(
        ticker="TEND3",
        class_name="Ações",
        segment="Construção",
        is_perennial=False,
        current_price=8.0,
        lpa=3.5,
        vpa=15.0,
        pl=2.3,
        roe=0.20,
        payout=0.10,
        profit_margin=0.03,
        debt_to_equity=260.0,
        drawdown_52w=-48.0,
    )
    val = evaluate_asset(
        ValuationInput(
            ticker=trap.ticker,
            class_name=trap.class_name,
            current_price=8.0,
            lpa=trap.lpa,
            vpa=trap.vpa,
            pl=trap.pl,
            roe=trap.roe,
            payout=trap.payout,
        )
    )
    flags = risk_flags(trap, val)
    assert any("Queda forte" in f for f in flags)
    assert "Alavancagem alta" in flags
    assert "Margem baixa" in flags
    assert "Possível distorção" in flags
    assert score_candidate(trap, val) <= 20


def test_screener_cobertura_besst_e_watchlist() -> None:
    """Valida: Screener cobertura besst e watchlist."""
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None

        session.add(
            Asset(
                ticker="EGIE3",
                asset_class_id=cls.id,
                segment="Energia",
                quantity=5,
                current_price=25,
            )
        )
        session.commit()

        cand = add_candidate(
            session, ticker="SAPR11", class_name="Ações", segment="Saneamento"
        )
        assert cand.id is not None
        assert cand.in_watchlist is True
        assert cand.is_perennial is True

        report = screener_report(session, scope="watchlist")
        assert len(report.items) == 1
        assert report.items[0].record.ticker == "SAPR11"
        assert "Energia" in report.covered_besst
        assert "Saneamento" in report.missing_besst

        toggled = toggle_watchlist(session, cand.id)
        assert toggled is not None
        assert toggled.in_watchlist is False


def test_screener_fii_value_trap_detecta_dy_extremo_e_queda_proventos() -> None:
    """Corrige retorno antecipado de FIIs: detecta DY > 18% e queda de proventos."""
    fii_trap = WatchlistAsset(
        ticker="TRAP11",
        class_name="FIIs",
        segment="Papel · High Yield",
        current_price=50.0,
        vpa=85.0,
        pvp=0.59,
        div_12m=10.0,  # DY = 20% (> 18%)
        div_avg_5y=13.0,  # 10.0 < 0.85 * 13.0 (11.05)
        drawdown_52w=-35.0,
    )
    val = evaluate_asset(
        ValuationInput(
            ticker=fii_trap.ticker,
            class_name=fii_trap.class_name,
            segment=fii_trap.segment,
            current_price=50.0,
            vpa=fii_trap.vpa,
            pvp=fii_trap.pvp,
            div_12m=fii_trap.div_12m,
            div_avg_5y=fii_trap.div_avg_5y,
        )
    )
    flags = risk_flags(fii_trap, val)
    assert any("Queda forte" in f for f in flags)
    assert any("Desconto extremo" in f for f in flags)
    assert any("DY extremo" in f for f in flags)
    assert any("Queda de proventos" in f for f in flags)


def test_screener_calibracao_pegy_financeiras_teto_45_e_breakdown() -> None:
    """Valida PEGY, compensação financeira, payout>100%, teto 45 e sub_class."""
    from app.services.screener import score_candidate_with_breakdown

    # Seguradora asset-light com ROE alto e PEGY baixo -> compensação financeira +10
    bbse = WatchlistAsset(
        ticker="BBSE3",
        class_name="Ações",
        segment="Seguros",
        is_perennial=True,
        current_price=36.0,
        lpa=4.0,
        vpa=6.0,
        pl=9.0,
        pvp=6.0,
        roe=0.65,
        payout=0.85,
        div_12m=3.60,
        div_avg_5y=3.20,
        profit_margin=0.40,
        drawdown_52w=-5.0,
    )
    val_bbse = evaluate_asset(
        ValuationInput(
            ticker=bbse.ticker,
            class_name=bbse.class_name,
            segment=bbse.segment,
            current_price=36.0,
            lpa=bbse.lpa,
            vpa=bbse.vpa,
            pl=bbse.pl,
            pvp=bbse.pvp,
            roe=bbse.roe,
            payout=bbse.payout,
            div_12m=bbse.div_12m,
            div_avg_5y=bbse.div_avg_5y,
            drawdown_52w=bbse.drawdown_52w,
            profit_margin=bbse.profit_margin,
        )
    )
    score_bbse, breakdown_bbse = score_candidate_with_breakdown(bbse, val_bbse)
    assert score_bbse >= 85
    assert any("Financeira ROE" in line for line in breakdown_bbse)
    assert any("PEGY" in line for line in breakdown_bbse)

    # FII com 2+ flags e excelente margem/P/VP fica travado no teto 45
    trap_fii = WatchlistAsset(
        ticker="VGHF11",
        class_name="FIIs",
        segment="Papel · Multiestratégia",
        current_price=5.0,
        vpa=8.5,  # P/VP = 0.59 (< 0.65 -> flag 1)
        pvp=0.59,
        div_12m=0.80,  # DY = 16% (dentro da faixa alvo 12.5%+4%)
        div_avg_5y=1.10,  # corte > 15% -> flag 2
        drawdown_52w=-10.0,
    )
    val_trap = evaluate_asset(
        ValuationInput(
            ticker=trap_fii.ticker,
            class_name=trap_fii.class_name,
            segment=trap_fii.segment,
            current_price=5.0,
            vpa=trap_fii.vpa,
            pvp=trap_fii.pvp,
            div_12m=trap_fii.div_12m,
            div_avg_5y=trap_fii.div_avg_5y,
            drawdown_52w=trap_fii.drawdown_52w,
        )
    )
    score_trap, breakdown_trap = score_candidate_with_breakdown(trap_fii, val_trap)
    assert len(val_trap.risk_flags) >= 2
    assert score_trap <= 45
    assert any("Teto anti-value-trap" in line for line in breakdown_trap)

    # Screener report preenche sub_class e score_breakdown
    with Session(engine) as session:
        session.add(bbse)
        session.add(trap_fii)
        session.commit()
        rep = screener_report(session)
        by_tk = {item.record.ticker: item for item in rep.items}
        assert by_tk["BBSE3"].sub_class == "Seguradora"
        assert by_tk["VGHF11"].sub_class == "FII Papel"
        assert by_tk["BBSE3"].score_breakdown
        assert by_tk["VGHF11"].score <= 45


def test_b3_catalog_exclui_etfs_11_e_heuristica_de_nome() -> None:
    """ETFs terminados em 11 e por nome nunca entram como FIIs no catálogo B3."""
    from unittest.mock import patch

    import orjson

    from app.services.b3_catalog import fetch_b3_liquid_universe, is_etf_item

    for etf in (
        "SMAL11",
        "SPXI11",
        "NASD11",
        "XINA11",
        "BOVA11",
        "IVVB11",
        "WRLD11",
        "DIVO11",
        "HASH11",
        "QBTC11",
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
        "B5P211",
        "TECE11",
        "EURP11",
        "ACWI11",
    ):
        assert is_etf_item(etf) is True

    assert is_etf_item("NOVO11", "TREND EUROPA FUNDO DE INDICE") is True
    assert is_etf_item("XYZB11", "ISHARES MSCI BRAZIL") is True
    assert is_etf_item("EXTE11", "FUNDO DE INVESTIMENTO NO EXTERIOR") is True
    assert is_etf_item("ABCX11", "GLOBAL TECH ETF") is True
    assert is_etf_item("HGLG11", "CSHG LOGISTICA FII") is False
    assert is_etf_item("MXRF11", "MAXI RENDA FII") is False

    payload = orjson.dumps(
        {
            "stocks": [
                {
                    "stock": "SMAL11",
                    "name": "ISHARES BMFBOVESPA SMALL CAP",
                    "type": "fund",
                    "volume": 500_000,
                    "close": 100.0,
                },
                {
                    "stock": "IVVB11",
                    "name": "ISHARES S&P 500",
                    "type": "fund",
                    "volume": 300_000,
                    "close": 330.0,
                },
                {
                    "stock": "XXXX11",
                    "name": "TREND CRYPTO ETF",
                    "type": "fund",
                    "volume": 400_000,
                    "close": 50.0,
                },
                {
                    "stock": "HGLG11",
                    "name": "CSHG LOGISTICA FII",
                    "type": "fund",
                    "volume": 200_000,
                    "close": 160.0,
                },
                {
                    "stock": "BBAS3",
                    "name": "BANCO DO BRASIL",
                    "type": "stock",
                    "sector": "Finance",
                    "volume": 1_000_000,
                    "close": 25.0,
                },
            ]
        }
    )

    class _FakeResp:
        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return payload

    with patch("app.services.b3_catalog.urlopen", return_value=_FakeResp()):
        items = fetch_b3_liquid_universe()

    tickers = {t for t, _, _, _ in items}
    assert "HGLG11" in tickers
    assert "BBAS3" in tickers
    assert "SMAL11" not in tickers
    assert "IVVB11" not in tickers
    assert "XXXX11" not in tickers


def test_screener_sincroniza_segmento_da_carteira_para_watchlist() -> None:
    """Asset.segment da carteira prevalece sobre segmento genérico no Screener."""
    from unittest.mock import patch

    from sqlmodel import select

    from app.database.models import Asset, AssetClass
    from app.services.fundamentals import TickerSnapshot
    from app.services.screener import update_screener_data

    with Session(engine) as session:
        cls_fii = AssetClass(name="FIIs", target_pct=100.0, sort_order=1)
        session.add(cls_fii)
        session.commit()
        session.refresh(cls_fii)
        assert cls_fii.id is not None

        session.add(
            Asset(
                ticker="VGHF11",
                asset_class_id=cls_fii.id,
                segment="Papel · Multiestratégia",
                quantity=50.0,
                avg_price=8.5,
                current_price=7.8,
            )
        )
        session.add(
            WatchlistAsset(
                ticker="VGHF11",
                class_name="FIIs",
                segment="FII",
                current_price=7.8,
                vpa=8.6,
                pvp=0.91,
                div_12m=0.98,
            )
        )
        session.commit()

        # 1) screener_report sincroniza e classifica como FII Papel (12.5%)
        rep = screener_report(session)
        vghf_item = next(i for i in rep.items if i.record.ticker == "VGHF11")
        assert vghf_item.record.segment == "Papel · Multiestratégia"
        assert vghf_item.sub_class == "FII Papel"
        assert vghf_item.valuation.fii_target_yield_pct == 12.5

        # 2) update_screener_data também sincroniza Asset.segment -> WatchlistAsset
        vghf_db = session.exec(
            select(WatchlistAsset).where(WatchlistAsset.ticker == "VGHF11")
        ).first()
        assert vghf_db is not None
        vghf_db.segment = "FII"
        session.add(vghf_db)
        session.commit()

        fake_snap = TickerSnapshot(
            ticker="VGHF11",
            price=7.9,
            lpa=None,
            vpa=8.6,
            pl=None,
            pvp=0.92,
            roe=None,
            payout=None,
            div_12m=0.98,
            div_avg_5y=1.0,
        )
        with (
            patch(
                "app.services.screener.fetch_many_snapshots",
                return_value=({"VGHF11": fake_snap}, []),
            ),
            patch("app.services.screener.fetch_cvm_fii_vpa_map", return_value={}),
        ):
            updated, _failed = update_screener_data(session)

        assert updated >= 1
        session.refresh(vghf_db)
        assert vghf_db.segment == "Papel · Multiestratégia"
