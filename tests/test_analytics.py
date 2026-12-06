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
