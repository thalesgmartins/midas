"""Testes unitários do motor de valuation multi-método."""

from app.services.valuation import (
    ValuationInput,
    classify_asset_class,
    evaluate_asset,
)


def test_valuation_acao_multi_metodo() -> None:
    """Valida: Valuation acao multi metodo."""
    res = evaluate_asset(
        ValuationInput(
            ticker="BBSE3",
            class_name="Ações",
            current_price=36.0,
            avg_price=30.0,
            quantity=10,
            lpa=4.0,
            vpa=10.0,
            pl=9.0,
            roe=0.25,
            payout=0.40,
            div_12m=3.60,
            div_avg_5y=3.00,  # menor que 12m -> Bazin usa 3,00 / 0,06 = 50,00
        )
    )
    assert res.graham == 30.0  # sqrt(22.5 * 4 * 10) = 30.0
    assert res.bazin == 50.0  # 3.0 / 0.06
    assert res.growth_pct == 15.0  # 0.25 * (1 - 0.40) * 100
    assert res.peg == 0.6  # 9.0 / 15.0
    assert res.lynch == 60.0  # 4.0 * 15.0
    assert res.consensus_ceiling == 50.0  # mediana(30, 50, 60)
    assert res.effective_ceiling == 50.0
    assert res.status == "barato"
    assert res.dy_pct == 10.0
    assert res.yoc_pct == 12.0
    assert res.est_annual_income == 36.0
    assert res.est_monthly_income == 3.0


def test_valuation_fii_e_sobrescrita_manual() -> None:
    """Valida: Valuation fii e sobrescrita manual."""
    res = evaluate_asset(
        ValuationInput(
            ticker="HGLG11",
            class_name="FIIs",
            current_price=140.0,
            avg_price=150.0,
            quantity=12,
            manual_ceiling=135.0,
            vpa=160.0,
            pvp=0.875,
            div_12m=13.20,
            div_avg_5y=13.20,
        )
    )
    assert res.fii_pvp_fair == 160.0
    assert res.fii_yield_ceiling == 120.0  # 13.20 / 0.11
    assert res.consensus_ceiling == 140.0  # mediana(160, 120)
    assert res.using_manual_ceiling is True
    assert res.effective_ceiling == 135.0
    assert res.status == "caro"  # 140 > 135
    assert res.est_monthly_income == 13.2


def test_valuation_sem_dados() -> None:
    """Valida: Valuation sem dados."""
    inp = ValuationInput(ticker="WRLD11", class_name="ETFs", current_price=159.0)
    res = evaluate_asset(inp)
    assert res.consensus_ceiling is None
    assert res.status == "sem_dados"


def test_classify_asset_class_amplo_e_etf_other() -> None:
    """Valida classificação normalizada sem acentos mantendo ETFs/RF em other."""
    assert classify_asset_class("Fundo Imobiliário") == "fii"
    assert classify_asset_class("Fundos Imobiliários") == "fii"
    assert classify_asset_class("Fiagro") == "fii"
    assert classify_asset_class("Ação") == "stock"
    assert classify_asset_class("Stock") == "stock"
    assert classify_asset_class("BDR") == "stock"
    assert classify_asset_class("ETFs") == "other"
    assert classify_asset_class("Renda Fixa") == "other"
    assert classify_asset_class("Cripto") == "other"


def test_valuation_classes_amplas_calculam_precos_teto() -> None:
    """Garante que Fundo Imobiliário, Stock e BDR recebam modelos de valuation."""
    fii_res = evaluate_asset(
        ValuationInput(
            ticker="XPCA11",
            class_name="Fundo Imobiliário",
            current_price=9.0,
            vpa=10.0,
            div_12m=1.10,
            div_avg_5y=1.10,
        )
    )
    assert fii_res.fii_pvp_fair == 10.0
    assert fii_res.fii_yield_ceiling == 10.0
    assert fii_res.consensus_ceiling == 10.0
    assert fii_res.status == "justo"

    bdr_res = evaluate_asset(
        ValuationInput(
            ticker="AAPL34",
            class_name="BDR",
            current_price=50.0,
            lpa=5.0,
            vpa=20.0,
            div_12m=2.40,
            div_avg_5y=2.40,
        )
    )
    assert bdr_res.graham == 47.43
    assert bdr_res.bazin == 40.0
    assert bdr_res.pl == 10.0
    assert bdr_res.consensus_ceiling == 43.72


def test_valuation_payout_alto_preserva_graham_bazin_e_dy() -> None:
    """Garante que payout >= 1.0 zere growth sem perder Graham, Bazin ou DY."""
    res = evaluate_asset(
        ValuationInput(
            ticker="TAEE11",
            class_name="Ações",
            current_price=35.0,
            avg_price=30.0,
            quantity=10.0,
            lpa=4.0,
            vpa=10.0,
            roe=0.20,
            payout=1.15,
            div_12m=3.50,
            div_avg_5y=3.00,
        )
    )
    assert res.growth_pct == 0.0
    assert res.peg is None
    assert res.lynch is None
    assert res.graham == 30.0
    assert res.bazin == 50.0
    assert res.consensus_ceiling == 40.0
    assert res.dy_pct == 10.0
    assert res.est_monthly_income == 2.92
    assert res.status == "justo"


def test_valuation_div_parcial_e_sanitizacao_nan_inf() -> None:
    """Valida fallback de proventos e descarte de entradas NaN ou infinitas."""
    res_only_5y = evaluate_asset(
        ValuationInput(
            ticker="BBAS3",
            class_name="Ações",
            current_price=25.0,
            div_12m=None,
            div_avg_5y=2.40,
        )
    )
    assert res_only_5y.bazin == 40.0
    assert res_only_5y.dy_pct is None

    res_nan = evaluate_asset(
        ValuationInput(
            ticker="NAN3",
            class_name="Ações",
            current_price=float("nan"),
            quantity=float("inf"),
            lpa=float("inf"),
            vpa=float("nan"),
            pl=float("nan"),
            roe=float("inf"),
            payout=0.4,
            div_12m=float("nan"),
        )
    )
    assert res_nan.current_price == 0.0
    assert res_nan.est_annual_income == 0.0
    assert res_nan.consensus_ceiling is None
    assert res_nan.pl is None
    assert res_nan.status == "sem_dados"
