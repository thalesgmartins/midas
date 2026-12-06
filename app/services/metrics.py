"""Cálculos financeiros determinísticos com memória de cálculo (estilo Ward)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date

TRADING_DAYS_YEAR = 252
_DAYS_PER_YEAR = 365.0
_XIRR_TOL = 1e-8
_XIRR_MAX_ITER = 100


@dataclass(frozen=True)
class CashFlow:
    """Fluxo de caixa datado para cálculo de TIR irregular (XIRR).

    Convenção de sinal:
        - Valores negativos representam aportes (saídas do bolso do investidor).
        - Valores positivos representam resgates, proventos ou valor final.
    """

    ref_date: date
    amount: float


@dataclass(frozen=True)
class MetricAudit:
    """Resultado de uma métrica acompanhado da sua memória de cálculo."""

    name: str
    value: float | None
    unit: str
    formula: str
    inputs: dict[str, float | int | str | None]
    notes: str = ""

    def to_dict(self) -> dict[str, object]:
        """Serializa a métrica e sua trilha de auditoria para dicionário.

        Returns:
            Dicionário pronto para serialização JSON.
        """
        return asdict(self)


def _validate_finite(values: Sequence[float], label: str) -> None:
    for val in values:
        if not math.isfinite(val):
            raise ValueError(f"{label} contém valor não finito.")


def calculate_twr(period_returns: Sequence[float]) -> MetricAudit:
    """Calcula o Time-Weighted Return (TWR) encadeando retornos de subperíodos.

    O TWR elimina o efeito de timing de aportes e resgates, medindo a
    performance pura da estratégia (equivalente ao sistema de cotas).

    Args:
        period_returns: Sequência de retornos decimais por subperíodo
            (ex.: 0.02 para +2%, -0.01 para -1%).

    Returns:
        MetricAudit com o retorno acumulado em percentual e memória de cálculo.

    Raises:
        ValueError: Se algum retorno não for finito ou for menor ou igual a -1.0.
    """
    _validate_finite(period_returns, "period_returns")
    if not period_returns:
        return MetricAudit(
            name="TWR",
            value=None,
            unit="%",
            formula="prod(1 + r_t) - 1",
            inputs={"subperiods": 0},
            notes="Sem subperíodos suficientes para calcular TWR.",
        )

    compounded = 1.0
    for ret in period_returns:
        if ret <= -1.0:
            raise ValueError("Retorno de subperíodo deve ser maior que -1.0 (-100%).")
        compounded *= 1.0 + ret

    twr_pct = round((compounded - 1.0) * 100.0, 4)
    return MetricAudit(
        name="TWR",
        value=twr_pct,
        unit="%",
        formula="prod(1 + r_t) - 1",
        inputs={
            "subperiods": len(period_returns),
            "quota_final_base_1": round(compounded, 6),
        },
        notes="Retorno ponderado pelo tempo (neutro a aportes e resgates).",
    )


def _xnpv_and_derivative(
    rate: float,
    amounts: Sequence[float],
    year_fractions: Sequence[float],
) -> tuple[float, float]:
    base = 1.0 + rate
    npv = 0.0
    deriv = 0.0
    for amount, years in zip(amounts, year_fractions, strict=True):
        discount = base**years
        npv += amount / discount
        if years != 0.0:
            deriv -= years * amount / (discount * base)
    return npv, deriv


def _bisect_xirr(
    amounts: Sequence[float],
    year_fractions: Sequence[float],
    low: float = -0.9999,
    high: float = 10.0,
) -> float | None:
    f_low, _ = _xnpv_and_derivative(low, amounts, year_fractions)
    f_high, _ = _xnpv_and_derivative(high, amounts, year_fractions)
    if f_low * f_high > 0:
        return None
    left, right = low, high
    for _ in range(200):
        mid = (left + right) / 2.0
        f_mid, _ = _xnpv_and_derivative(mid, amounts, year_fractions)
        if abs(f_mid) < _XIRR_TOL or (right - left) < _XIRR_TOL:
            return mid
        if f_low * f_mid <= 0:
            right = mid
        else:
            left = mid
            f_low = f_mid
    return (left + right) / 2.0


def calculate_xirr(
    cash_flows: Sequence[CashFlow],
    guess: float = 0.1,
) -> MetricAudit:
    """Calcula a TIR irregular anualizada (XIRR / Money-Weighted Return).

    Usa Newton-Raphson com fallback determinístico por bissecção.

    Args:
        cash_flows: Sequência de fluxos de caixa com datas e valores.
        guess: Estimativa inicial de taxa anual decimal (padrão 0.10 = 10%).

    Returns:
        MetricAudit com a taxa anualizada em percentual e memória de cálculo.

    Raises:
        ValueError: Se houver menos de 2 fluxos, sinais não mistos ou valores
            não finitos.
    """
    if len(cash_flows) < 2:
        raise ValueError("XIRR exige ao menos 2 fluxos de caixa.")

    amounts = [cf.amount for cf in cash_flows]
    _validate_finite(amounts, "cash_flows")

    has_neg = any(a < 0 for a in amounts)
    has_pos = any(a > 0 for a in amounts)
    if not (has_neg and has_pos):
        raise ValueError("XIRR exige ao menos um fluxo negativo e um positivo.")

    ordered = sorted(cash_flows, key=lambda cf: cf.ref_date)
    start_date = ordered[0].ref_date
    end_date = ordered[-1].ref_date
    if start_date == end_date:
        raise ValueError("XIRR exige ao menos duas datas distintas.")

    ordered_amounts = [cf.amount for cf in ordered]
    year_fractions = [
        (cf.ref_date - start_date).days / _DAYS_PER_YEAR for cf in ordered
    ]

    rate = guess
    solved: float | None = None
    for _ in range(_XIRR_MAX_ITER):
        if rate <= -0.9999:
            break
        npv, deriv = _xnpv_and_derivative(rate, ordered_amounts, year_fractions)
        if abs(npv) < _XIRR_TOL:
            solved = rate
            break
        if abs(deriv) < 1e-12:
            break
        next_rate = rate - npv / deriv
        if not math.isfinite(next_rate) or next_rate <= -0.9999:
            break
        if abs(next_rate - rate) < _XIRR_TOL:
            solved = next_rate
            break
        rate = next_rate

    if solved is None:
        solved = _bisect_xirr(ordered_amounts, year_fractions)

    xirr_pct = round(solved * 100.0, 4) if solved is not None else None
    net_invested = round(-sum(a for a in ordered_amounts if a < 0), 2)
    total_returned = round(sum(a for a in ordered_amounts if a > 0), 2)
    return MetricAudit(
        name="XIRR_TIR",
        value=xirr_pct,
        unit="% a.a.",
        formula="sum(CF_i / (1 + r)^((t_i - t_0) / 365)) = 0",
        inputs={
            "cash_flows_count": len(ordered),
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "total_outflows_brl": net_invested,
            "total_inflows_brl": total_returned,
        },
        notes="Taxa Interna de Retorno anualizada (sensível ao timing dos aportes).",
    )


def calculate_sharpe_ratio(
    daily_returns: Sequence[float],
    risk_free_annual: float = 0.105,
    trading_days: int = TRADING_DAYS_YEAR,
    rf_daily_series: Sequence[float] | None = None,
) -> MetricAudit:
    """Calcula o Índice de Sharpe anualizado a partir de retornos diários.

    Quando ``rf_daily_series`` é fornecida (mesmo tamanho de ``daily_returns``),
    calcula o excesso diário ``e_t = r_t - rf_t``, desvio padrão amostral
    (``ddof=1``) e anualiza por ``sqrt(trading_days)``.

    Args:
        daily_returns: Sequência de retornos diários decimais da carteira.
        risk_free_annual: Taxa livre de risco anual decimal (ex.: 0.105 = 10.5%).
        trading_days: Número de pregões no ano (padrão 252).
        rf_daily_series: Série opcional de retornos diários da taxa livre de risco
            (ex.: CDI diário do BCB SGS 12).

    Returns:
        MetricAudit com o Índice de Sharpe e decomposição de retorno/risco.

    Raises:
        ValueError: Se houver valores não finitos, ``trading_days <= 0`` ou
            tamanhos incompatíveis entre ``daily_returns`` e ``rf_daily_series``.
    """
    _validate_finite(daily_returns, "daily_returns")
    if trading_days <= 0 or not math.isfinite(risk_free_annual):
        raise ValueError("Parâmetros trading_days e risk_free_annual inválidos.")
    if rf_daily_series is not None:
        _validate_finite(rf_daily_series, "rf_daily_series")
        if len(rf_daily_series) != len(daily_returns):
            msg = "rf_daily_series deve ter o mesmo tamanho de daily_returns."
            raise ValueError(msg)

    n = len(daily_returns)
    if n < 2:
        return MetricAudit(
            name="Sharpe",
            value=None,
            unit="ratio",
            formula="(R_anual - Rf) / Vol_anual",
            inputs={"observations": n, "risk_free_annual_pct": risk_free_annual * 100},
            notes="Observações insuficientes para calcular Sharpe.",
        )

    if rf_daily_series is not None:
        excess = [
            ret - rf for ret, rf in zip(daily_returns, rf_daily_series, strict=True)
        ]
        mean_excess = sum(excess) / n
        variance = sum((e - mean_excess) ** 2 for e in excess) / (n - 1)
        std_excess = math.sqrt(variance)
        annual_return = (sum(daily_returns) / n) * trading_days
        annual_rf = (sum(rf_daily_series) / n) * trading_days
        annual_excess = mean_excess * trading_days
        annual_vol = std_excess * math.sqrt(trading_days)
        sharpe = (
            round((mean_excess / std_excess) * math.sqrt(trading_days), 4)
            if std_excess > 0
            else None
        )
        return MetricAudit(
            name="Sharpe",
            value=sharpe,
            unit="ratio",
            formula="(mean(r_t - rf_t) / std(r_t - rf_t, ddof=1)) * sqrt(252)",
            inputs={
                "observations": n,
                "trading_days": trading_days,
                "annualized_return_pct": round(annual_return * 100.0, 2),
                "risk_free_annual_pct": round(annual_rf * 100.0, 2),
                "excess_return_pct": round(annual_excess * 100.0, 2),
                "annualized_vol_pct": round(annual_vol * 100.0, 2),
                "risk_free_source": "cdi_daily_series",
            },
            notes="Excesso diário sobre série real de CDI anualizado por sqrt(252).",
        )

    mean_daily = sum(daily_returns) / n
    variance = sum((r - mean_daily) ** 2 for r in daily_returns) / (n - 1)
    std_daily = math.sqrt(variance)

    annual_return = mean_daily * trading_days
    annual_vol = std_daily * math.sqrt(trading_days)
    sharpe = (
        round((annual_return - risk_free_annual) / annual_vol, 4)
        if annual_vol > 0
        else None
    )

    return MetricAudit(
        name="Sharpe",
        value=sharpe,
        unit="ratio",
        formula="(R_anual - Rf) / Vol_anual",
        inputs={
            "observations": n,
            "trading_days": trading_days,
            "annualized_return_pct": round(annual_return * 100.0, 2),
            "risk_free_annual_pct": round(risk_free_annual * 100.0, 2),
            "excess_return_pct": round((annual_return - risk_free_annual) * 100.0, 2),
            "annualized_vol_pct": round(annual_vol * 100.0, 2),
        },
        notes="Retorno excedente por unidade de volatilidade total anualizada.",
    )


def calculate_sortino_ratio(
    daily_returns: Sequence[float],
    risk_free_annual: float = 0.105,
    trading_days: int = TRADING_DAYS_YEAR,
    rf_daily_series: Sequence[float] | None = None,
) -> MetricAudit:
    """Calcula o Índice de Sortino anualizado penalizando apenas queda (downside).

    Quando ``rf_daily_series`` é fornecida, usa o excesso diário ``e_t = r_t - rf_t``,
    downside ``sqrt(sum(min(0, e_t)^2) / n)`` e anualiza por ``sqrt(trading_days)``.

    Args:
        daily_returns: Sequência de retornos diários decimais da carteira.
        risk_free_annual: Taxa livre de risco anual decimal (MAR).
        trading_days: Número de pregões no ano (padrão 252).
        rf_daily_series: Série opcional de retornos diários da taxa livre de risco.

    Returns:
        MetricAudit com o Índice de Sortino e desvio negativo anualizado.

    Raises:
        ValueError: Se houver valores não finitos, ``trading_days <= 0`` ou
            tamanhos incompatíveis entre ``daily_returns`` e ``rf_daily_series``.
    """
    _validate_finite(daily_returns, "daily_returns")
    if trading_days <= 0 or not math.isfinite(risk_free_annual):
        raise ValueError("Parâmetros trading_days e risk_free_annual inválidos.")
    if rf_daily_series is not None:
        _validate_finite(rf_daily_series, "rf_daily_series")
        if len(rf_daily_series) != len(daily_returns):
            msg = "rf_daily_series deve ter o mesmo tamanho de daily_returns."
            raise ValueError(msg)

    n = len(daily_returns)
    if n < 2:
        return MetricAudit(
            name="Sortino",
            value=None,
            unit="ratio",
            formula="(R_anual - Rf) / Downside_Dev_anual",
            inputs={"observations": n, "risk_free_annual_pct": risk_free_annual * 100},
            notes="Observações insuficientes para calcular Sortino.",
        )

    if rf_daily_series is not None:
        excess = [
            ret - rf for ret, rf in zip(daily_returns, rf_daily_series, strict=True)
        ]
        mean_excess = sum(excess) / n
        downside_dev_daily = math.sqrt(sum(min(0.0, e) ** 2 for e in excess) / n)
        downside_dev_annual = downside_dev_daily * math.sqrt(trading_days)
        annual_return = (sum(daily_returns) / n) * trading_days
        annual_rf = (sum(rf_daily_series) / n) * trading_days
        sortino = (
            round((mean_excess / downside_dev_daily) * math.sqrt(trading_days), 4)
            if downside_dev_daily > 0
            else None
        )
        return MetricAudit(
            name="Sortino",
            value=sortino,
            unit="ratio",
            formula="(mean(r_t - rf_t) / downside_dev(r_t - rf_t)) * sqrt(252)",
            inputs={
                "observations": n,
                "trading_days": trading_days,
                "annualized_return_pct": round(annual_return * 100.0, 2),
                "risk_free_annual_pct": round(annual_rf * 100.0, 2),
                "downside_vol_annual_pct": round(downside_dev_annual * 100.0, 2),
                "risk_free_source": "cdi_daily_series",
            },
            notes="Excesso diário sobre série real de CDI por unidade de downside.",
        )

    daily_rf = (1.0 + risk_free_annual) ** (1.0 / trading_days) - 1.0
    mean_daily = sum(daily_returns) / n
    annual_return = mean_daily * trading_days

    downside_sq = [min(0.0, r - daily_rf) ** 2 for r in daily_returns]
    downside_dev_daily = math.sqrt(sum(downside_sq) / n)
    downside_dev_annual = downside_dev_daily * math.sqrt(trading_days)
    sortino = (
        round((annual_return - risk_free_annual) / downside_dev_annual, 4)
        if downside_dev_annual > 0
        else None
    )

    return MetricAudit(
        name="Sortino",
        value=sortino,
        unit="ratio",
        formula="(R_anual - Rf) / Downside_Dev_anual",
        inputs={
            "observations": n,
            "trading_days": trading_days,
            "annualized_return_pct": round(annual_return * 100.0, 2),
            "risk_free_annual_pct": round(risk_free_annual * 100.0, 2),
            "downside_vol_annual_pct": round(downside_dev_annual * 100.0, 2),
        },
        notes="Retorno excedente por unidade de volatilidade negativa (abaixo do Rf).",
    )


def calculate_max_drawdown(values: Sequence[float]) -> MetricAudit:
    """Calcula o drawdown máximo histórico a partir de uma série de valores/cotas.

    Args:
        values: Série positiva de valores de patrimônio ou cota acumulada.

    Returns:
        MetricAudit com o drawdown máximo em percentual (valor negativo ou 0).

    Raises:
        ValueError: Se houver valores não finitos ou não positivos.
    """
    _validate_finite(values, "values")
    if len(values) < 2:
        return MetricAudit(
            name="MaxDrawdown",
            value=None,
            unit="%",
            formula="min((V_t - pico_ate_t) / pico_ate_t)",
            inputs={"observations": len(values)},
            notes="Série insuficiente para calcular drawdown.",
        )

    peak = values[0]
    if peak <= 0:
        raise ValueError("Valores da série devem ser estritamente positivos.")

    peak_idx = 0
    best_peak_idx = 0
    trough_idx = 0
    max_dd = 0.0
    for idx, val in enumerate(values):
        if val <= 0:
            raise ValueError("Valores da série devem ser estritamente positivos.")
        if val > peak:
            peak = val
            peak_idx = idx
        dd = (val - peak) / peak
        if dd < max_dd:
            max_dd = dd
            best_peak_idx = peak_idx
            trough_idx = idx

    return MetricAudit(
        name="MaxDrawdown",
        value=round(max_dd * 100.0, 2),
        unit="%",
        formula="min((V_t - pico_ate_t) / pico_ate_t)",
        inputs={
            "observations": len(values),
            "peak_index": best_peak_idx,
            "trough_index": trough_idx,
            "peak_value": round(values[best_peak_idx], 4),
            "trough_value": round(values[trough_idx], 4),
        },
        notes="Maior queda percentual acumulada do pico ao vale.",
    )
