"""Testes unitários para cálculos financeiros determinísticos (app.services.metrics)."""

from datetime import date

import pytest

from app.services.metrics import (
    CashFlow,
    calculate_max_drawdown,
    calculate_sharpe_ratio,
    calculate_sortino_ratio,
    calculate_twr,
    calculate_xirr,
)


def test_calculate_twr_compounds_subperiods() -> None:
    """TWR deve encadear retornos multiplicativamente."""
    returns = [0.10, -0.05, 0.02]

    result = calculate_twr(returns)

    expected = round(((1.10 * 0.95 * 1.02) - 1.0) * 100.0, 4)
    assert result.value == pytest.approx(expected)
    assert result.inputs["subperiods"] == 3


def test_calculate_twr_empty_returns_none() -> None:
    """Lista vazia de retornos deve retornar value=None com trilha clara."""
    result = calculate_twr([])

    assert result.value is None
    assert result.inputs["subperiods"] == 0


def test_calculate_twr_rejects_total_loss_or_below() -> None:
    """Retorno menor ou igual a -100% deve levantar ValueError."""
    with pytest.raises(ValueError, match="-1.0"):
        calculate_twr([0.05, -1.0])


def test_calculate_xirr_exact_annual_return() -> None:
    """Aporte de R$ 1000 virando R$ 1100 em 365 dias deve dar exatamente 10%."""
    flows = [
        CashFlow(ref_date=date(2025, 1, 1), amount=-1000.0),
        CashFlow(ref_date=date(2026, 1, 1), amount=1100.0),
    ]

    result = calculate_xirr(flows)

    assert result.value is not None
    assert result.value == pytest.approx(10.0, abs=1e-3)
    assert result.inputs["total_outflows_brl"] == 1000.0
    assert result.inputs["total_inflows_brl"] == 1100.0


def test_calculate_xirr_multiple_irregular_contributions() -> None:
    """XIRR deve convergir para múltiplos aportes em datas irregulares."""
    flows = [
        CashFlow(ref_date=date(2025, 1, 1), amount=-1000.0),
        CashFlow(ref_date=date(2025, 7, 2), amount=-500.0),
        CashFlow(ref_date=date(2026, 1, 1), amount=1680.0),
    ]

    result = calculate_xirr(flows)

    assert result.value is not None
    assert 13.0 < result.value < 16.0


def test_calculate_xirr_rejects_missing_sign_change() -> None:
    """XIRR sem alternância de sinal deve levantar ValueError."""
    flows = [
        CashFlow(ref_date=date(2025, 1, 1), amount=-1000.0),
        CashFlow(ref_date=date(2026, 1, 1), amount=-500.0),
    ]
    with pytest.raises(ValueError, match="negativo"):
        calculate_xirr(flows)


def test_calculate_sharpe_and_sortino_positive_excess() -> None:
    """Retornos acima do Rf devem gerar Sharpe e Sortino positivos."""
    daily = [0.002, 0.0015, -0.0005, 0.0025, 0.001, -0.0002, 0.0018, 0.0012]

    sharpe = calculate_sharpe_ratio(daily, risk_free_annual=0.10)
    sortino = calculate_sortino_ratio(daily, risk_free_annual=0.10)

    assert sharpe.value is not None and sharpe.value > 0
    assert sortino.value is not None and sortino.value > sharpe.value


def test_calculate_max_drawdown_identifies_peak_and_trough() -> None:
    """Drawdown máximo deve identificar o pico de 120 e o vale de 90 (-25%)."""
    curve = [100.0, 120.0, 108.0, 90.0, 115.0, 130.0]

    result = calculate_max_drawdown(curve)

    assert result.value == pytest.approx(-25.0)
    assert result.inputs["peak_index"] == 1
    assert result.inputs["trough_index"] == 3


def test_sharpe_and_sortino_with_real_rf_daily_series() -> None:
    """Série diária de CDI calcula excesso diário (ddof=1) e valida tamanhos."""
    daily = [0.0020, 0.0015, -0.0005, 0.0025, 0.0010, -0.0002, 0.0018, 0.0012]
    cdi = [0.0004] * len(daily)

    sharpe = calculate_sharpe_ratio(daily, rf_daily_series=cdi)
    sortino = calculate_sortino_ratio(daily, rf_daily_series=cdi)

    assert sharpe.value is not None and sharpe.value > 0
    assert sortino.value is not None and sortino.value > sharpe.value
    assert sharpe.inputs["risk_free_source"] == "cdi_daily_series"
    assert sortino.inputs["risk_free_source"] == "cdi_daily_series"

    with pytest.raises(ValueError, match="mesmo tamanho"):
        calculate_sharpe_ratio(daily, rf_daily_series=[0.0004, 0.0004])
    with pytest.raises(ValueError, match="mesmo tamanho"):
        calculate_sortino_ratio(daily, rf_daily_series=[0.0004])
