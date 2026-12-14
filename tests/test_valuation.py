"""Testes unitários do motor de valuation multi-método."""

from app.services.valuation import (
    ValuationInput,
    classify_asset_class,
    detect_value_trap_flags,
    evaluate_asset,
)


def test_valuation_acao_multi_metodo() -> None:
    """Valida: Valuation acao multi metodo (incluindo PEGY e campos de memória)."""
    res = evaluate_asset(
        ValuationInput(
            ticker="ITUB4",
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
    # g_eff = 15 + min(10, 12) = 25 -> pegy = 9/25 = 0.36; lynch = 4*min(25,20) = 80
    assert res.pegy == 0.36
    assert res.lynch == 80.0
    assert res.consensus_ceiling == 50.0  # mediana(30, 50, 80)
    assert res.effective_ceiling == 50.0
    assert res.lpa == 4.0
    assert res.vpa == 10.0
    assert res.div_avg_5y == 3.0
    assert res.payout == 0.4
    assert res.status == "barato"
    assert res.dy_pct == 10.0
    assert res.yoc_pct == 12.0
    assert res.est_annual_income == 36.0
    assert res.est_monthly_income == 3.0


def test_valuation_fii_e_sobrescrita_manual() -> None:
    """Valida FII Tijolo (10%), Papel (12,5%) e sobrescrita manual."""
    res_tijolo = evaluate_asset(
        ValuationInput(
            ticker="HGLG11",
            class_name="FIIs",
            segment="Tijolo · Logística",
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
    assert res_tijolo.fii_pvp_fair == 160.0
    assert res_tijolo.fii_yield_ceiling == 132.0  # 13.20 / 0.10 (Tijolo)
    assert res_tijolo.consensus_ceiling == 146.0  # mediana(160, 132)
    assert res_tijolo.using_manual_ceiling is True
    assert res_tijolo.effective_ceiling == 135.0
    assert res_tijolo.status == "caro"  # 140 > 135
    assert res_tijolo.est_monthly_income == 13.2

    res_papel = evaluate_asset(
        ValuationInput(
            ticker="KNCR11",
            class_name="FIIs",
            segment="Papel · High Grade",
            current_price=100.0,
            vpa=100.0,
            div_12m=12.50,
            div_avg_5y=12.50,
        )
    )
    assert res_papel.fii_yield_ceiling == 100.0  # 12.50 / 0.125 (Papel)
    assert res_papel.consensus_ceiling == 100.0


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
            segment="Fiagro · Papel",
            current_price=9.0,
            vpa=10.0,
            div_12m=1.25,
            div_avg_5y=1.25,
        )
    )
    assert fii_res.fii_pvp_fair == 10.0
    assert fii_res.fii_yield_ceiling == 10.0  # 1.25 / 0.125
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


def test_valuation_asset_light_exclui_graham_do_consenso() -> None:
    """Seguradoras/corretoras e ROE>=30% & P/VP>=3.5 exibem Graham fora do consenso."""
    bbse = evaluate_asset(
        ValuationInput(
            ticker="BBSE3",
            class_name="Ações",
            segment="Seguros",
            current_price=36.0,
            lpa=4.0,
            vpa=6.0,  # Graham = sqrt(22.5 * 4 * 6) = 23.24 (muito baixo p/ seguradora)
            pl=9.0,
            roe=0.65,
            payout=0.85,  # g=9.75%; DY=10% -> g_eff=19.75% -> lynch=4*19.75=79.0
            div_12m=3.60,
            div_avg_5y=3.00,  # Bazin = 50.0
        )
    )
    assert bbse.graham == 23.24  # continua exibido
    assert bbse.bazin == 50.0
    assert bbse.lynch == 79.0
    # Consenso usa apenas Bazin e Lynch: mediana(50.0, 79.0) = 64.5
    assert bbse.consensus_ceiling == 64.5
    assert bbse.graham_excluded_reason == "asset_light"
    assert bbse.bazin_div_source == "div_avg_5y"
    assert bbse.bazin_div_brl == 3.0
    assert bbse.methods_used == ("bazin", "lynch")
    assert bbse.audit == {
        "bazin_div_source": "div_avg_5y",
        "bazin_div_brl": 3.0,
        "graham_excluded_reason": "asset_light",
        "methods_used": ["bazin", "lynch"],
    }


def test_valuation_audit_div_12m_and_fii_methods_used() -> None:
    """Valida audit de ValuationResult quando div_12m vence min(12m, 5a) e em FII."""
    stock_12m = evaluate_asset(
        ValuationInput(
            ticker="WEGE3",
            class_name="Ações",
            segment="Indústria",
            current_price=40.0,
            lpa=2.0,
            vpa=8.0,
            roe=0.22,
            payout=0.40,
            div_12m=1.20,
            div_avg_5y=1.80,
        )
    )
    assert stock_12m.bazin_div_source == "div_12m"
    assert stock_12m.bazin_div_brl == 1.2
    assert stock_12m.graham_excluded_reason is None
    assert stock_12m.methods_used == ("graham", "bazin", "lynch")

    fii = evaluate_asset(
        ValuationInput(
            ticker="HGLG11",
            class_name="FIIs",
            segment="Tijolo · Logística",
            current_price=150.0,
            vpa=160.0,
            div_12m=13.2,
            div_avg_5y=12.0,
        )
    )
    assert fii.bazin_div_source == "div_avg_5y"
    assert fii.bazin_div_brl == 12.0
    assert fii.methods_used == ("fii_pvp", "fii_yield")


def test_detect_value_trap_flags_fiis_e_acoes() -> None:
    """Valida regras puras de value trap para FIIs e Ações."""
    fii_flags = detect_value_trap_flags(
        kind="fii",
        pvp=0.60,
        dy_pct=19.5,
        div_12m=0.80,
        div_avg_5y=1.00,
        drawdown_52w=-35.0,
    )
    assert len(fii_flags) == 4
    assert any("Queda forte" in f for f in fii_flags)
    assert any("Desconto extremo" in f for f in fii_flags)
    assert any("DY extremo" in f for f in fii_flags)
    assert any("Queda de proventos" in f for f in fii_flags)

    stock_flags = detect_value_trap_flags(
        kind="stock",
        pl=2.5,
        payout=1.20,
        debt_to_equity=200.0,
        profit_margin=0.03,
        drawdown_52w=-32.0,
        is_financial=False,
    )
    assert "Alavancagem alta" in stock_flags
    assert "Margem baixa" in stock_flags
    assert "Possível distorção" in stock_flags
    assert "Payout acima de 100%" in stock_flags
    assert any("Queda forte" in f for f in stock_flags)

    # Setor financeiro não recebe alerta de alavancagem
    fin_flags = detect_value_trap_flags(
        kind="stock",
        debt_to_equity=400.0,
        is_financial=True,
    )
    assert fin_flags == []


def test_valuation_status_alerta_impede_falso_barato_em_value_trap() -> None:
    """Ativo com margem >= 0 e >= 2 risk_flags recebe status 'alerta'."""
    vghf = evaluate_asset(
        ValuationInput(
            ticker="VGHF11",
            class_name="FIIs",
            segment="Papel · Multiestratégia",
            current_price=5.0,
            vpa=9.0,  # P/VP = 0.56 (< 0.65 -> flag 1)
            div_12m=1.0,  # DY = 20% (> 18% -> flag 2)
            div_avg_5y=1.20,  # corte > 15% -> flag 3
            drawdown_52w=-35.0,  # queda forte -> flag 4
        )
    )
    assert vghf.margin_of_safety_pct is not None and vghf.margin_of_safety_pct > 0
    assert len(vghf.risk_flags) >= 2
    assert vghf.status == "alerta"

    # Margem negativa continua 'caro' mesmo com >= 2 flags
    caro_trap = evaluate_asset(
        ValuationInput(
            ticker="CARO11",
            class_name="FIIs",
            segment="Papel",
            current_price=12.0,
            vpa=10.0,
            div_12m=0.80,
            div_avg_5y=1.20,
            drawdown_52w=-40.0,
        )
    )
    assert caro_trap.margin_of_safety_pct is not None
    assert caro_trap.margin_of_safety_pct < 0
    assert len(caro_trap.risk_flags) >= 2
    assert caro_trap.status == "caro"
