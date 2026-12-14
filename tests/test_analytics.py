"""Testes unitários do módulo de estatística, risco, correlação e metas."""

from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest
from sqlmodel import Session, select

from app.database.models import Asset, AssetClass, PricePoint
from app.database.session import engine
from app.services.analytics import (
    BENCHMARK_TICKER,
    _parse_ref_date,
    build_risk_report,
    project_goals,
    update_price_history,
)


def test_project_goals_calcula_meses_e_marcos_atingidos() -> None:
    """Valida: Project goals calcula meses e marcos atingidos."""
    goals = project_goals(
        current_value=6000.0,
        monthly_contribution=500.0,
        annual_rate_pct=12.0,
        milestones=(5000.0, 10000.0, 50000.0),
    )
    assert goals[0].reached is True
    assert goals[0].months == 0
    assert 6 <= goals[1].months <= 9
    assert goals[2].months > goals[1].months


def test_build_risk_report_com_historico_sintetico() -> None:
    """Valida: Build risk report com historico sintetico."""
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        cid = cls.id

        for tkr in ("AAA3", "BBB3"):
            session.add(
                Asset(
                    ticker=tkr,
                    asset_class_id=cid,
                    quantity=10,
                    current_price=100.0,
                )
            )

        start = date(2026, 1, 1)
        p_a, p_b, p_idx = 100.0, 100.0, 100_000.0
        for i in range(60):
            d = start + timedelta(days=i)
            # AAA3 e BBB3 com movimentos opostos -> baixa/negativa correlação
            step = 0.015 if i % 2 == 0 else -0.012
            p_a *= 1.0 + step
            p_b *= 1.0 - step * 0.8 + 0.002
            p_idx *= 1.0 + step * 0.9
            session.add(PricePoint(ticker="AAA3", ref_date=d, close=round(p_a, 2)))
            session.add(PricePoint(ticker="BBB3", ref_date=d, close=round(p_b, 2)))
            pt_idx = PricePoint(
                ticker=BENCHMARK_TICKER,
                ref_date=d,
                close=round(p_idx, 2),
            )
            session.add(pt_idx)
        session.commit()

        report = build_risk_report(session)
        assert report.has_history is True
        assert report.days_analyzed >= 55
        assert report.diversification_benefit_pct > 0
        assert len(report.scenarios) == 3
        assert (
            report.scenarios[0].p10_value
            <= report.scenarios[0].p50_value
            <= report.scenarios[0].p90_value
        )
        assert len(report.corr_tickers) == 2
        assert report.low_corr_pairs[0].corr < 0


def test_sanitiza_tick_corrompido_do_yahoo() -> None:
    """Valida: Sanitiza tick corrompido do yahoo."""
    with Session(engine) as session:
        cls = AssetClass(name="FIIs", target_pct=100.0)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        xpml = Asset(
            ticker="XPML11",
            asset_class_id=cls.id,
            quantity=10,
            current_price=83.0,
        )
        session.add(xpml)
        start = date(2026, 1, 1)
        for i in range(40):
            d = start + timedelta(days=i)
            # Simula o glitch do Yahoo: cai 99% em 1 dia e volta +9900% no seguinte
            close = 0.83 if i == 15 else 83.0 + (i % 3) * 0.5
            session.add(PricePoint(ticker="XPML11", ref_date=d, close=close))
        session.commit()

        report = build_risk_report(session)
        assert report.has_history is True
        assert report.portfolio_vol_pct < 30.0
        assert report.scenarios[0].p90_pct < 50.0


def test_missing_history_rv_not_absorbed_into_rf_and_surfaces_excluded() -> None:
    """Ativo RV sem histórico é excluído sem ser diluído em RF de 10,5%."""
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        cid = cls.id
        for tkr in ("COM3", "SEM3"):
            session.add(
                Asset(
                    ticker=tkr,
                    asset_class_id=cid,
                    quantity=10,
                    current_price=100.0,
                )
            )

        start = date(2026, 1, 1)
        price = 100.0
        for i in range(40):
            d = start + timedelta(days=i)
            price *= 1.02 if i % 2 == 0 else 0.98
            session.add(PricePoint(ticker="COM3", ref_date=d, close=round(price, 4)))
        session.commit()

        report = build_risk_report(session)
        assert report.has_history is True
        assert report.excluded_tickers == ["SEM3"]
        assert len(report.asset_risks) == 1
        assert report.asset_risks[0].weight_pct == 100.0
        assert report.portfolio_vol_pct == report.asset_risks[0].annual_vol_pct

        # Remove histórico do único ativo restante -> has_history=False
        for pt in session.exec(select(PricePoint)).all():
            session.delete(pt)
        session.commit()
        empty_report = build_risk_report(session)
        assert empty_report.has_history is False
        assert set(empty_report.excluded_tickers) == {"COM3", "SEM3"}


def test_mixed_histories_no_fillna_dilution_and_short_overlap_pruned() -> None:
    """Alinha janelas sem diluir por zero e remove histórico sem sobreposição."""
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        cid = cls.id
        for tkr in ("LONGO3", "CURTO3", "DISJ3"):
            session.add(
                Asset(
                    ticker=tkr,
                    asset_class_id=cid,
                    quantity=10,
                    current_price=10.0,
                )
            )

        start = date(2026, 1, 1)
        p_long, p_short, p_disj = 100.0, 100.0, 100.0
        for i in range(60):
            d = start + timedelta(days=i)
            p_long *= 1.02 if i % 2 == 0 else 0.98
            pt_l = PricePoint(ticker="LONGO3", ref_date=d, close=round(p_long, 4))
            session.add(pt_l)
            if i >= 34:
                p_short *= 1.02 if i % 2 == 0 else 0.98
                pt_s = PricePoint(ticker="CURTO3", ref_date=d, close=round(p_short, 4))
                session.add(pt_s)
        for i in range(23):
            d = start + timedelta(days=120 + i)
            p_disj *= 1.01 if i % 2 == 0 else 0.99
            pt_d = PricePoint(ticker="DISJ3", ref_date=d, close=round(p_disj, 4))
            session.add(pt_d)
        session.commit()

        report = build_risk_report(session)
        assert report.has_history is True
        assert report.days_analyzed == 25
        assert report.excluded_tickers == ["DISJ3"]
        assert report.portfolio_vol_pct > 20.0


def test_beta_guard_when_ibov_flat_in_aligned_window() -> None:
    """Retorna beta None sem ZeroDivisionError quando ^BVSP tem variância zero."""
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        flat = Asset(
            ticker="FLAT3",
            asset_class_id=cls.id,
            quantity=10,
            current_price=10.0,
        )
        session.add(flat)
        start = date(2026, 1, 1)
        p_a = 100.0
        for i in range(30):
            d = start + timedelta(days=i)
            p_a *= 1.01 if i % 2 == 0 else 0.99
            session.add(PricePoint(ticker="FLAT3", ref_date=d, close=round(p_a, 4)))
            pt_idx = PricePoint(
                ticker=BENCHMARK_TICKER,
                ref_date=d,
                close=100_000.0,
            )
            session.add(pt_idx)
        session.commit()

        report = build_risk_report(session)
        assert report.has_history is True
        assert report.portfolio_beta is None
        assert report.asset_risks[0].beta_ibov is None


def test_update_price_history_series_isolation_and_error_preserves_rows() -> None:
    """Impede broadcast de Series ambígua e preserva histórico em erro de rede."""
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        itsa = Asset(
            ticker="ITSA3",
            asset_class_id=cls.id,
            quantity=10,
            current_price=10.0,
        )
        session.add(itsa)
        existing_date = date(2026, 1, 5)
        session.add(PricePoint(ticker="ITSA3", ref_date=existing_date, close=9.99))
        session.commit()

        # Shape ambíguo: DataFrame plano com Series "Close" sem nome do ticker
        idx = pd.DatetimeIndex([date(2026, 2, 1), date(2026, 2, 2)])
        ambiguous_df = pd.DataFrame({"Close": [50.0, 51.0]}, index=idx)
        fake_yf_ambig = SimpleNamespace(download=lambda *_a, **_kw: ambiguous_df)
        with (
            patch.dict("sys.modules", {"yfinance": fake_yf_ambig}),
            patch("app.services.benchmarks.sync_bcb_benchmarks", return_value={}),
        ):
            updated, failed = update_price_history(session)

        assert updated == 0
        assert failed == ["ITSA3"]
        pts = session.exec(select(PricePoint)).all()
        assert len(pts) == 1
        assert pts[0].ticker == "ITSA3"
        assert pts[0].close == 9.99

        # Erro de rede durante yf.download preserva linhas antigas
        def _raise_err(*_args: object, **_kwargs: object) -> object:
            raise OSError("sem conexão")

        fake_yf_err = SimpleNamespace(download=_raise_err)
        with (
            patch.dict("sys.modules", {"yfinance": fake_yf_err}),
            patch("app.services.benchmarks.sync_bcb_benchmarks", return_value={}),
        ):
            updated_err, failed_err = update_price_history(session)

        assert updated_err == 0
        assert failed_err == ["ITSA3"]
        pts_after = session.exec(select(PricePoint)).all()
        assert len(pts_after) == 1
        assert pts_after[0].close == 9.99


def test_project_goals_rejeita_negativos_e_nao_finitos() -> None:
    """Valida rejeição de valores negativos, não finitos e marcos inválidos."""
    with pytest.raises(ValueError, match="negativo"):
        project_goals(-100.0, 500.0, 10.0)
    with pytest.raises(ValueError, match="negativo"):
        project_goals(1000.0, -50.0, 10.0)
    with pytest.raises(ValueError, match="negativa"):
        project_goals(1000.0, 500.0, -2.0)
    with pytest.raises(ValueError, match="finitos"):
        project_goals(float("nan"), 500.0, 10.0)
    with pytest.raises(ValueError, match="finitos"):
        project_goals(1000.0, float("inf"), 10.0)
    with pytest.raises(ValueError, match="positivos"):
        project_goals(1000.0, 500.0, 10.0, milestones=(0.0, 5000.0))


def test_update_price_history_ignora_nat_e_salva_data_valida() -> None:
    """Rejeita pd.NaT em _parse_ref_date e preserva apenas pontos válidos."""
    with pytest.raises(ValueError, match="inválida"):
        _parse_ref_date(pd.NaT)
    assert _parse_ref_date(pd.Timestamp("2025-02-01")) == date(2025, 2, 1)
    assert _parse_ref_date(date(2025, 2, 1)) == date(2025, 2, 1)
    assert _parse_ref_date("2025-02-01") == date(2025, 2, 1)

    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        for tkr, price in (("PETR4", 30.0), ("VALE3", 60.0)):
            session.add(
                Asset(
                    ticker=tkr,
                    asset_class_id=cls.id,
                    quantity=10,
                    current_price=price,
                )
            )
        session.commit()

        cols = pd.MultiIndex.from_tuples(
            [("Close", "PETR4.SA"), ("Close", "VALE3.SA"), ("Close", "^BVSP")]
        )
        df = pd.DataFrame(
            [[33.0, 61.0, 125000.0], [34.0, 62.0, 126000.0]],
            columns=cols,
            index=pd.DatetimeIndex(["2025-02-01", pd.NaT]),
        )
        fake_yf = SimpleNamespace(download=lambda *_a, **_kw: df)
        with (
            patch.dict("sys.modules", {"yfinance": fake_yf}),
            patch("app.services.benchmarks.sync_bcb_benchmarks", return_value={}),
        ):
            updated, failed = update_price_history(session)

        assert updated == 2
        assert failed == []
        pts = session.exec(select(PricePoint)).all()
        assert len(pts) == 3
        assert {p.ref_date for p in pts} == {date(2025, 2, 1)}
        by_tkr = {p.ticker: p.close for p in pts}
        assert by_tkr == {"PETR4": 33.0, "VALE3": 61.0, "^BVSP": 125000.0}


def test_correlation_insights_neff_clusters_shields_e_decorrelates() -> None:
    """Valida rho_w, N_eff, clusters/shields em >10 ativos RV, API v1 e decorrelates."""
    import numpy as np
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import analytics, portfolio, rebalance

    rng = np.random.default_rng(seed=7)
    n_days = 80
    factor_a = rng.normal(0.0005, 0.015, size=n_days)
    # 12 ativos RV: 10 principais + 2 menores (DUP11/DUP12 com r ~ 0.99 fora do top 10)
    # + SHIELD3 com correlação negativa/baixa frente aos demais
    series_rets: dict[str, np.ndarray] = {
        "MAIN1": factor_a,
        "MAIN2": 0.65 * factor_a + rng.normal(0.0, 0.012, size=n_days),
        "SHIELD3": -0.45 * factor_a + rng.normal(0.0002, 0.009, size=n_days),
    }
    for k in range(3, 10):
        series_rets[f"MID0{k}"] = rng.normal(0.0003, 0.011, size=n_days)
    # Par 11 e 12 (menores em peso, fora do top 10 heatmap) quase idênticos (r > 0.95)
    shared_small = rng.normal(0.0004, 0.014, size=n_days)
    series_rets["DUP11"] = shared_small
    series_rets["DUP12"] = shared_small + rng.normal(0.0, 0.001, size=n_days)

    weights_map = {
        "MAIN1": 1000.0,
        "MAIN2": 900.0,
        "SHIELD3": 800.0,
        "MID03": 700.0,
        "MID04": 650.0,
        "MID05": 600.0,
        "MID06": 550.0,
        "MID07": 500.0,
        "MID08": 450.0,
        "MID09": 400.0,
        "DUP11": 200.0,
        "DUP12": 150.0,
    }

    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0, band_pp=5.0, sort_order=1)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None

        start = date(2025, 10, 1)
        for ticker, val in weights_map.items():
            session.add(
                Asset(
                    ticker=ticker,
                    asset_class_id=cls.id,
                    quantity=val / 20.0,
                    avg_price=20.0,
                    current_price=20.0,
                    weight=1.0,
                )
            )
            px = 20.0
            for idx, r in enumerate(series_rets[ticker]):
                px *= 1.0 + float(r)
                session.add(
                    PricePoint(
                        ticker=ticker,
                        ref_date=start + timedelta(days=idx),
                        close=round(px, 4),
                    )
                )
        session.commit()

        report = build_risk_report(session)
        assert report.has_history is True
        # Heatmap mantém top 10 por peso
        assert len(report.corr_tickers) == 10
        assert len(report.corr_matrix) == 10
        # Mas clusters e asset_avg_corr cobrem todos os 12 ativos RV
        assert len(report.asset_avg_corr) == 12
        assert report.avg_pairwise_corr is not None
        assert report.effective_bets is not None
        assert 1.0 < report.effective_bets <= 12.0

        # Par DUP11 x DUP12 (fora do top 10) deve aparecer como "Risco duplicado"
        dup_cluster = next(
            (
                c
                for c in report.correlation_clusters
                if {c["ticker_a"], c["ticker_b"]} == {"DUP11", "DUP12"}
            ),
            None,
        )
        assert dup_cluster is not None
        assert dup_cluster["severity"] == "duplicado"
        assert dup_cluster["label"] == "Risco duplicado"
        assert float(str(dup_cluster["corr"])) >= 0.70

        # Par MAIN1 x MAIN2 deve aparecer como cluster (>=0.45)
        assert any(
            {c["ticker_a"], c["ticker_b"]} == {"MAIN1", "MAIN2"}
            for c in report.correlation_clusters
        )

        # SHIELD3 deve aparecer como amortecedor (r médio <= 0.10)
        assert report.asset_avg_corr["SHIELD3"] <= 0.10
        assert any(s["ticker"] == "SHIELD3" for s in report.correlation_shields)

        # 3 insights executivos completos
        assert [ins["type"] for ins in report.correlation_insights] == [
            "concentracao",
            "escudo",
            "acao",
        ]
        assert all(
            ins["title"] and ins["summary"] for ins in report.correlation_insights
        )

        # Integração leve com portfolio.to_engine_inputs -> Buy.decorrelates
        avg_corrs = analytics.compute_asset_avg_correlations(session)
        assert avg_corrs["SHIELD3"] < 0.15
        classes_in, assets_in = portfolio.to_engine_inputs(session)
        shield_in = next(a for a in assets_in if a.ticker == "SHIELD3")
        assert shield_in.avg_portfolio_corr is not None
        assert shield_in.avg_portfolio_corr < 0.15
        plan = rebalance.plan_contribution(500.0, classes_in, assets_in)
        shield_buy = next((b for b in plan.buys if b.ticker == "SHIELD3"), None)
        if shield_buy is not None:
            assert shield_buy.decorrelates is True
            assert "Descorrelaciona a carteira" in shield_buy.reasons

    with TestClient(app) as client:
        r_risk = client.get("/api/v1/portfolio/risk")
        assert r_risk.status_code == 200
        rr = r_risk.json()["risk_report"]
        assert rr["avg_pairwise_corr"] is not None
        assert rr["effective_bets"] is not None
        assert len(rr["correlation_insights"]) == 3
        assert len(rr["asset_avg_corr"]) == 12


def test_risk_parity_contributions_sum_100_and_shrinkage() -> None:
    """Valida RC_i/%RC_i (soma 100%) e shrinkage diagonal quando n < 2*k."""
    import numpy as np

    from app.services.analytics import compute_risk_contributions

    rng = np.random.default_rng(seed=123)
    # Caso normal: n=100, k=3
    rets = rng.normal(0.0, [0.01, 0.02, 0.03], size=(100, 3))
    weights = np.array([0.5, 0.3, 0.2], dtype=float)
    rc_abs, rc_share = compute_risk_contributions(rets, weights)
    assert rc_abs.shape == (3,)
    assert rc_share.shape == (3,)
    assert pytest.approx(float(np.sum(rc_share)), abs=1e-6) == 100.0
    # Ativo mais volátil contribui mais que seu peso linear
    assert rc_share[2] > 20.0

    # Caso n < 2*k -> aciona shrinkage diagonal (lambda=0.1) e soma 100%
    small_rets = rng.normal(0.0, 0.015, size=(5, 4))
    small_w = np.array([0.25, 0.25, 0.25, 0.25], dtype=float)
    _, rc_small = compute_risk_contributions(small_rets, small_w)
    assert pytest.approx(float(np.sum(rc_small)), abs=1e-6) == 100.0

    # Caso vol = 0 -> zeros sem NaN
    zero_rets = np.zeros((30, 2), dtype=float)
    rc_z, rc_share_z = compute_risk_contributions(
        zero_rets, np.array([0.5, 0.5], dtype=float)
    )
    assert float(np.sum(rc_z)) == 0.0
    assert float(np.sum(rc_share_z)) == 0.0


def test_concentration_guardrails_etf_exempt_and_severity_order() -> None:
    """Valida isenção de ETFs/RF, aviso (<=1.2x), crítico (>1.2x) e ordenação."""
    from app.services.analytics import (
        ConcentrationInput,
        evaluate_concentration_guardrails,
    )

    items = [
        # ETF > 15% -> isento do teto por ativo
        ConcentrationInput("IVVB11", "Internacional", "ETF S&P500", 25_000.0),
        # RF divisível > 15% -> isento
        ConcentrationInput("CDB_LIQ", "Renda Fixa", "Liquidez", 20_000.0, True),
        # Ação 22% (> 15% * 1.2 = 18%) -> crítico (+7.0 p.p.)
        ConcentrationInput("PETR4", "Ações", "Petróleo", 22_000.0),
        # Ação 17% (entre 15% e 18%) -> aviso (+2.0 p.p.)
        ConcentrationInput("BBAS3", "Ações", "Bancos", 17_000.0),
        # Ação 16% -> aviso (+1.0 p.p.), mas segmento Petróleo = 22+16 = 38% (aviso)
        ConcentrationInput("PRIO3", "Ações", "Petróleo", 16_000.0),
    ]
    alerts = evaluate_concentration_guardrails(items)
    names = [(a.scope, a.name, a.severity) for a in alerts]
    assert ("ativo", "IVVB11", "critico") not in names
    assert ("ativo", "IVVB11", "aviso") not in names
    assert ("ativo", "CDB_LIQ", "critico") not in names

    # Ordem por excess_pp desc: PETR4 (+7), Petróleo (+3), BBAS3 (+2), PRIO3 (+1)
    assert [a.name for a in alerts] == ["PETR4", "Petróleo", "BBAS3", "PRIO3"]
    assert alerts[0].severity == "critico"
    assert alerts[1].scope == "segmento"
    assert alerts[1].severity == "aviso"
    assert alerts[2].severity == "aviso"


def test_build_risk_report_class_rc_includes_rf_zero_and_dashboard_badge() -> None:
    """Valida %RC por classe incluindo RF (0%) e badge de concentração no /."""
    import numpy as np
    from fastapi.testclient import TestClient

    from app.main import app

    rng = np.random.default_rng(seed=21)
    n_days = 40
    with Session(engine) as session:
        cls_ac = AssetClass(name="Ações", target_pct=70.0, band_pp=5.0, sort_order=1)
        cls_rf = AssetClass(
            name="Renda Fixa", target_pct=30.0, band_pp=5.0, sort_order=2
        )
        session.add(cls_ac)
        session.add(cls_rf)
        session.commit()
        session.refresh(cls_ac)
        session.refresh(cls_rf)
        assert cls_ac.id is not None and cls_rf.id is not None

        session.add(
            Asset(
                ticker="CONC3",
                asset_class_id=cls_ac.id,
                segment="Energia",
                quantity=700.0,
                avg_price=10.0,
                current_price=10.0,
            )
        )
        session.add(
            Asset(
                ticker="TESOURO_SELIC",
                asset_class_id=cls_rf.id,
                segment="Liquidez",
                divisible=True,
                balance=3000.0,
            )
        )
        start = date(2026, 1, 1)
        px = 10.0
        for idx, r in enumerate(rng.normal(0.0004, 0.012, size=n_days)):
            px *= 1.0 + float(r)
            session.add(
                PricePoint(
                    ticker="CONC3",
                    ref_date=start + timedelta(days=idx),
                    close=round(px, 4),
                )
            )
        session.commit()

        rep = build_risk_report(session)
        assert rep.has_history is True
        by_cls = {c.class_name: c for c in rep.class_risk_contributions}
        assert by_cls["Ações"].risk_contribution_pct == pytest.approx(100.0, abs=0.2)
        assert by_cls["Renda Fixa"].risk_contribution_pct == 0.0
        assert by_cls["Renda Fixa"].weight_pct == pytest.approx(30.0, abs=0.2)
        assert any(
            a.name == "CONC3" and a.severity == "critico"
            for a in rep.concentration_alerts
        )

    with TestClient(app) as client:
        dash = client.get("/")
        assert dash.status_code == 200
        assert 'href="/risco#guardrails"' in dash.text
        assert "alerta" in dash.text

        risco = client.get("/risco")
        assert risco.status_code == 200
        assert 'id="guardrails"' in risco.text
        assert "CONC3" in risco.text


def test_build_risk_report_uses_real_cdi_and_exposes_provenance() -> None:
    """build_risk_report usa ^CDI real quando disponível e expõe metadados Ward."""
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
                current_price=25.0,
            )
        )
        start = date(2026, 1, 2)
        px = 20.0
        cdi_acc = 100.0
        for i in range(30):
            d = start + timedelta(days=i)
            px *= 1.01 if i % 2 == 0 else 0.992
            cdi_acc *= 1.0005
            session.add(PricePoint(ticker="BBAS3", ref_date=d, close=round(px, 4)))
            session.add(PricePoint(ticker="^CDI", ref_date=d, close=round(cdi_acc, 6)))
        session.commit()

        rep = build_risk_report(session)
        assert rep.has_history is True
        assert rep.rf_source == "bcb_sgs_12_cdi"
        assert rep.window_start == (start + timedelta(days=1)).isoformat()
        assert rep.window_end == (start + timedelta(days=29)).isoformat()
        assert rep.excluded_tickers == []
        assert rep.shrinkage_applied is False
        assert rep.var_horizon_trading_days == 21
        assert rep.bootstrap_simulations == 1000
        assert rep.bootstrap_seed == 99


def test_pulverization_guardrails_tail_and_acao_window() -> None:
    """Detecta posição RV de cauda (<1,5%) e quantidade de ACAO fora de 8–15."""
    from app.services.analytics import (
        PulverizationInput,
        evaluate_pulverization_guardrails,
    )

    items = [
        PulverizationInput("PETR4", "Ações", "acao", 50_000.0),
        PulverizationInput("VALE3", "Ações", "acao", 49_000.0),
        PulverizationInput("CAUD3", "Ações", "acao", 1_000.0),  # 1,0% < 1,5%
        PulverizationInput("WRLD11", "Exterior", "etf", 0.0),
    ]
    alerts = evaluate_pulverization_guardrails(items)
    scopes = {(a.scope, a.ticker, a.count) for a in alerts}
    assert ("cauda", "CAUD3", None) in scopes
    assert ("contagem_acoes", None, 3) in scopes

    # 8 ações com peso >= 1.5% cada -> zero alertas
    balanced = [
        PulverizationInput(f"AC{i:02d}3", "Ações", "acao", 12_500.0) for i in range(8)
    ]
    assert evaluate_pulverization_guardrails(balanced) == []


def test_sharpe_attribution_and_regularization_scenarios() -> None:
    """Valida papéis no Sharpe, cenários +5 p.p., Markowitz, hindsight e RF CDI."""
    from app.database.models import AssetFundamentals, AssetType

    with Session(engine) as session:
        cls_ac = AssetClass(name="Ações", target_pct=45.0, sort_order=1)
        cls_ext = AssetClass(name="Exterior", target_pct=35.0, sort_order=2)
        cls_rf = AssetClass(name="Renda Fixa", target_pct=20.0, sort_order=3)
        session.add_all([cls_ac, cls_ext, cls_rf])
        session.commit()
        for cls in (cls_ac, cls_ext, cls_rf):
            session.refresh(cls)
            assert cls.id is not None

        detr = Asset(
            ticker="DETR3",
            asset_class_id=cls_ac.id,  # type: ignore[arg-type]
            asset_type=AssetType.ACAO,
            quantity=45.0,
            avg_price=10.0,
            current_price=10.0,
        )
        shield = Asset(
            ticker="WRLD11",
            asset_class_id=cls_ext.id,  # type: ignore[arg-type]
            asset_type=AssetType.ETF,
            quantity=35.0,
            avg_price=10.0,
            current_price=10.0,
        )
        rf = Asset(
            ticker="CDB",
            asset_class_id=cls_rf.id,  # type: ignore[arg-type]
            asset_type=AssetType.RF_TITULO,
            divisible=True,
            balance=200.0,
        )
        session.add_all([detr, shield, rf])
        session.commit()
        session.refresh(detr)
        assert detr.id is not None
        # DETR3 muito barato (teto ~ 20 vs atual 10 -> margem +100% >= 15%)
        session.add(
            AssetFundamentals(
                asset_id=detr.id,
                lpa=2.0,
                vpa=10.0,
                pl=5.0,
                roe=0.2,
                payout=0.5,
                div_12m=1.2,
                div_avg_5y=1.2,
            )
        )

        start = date(2026, 1, 2)
        p_detr = 10.0
        p_wrld = 10.0
        cdi_idx = 100.0
        for i in range(40):
            d = start + timedelta(days=i)
            # DETR3 cai forte com alta vol; WRLD11 sobe firme descorrelacionado
            p_detr *= 0.985 if i % 2 == 0 else 1.005
            p_wrld *= 1.012 if i % 2 == 0 else 1.001
            cdi_idx *= 1.0004
            session.add(PricePoint(ticker="DETR3", ref_date=d, close=round(p_detr, 4)))
            session.add(PricePoint(ticker="WRLD11", ref_date=d, close=round(p_wrld, 4)))
            session.add(PricePoint(ticker="^CDI", ref_date=d, close=round(cdi_idx, 6)))
        session.commit()

        rep = build_risk_report(session)
        assert rep.has_history is True
        attr_by_tk = {it.ticker: it for it in rep.sharpe_attribution}
        assert attr_by_tk["DETR3"].role == "detrator"
        assert attr_by_tk["WRLD11"].role == "amortecedor"

        sc_by_tgt = {sc.target: sc for sc in rep.sharpe_regularization_scenarios}
        assert "WRLD11" in sc_by_tgt
        assert "Exterior" in sc_by_tgt
        assert "Renda Fixa (CDI)" in sc_by_tgt
        assert sc_by_tgt["WRLD11"].delta_sharpe > 0
        assert sc_by_tgt["WRLD11"].markowitz_improves is True
        assert sc_by_tgt["Renda Fixa (CDI)"].delta_sharpe == 0.0
        assert sc_by_tgt["Renda Fixa (CDI)"].delta_vol_pp < 0.0
        assert sc_by_tgt["DETR3"].hindsight_warning is not None
        assert "retrospectiva" in sc_by_tgt["DETR3"].hindsight_warning.lower()
