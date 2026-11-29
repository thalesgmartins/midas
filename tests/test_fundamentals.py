"""Testes da coleta de fundamentos e integração com o motor de aporte."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest
from sqlmodel import Session

from app.database.models import Asset, AssetClass
from app.database.session import engine
from app.services import portfolio
from app.services.fundamentals import (
    _dividend_metrics,
    _to_float,
    fetch_many_snapshots,
    update_fundamentals,
)


def test_update_fundamentals_e_teto_automatico_no_motor() -> None:
    """Valida: Update fundamentals e teto automatico no motor."""
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None

        asset = Asset(
            ticker="ITSA3",
            asset_class_id=cls.id,
            quantity=10,
            avg_price=10.0,
            current_price=13.0,
        )
        session.add(asset)
        session.commit()

        now = datetime.now(UTC)
        dates = [now - timedelta(days=30), now - timedelta(days=200)]
        divs = pd.Series([0.60, 0.60], index=pd.DatetimeIndex(dates))
        fake_ticker = SimpleNamespace(
            info={
                "trailingEps": 2.0,
                "bookValue": 8.0,
                "trailingPE": 6.5,
                "priceToBook": 1.62,
                "returnOnEquity": 0.22,
                "payoutRatio": 0.45,
                "currentPrice": 13.10,
            },
            dividends=divs,
        )
        fake_yf = SimpleNamespace(Ticker=lambda _sym: fake_ticker)
        with patch.dict("sys.modules", {"yfinance": fake_yf}):
            updated, failed = update_fundamentals(session)

        assert updated == 1
        assert failed == []

        _, engine_assets = portfolio.to_engine_inputs(session)
        # Sem teto manual, o motor recebe o consenso calculado automaticamente
        assert engine_assets[0].price_ceiling is not None
        assert engine_assets[0].price_ceiling > 0


def test_to_float_descarta_nan_e_infinitos() -> None:
    """Garante que _to_float rejeite NaN e infinitos positivos ou negativos."""
    assert _to_float("12.5") == 12.5
    assert _to_float(float("nan")) is None
    assert _to_float(float("inf")) is None
    assert _to_float(float("-inf")) is None
    assert _to_float("invalido") is None


def test_dividend_metrics_usa_anos_fechados_sem_distorcao_parcial() -> None:
    """Valida média de 5 anos em anos fechados ignorando o ano corrente parcial."""
    ref_now = datetime(2026, 11, 28, tzinfo=UTC)
    divs = pd.Series(
        [2.0, 2.0, 2.0, 2.0, 2.0, 0.5],
        index=pd.DatetimeIndex(
            [
                datetime(2021, 12, 10, tzinfo=UTC),
                datetime(2022, 6, 10, tzinfo=UTC),
                datetime(2023, 6, 10, tzinfo=UTC),
                datetime(2024, 6, 10, tzinfo=UTC),
                datetime(2025, 12, 10, tzinfo=UTC),
                datetime(2026, 3, 10, tzinfo=UTC),
            ]
        ),
    )
    div_12m, div_avg_5y = _dividend_metrics(divs, now=ref_now)
    assert div_12m == 2.5
    assert div_avg_5y == 2.0


def test_dividend_metrics_conta_anos_zerados_no_denominador() -> None:
    """Garante que anos sem proventos entre anos pagos entrem no denominador."""
    ref_now = datetime(2026, 11, 28, tzinfo=UTC)
    divs = pd.Series(
        [3.0, 3.0, 4.0],
        index=pd.DatetimeIndex(
            [
                datetime(2021, 5, 10, tzinfo=UTC),
                datetime(2022, 5, 10, tzinfo=UTC),
                datetime(2025, 5, 10, tzinfo=UTC),
            ]
        ),
    )
    _, div_avg_5y = _dividend_metrics(divs, now=ref_now)
    assert div_avg_5y == pytest.approx(2.0)


def test_dividend_metrics_ativo_recente_e_ano_corrente() -> None:
    """Valida histórico menor que 5 anos e pagador apenas no ano corrente."""
    ref_now = datetime(2026, 11, 28, tzinfo=UTC)
    recent_divs = pd.Series(
        [1.5, 2.5, 0.4],
        index=pd.DatetimeIndex(
            [
                datetime(2024, 8, 1, tzinfo=UTC),
                datetime(2025, 8, 1, tzinfo=UTC),
                datetime(2026, 8, 1, tzinfo=UTC),
            ]
        ),
    )
    div_12m, div_avg_5y = _dividend_metrics(recent_divs, now=ref_now)
    assert div_12m == pytest.approx(0.4)
    assert div_avg_5y == pytest.approx(2.0)

    current_only = pd.Series(
        [1.2],
        index=pd.DatetimeIndex([datetime(2026, 5, 1, tzinfo=UTC)]),
    )
    cur_12m, cur_5y = _dividend_metrics(current_only, now=ref_now)
    assert cur_12m == pytest.approx(1.2)
    assert cur_5y is None


def test_fetch_many_snapshots_isola_falha_por_ticker() -> None:
    """Garante que erro em um ticker seja registrado em failed sem abortar lote."""
    ok_snap = SimpleNamespace(ticker="ITSA3")

    def _fake_fetch(ticker: str) -> object:
        if ticker == "FAIL3":
            raise OSError("timeout simulado")
        return ok_snap

    with patch("app.services.fundamentals.fetch_ticker_snapshot", _fake_fetch):
        results, failed = fetch_many_snapshots(["ITSA3", "FAIL3"], max_workers=2)

    assert "ITSA3" in results
    assert failed == ["FAIL3"]
