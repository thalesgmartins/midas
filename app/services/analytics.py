"""Análise estatística, risco, correlação, cone de cenários e projeção de metas."""

import logging
import math
from dataclasses import dataclass, field
from datetime import date

import numpy as np
import pandas as pd
import polars as pl
from sqlmodel import Session, delete, select

from app.database.models import Asset, PricePoint

logger = logging.getLogger(__name__)

TRADING_DAYS_YEAR = 252
BENCHMARK_TICKER = "^BVSP"
# Descarta ticks corrompidos do Yahoo (ex.: -99% / +75000% em FIIs)
MAX_ABS_DAILY_RETURN = 0.45
DEFAULT_MILESTONES: tuple[float, ...] = (
    5_000,
    10_000,
    25_000,
    50_000,
    100_000,
    250_000,
)
_DOWNLOAD_ERRORS = (
    OSError,
    TimeoutError,
    ValueError,
    RuntimeError,
    KeyError,
    TypeError,
)


@dataclass
class AssetRisk:
    """Métricas históricas de risco de um ativo individual."""

    ticker: str
    weight_pct: float
    annual_vol_pct: float
    max_drawdown_pct: float
    return_12m_pct: float | None
    beta_ibov: float | None


@dataclass
class CorrelationPair:
    """Par de ativos com sua correlação histórica de retornos diários."""

    ticker_a: str
    ticker_b: str
    corr: float


@dataclass
class ScenarioHorizon:
    """Faixa provável de patrimônio por simulação bootstrap histórica."""

    label: str
    trading_days: int
    p10_value: float
    p50_value: float
    p90_value: float
    p10_pct: float
    p50_pct: float
    p90_pct: float


@dataclass
class GoalProjection:
    """Estimativa de tempo para atingir um marco de patrimônio."""

    target: float
    progress_pct: float
    months: int
    years: float
    reached: bool


@dataclass
class RiskReport:
    """Relatório estatístico consolidado da carteira."""

    has_history: bool
    total_value: float
    days_analyzed: int
    portfolio_vol_pct: float = 0.0
    weighted_avg_vol_pct: float = 0.0
    diversification_benefit_pct: float = 0.0
    portfolio_max_drawdown_pct: float = 0.0
    var_95_30d_pct: float = 0.0
    var_95_30d_brl: float = 0.0
    portfolio_beta: float | None = None
    asset_risks: list[AssetRisk] = field(default_factory=list)
    corr_tickers: list[str] = field(default_factory=list)
    corr_matrix: list[list[float]] = field(default_factory=list)
    high_corr_pairs: list[CorrelationPair] = field(default_factory=list)
    low_corr_pairs: list[CorrelationPair] = field(default_factory=list)
    scenarios: list[ScenarioHorizon] = field(default_factory=list)
    goals: list[GoalProjection] = field(default_factory=list)
    excluded_tickers: list[str] = field(default_factory=list)


def _parse_ref_date(idx: object) -> date:
    if idx is None or (isinstance(idx, float) and math.isnan(idx)):
        raise ValueError("data inválida")
    na_check = pd.isna(idx)
    if isinstance(na_check, (bool, np.bool_)) and bool(na_check):
        raise ValueError("data inválida")
    if type(idx) is date:
        return idx
    date_fn = getattr(idx, "date", None)
    if callable(date_fn):
        ref = date_fn()
        na_ref = pd.isna(ref)
        if isinstance(na_ref, (bool, np.bool_)) and bool(na_ref):
            raise ValueError("data inválida")
        if not isinstance(ref, date):
            raise ValueError("data inválida")
        return ref
    return date.fromisoformat(str(idx)[:10])


def _extract_close_series(
    data: pd.DataFrame,
    sym: str,
    symbol_count: int,
) -> pd.Series:
    if isinstance(data.columns, pd.MultiIndex):
        col_data: pd.Series | pd.DataFrame | None = None
        if ("Close", sym) in data.columns:
            col_data = data[("Close", sym)]
        elif (sym, "Close") in data.columns:
            col_data = data[(sym, "Close")]
        if col_data is None:
            return pd.Series(dtype=float)
        if isinstance(col_data, pd.DataFrame):
            return col_data.iloc[:, 0].dropna()
        return col_data.dropna()

    if "Close" not in data.columns:
        return pd.Series(dtype=float)

    closes = data["Close"]
    if isinstance(closes, pd.DataFrame):
        if sym not in closes.columns:
            return pd.Series(dtype=float)
        selected = closes[sym]
        if isinstance(selected, pd.DataFrame):
            return selected.iloc[:, 0].dropna()
        return selected.dropna()

    if isinstance(closes, pd.Series) and (symbol_count == 1 or closes.name == sym):
        return closes.dropna()
    return pd.Series(dtype=float)


def update_price_history(
    session: Session,
    period: str = "2y",
) -> tuple[int, list[str]]:
    """Baixa fechamentos diários (2 anos) dos ativos da carteira + IBOV em lote.

    Args:
        session: Sessão do banco.
        period: Janela histórica do yfinance (padrão ``"2y"``).

    Returns:
        Quantidade de séries atualizadas e lista de tickers sem dados.
    """
    import yfinance as yf

    assets = [a for a in session.exec(select(Asset)).all() if not a.divisible]
    if not assets:
        return 0, []

    symbol_map = {f"{a.ticker}.SA": a.ticker for a in assets}
    symbol_map[BENCHMARK_TICKER] = BENCHMARK_TICKER
    symbols = list(symbol_map)

    try:
        data = yf.download(
            symbols,
            period=period,
            progress=False,
            auto_adjust=True,
            threads=True,
        )
    except _DOWNLOAD_ERRORS as exc:
        logger.warning("Falha ao baixar histórico de preços: %s", exc)
        return 0, [a.ticker for a in assets]

    if data is None or getattr(data, "empty", True):
        return 0, [a.ticker for a in assets]

    updated = 0
    failed: list[str] = []
    symbol_count = len(symbols)

    for sym, ticker in symbol_map.items():
        try:
            series = _extract_close_series(data, sym, symbol_count)
            if series.empty:
                raise ValueError("série vazia")
            points_by_date: dict[date, float] = {}
            for idx, val in series.items():
                try:
                    ref = _parse_ref_date(idx)
                except (ValueError, TypeError):
                    continue
                close_val = float(val)
                if math.isfinite(close_val) and close_val > 0:
                    points_by_date[ref] = round(close_val, 4)
            if not points_by_date:
                raise ValueError("sem pontos positivos válidos")
        except (KeyError, ValueError, TypeError):
            if ticker != BENCHMARK_TICKER:
                failed.append(ticker)
            continue

        session.exec(
            delete(PricePoint).where(
                PricePoint.ticker == ticker  # type: ignore[arg-type]
            )
        )
        for ref_date, close_val in points_by_date.items():
            pt = PricePoint(ticker=ticker, ref_date=ref_date, close=close_val)
            session.add(pt)
        if ticker != BENCHMARK_TICKER:
            updated += 1

    session.commit()
    return updated, failed


def project_goals(
    current_value: float,
    monthly_contribution: float = 400.0,
    annual_rate_pct: float = 10.0,
    milestones: tuple[float, ...] = DEFAULT_MILESTONES,
) -> list[GoalProjection]:
    """Calcula quantos meses faltam para atingir cada marco de patrimônio.

    Usa a fórmula fechada de juros compostos com aportes mensais constantes.

    Args:
        current_value: Patrimônio atual em reais.
        monthly_contribution: Aporte mensal estimado em reais.
        annual_rate_pct: Taxa de retorno anual esperada (em %).
        milestones: Marcos de patrimônio em reais.

    Returns:
        Lista de projeções ordenadas por marco.

    Raises:
        ValueError: Se qualquer parâmetro for negativo, não finito ou marco inválido.
    """
    if not (
        math.isfinite(current_value)
        and math.isfinite(monthly_contribution)
        and math.isfinite(annual_rate_pct)
    ):
        raise ValueError("Os parâmetros da projeção devem ser números finitos.")
    if current_value < 0:
        raise ValueError("O patrimônio atual não pode ser negativo.")
    if monthly_contribution < 0:
        raise ValueError("O aporte mensal não pode ser negativo.")
    if annual_rate_pct < 0:
        raise ValueError("A taxa de retorno anual não pode ser negativa.")
    for target in milestones:
        if not math.isfinite(target) or target <= 0:
            msg = "Os marcos de patrimônio devem ser positivos e finitos."
            raise ValueError(msg)

    monthly_rate = (1.0 + annual_rate_pct / 100.0) ** (1.0 / 12.0) - 1.0
    pmt = monthly_contribution
    pv = current_value

    projections: list[GoalProjection] = []
    for target in milestones:
        progress = min(100.0, pv / target * 100.0)
        if pv >= target:
            projections.append(GoalProjection(target, 100.0, 0, 0.0, True))
            continue

        if monthly_rate <= 0:
            months = math.ceil((target - pv) / pmt) if pmt > 0 else 999
        elif pv * monthly_rate + pmt <= 0:
            months = 999
        else:
            num = target * monthly_rate + pmt
            den = pv * monthly_rate + pmt
            months = math.ceil(math.log(num / den) / math.log(1.0 + monthly_rate))

        months = max(1, min(months, 999))
        projections.append(
            GoalProjection(
                target=target,
                progress_pct=round(progress, 1),
                months=months,
                years=round(months / 12.0, 1),
                reached=False,
            )
        )
    return projections


def _max_drawdown(returns: pd.Series) -> float:
    if returns.empty:
        return 0.0
    cum = (1.0 + returns).cumprod()
    drawdown = cum / cum.cummax() - 1.0
    return round(float(drawdown.min()) * 100.0, 1)


def _compute_beta(
    asset_ret: pd.Series,
    bench_ret: pd.Series | None,
) -> float | None:
    if bench_ret is None:
        return None
    aligned = pd.concat([asset_ret, bench_ret], axis=1, join="inner").dropna()
    if len(aligned) < 20:
        return None
    b_var = float(aligned.iloc[:, 1].var())
    cov = float(aligned.iloc[:, 0].cov(aligned.iloc[:, 1]))
    if not (math.isfinite(b_var) and b_var > 0 and math.isfinite(cov)):
        return None
    return round(cov / b_var, 2)


def _bootstrap_scenarios(
    port_returns: np.ndarray, total_value: float, simulations: int = 1000
) -> list[ScenarioHorizon]:
    """Gera cones de cenários (P10, P50, P90) por reamostragem determinística."""
    if len(port_returns) < 20 or total_value <= 0:
        return []
    rng = np.random.default_rng(seed=42)
    horizons = [("30 dias", 21), ("90 dias", 63), ("12 meses", 252)]
    results: list[ScenarioHorizon] = []
    for label, days in horizons:
        sampled = rng.choice(port_returns, size=(simulations, days), replace=True)
        growth = np.prod(1.0 + sampled, axis=1)
        p10, p50, p90 = np.percentile(growth, [10, 50, 90])
        results.append(
            ScenarioHorizon(
                label=label,
                trading_days=days,
                p10_value=round(total_value * float(p10), 2),
                p50_value=round(total_value * float(p50), 2),
                p90_value=round(total_value * float(p90), 2),
                p10_pct=round((float(p10) - 1.0) * 100.0, 1),
                p50_pct=round((float(p50) - 1.0) * 100.0, 1),
                p90_pct=round((float(p90) - 1.0) * 100.0, 1),
            )
        )
    return results


def build_risk_report(
    session: Session,
    monthly_contribution: float = 400.0,
    annual_rate_pct: float = 10.0,
) -> RiskReport:
    """Computa volatilidade, drawdown, correlação, cenários e metas da carteira.

    Args:
        session: Sessão do banco de dados.
        monthly_contribution: Aporte mensal para projeção de metas.
        annual_rate_pct: Taxa de retorno anual esperada (em %).

    Returns:
        Relatório estatístico consolidado da carteira.

    Raises:
        ValueError: Se os parâmetros de projeção forem negativos ou inválidos.
    """
    assets = list(session.exec(select(Asset)).all())
    total_value = sum(a.value for a in assets)
    goals = project_goals(total_value, monthly_contribution, annual_rate_pct)

    variable = [a for a in assets if not a.divisible and a.value > 0]
    if not variable:
        return RiskReport(
            has_history=False,
            total_value=total_value,
            days_analyzed=0,
            goals=goals,
        )

    tickers = [a.ticker for a in variable]
    points = list(
        session.exec(
            select(PricePoint).where(
                PricePoint.ticker.in_(  # type: ignore[attr-defined]
                    tickers + [BENCHMARK_TICKER]
                )
            )
        ).all()
    )
    if not points:
        return RiskReport(
            has_history=False,
            total_value=total_value,
            days_analyzed=0,
            goals=goals,
            excluded_tickers=[a.ticker for a in variable],
        )

    pl_df = (
        pl.DataFrame(
            {
                "date": [p.ref_date for p in points],
                "ticker": [p.ticker for p in points],
                "close": [float(p.close) for p in points],
            }
        )
        .sort(["ticker", "date"])
        .unique(subset=["ticker", "date"], keep="last", maintain_order=True)
        .with_columns(
            pl.col("close").pct_change().over("ticker").alias("ret"),
        )
        .with_columns(
            pl.when(pl.col("ret").abs() <= MAX_ABS_DAILY_RETURN)
            .then(pl.col("ret"))
            .otherwise(None)
            .alias("ret"),
        )
    )
    pivoted = pl_df.pivot(on="ticker", index="date", values="ret").sort("date")
    returns = (
        pd.DataFrame(pivoted.to_dict(as_series=False))
        .set_index("date")
        .dropna(how="all")
    )

    available: list[Asset] = []
    for asset in variable:
        if asset.ticker not in returns.columns:
            continue
        if int(returns[asset.ticker].count()) >= 20:
            available.append(asset)
    excluded_tickers = [a.ticker for a in variable if a not in available]
    if not available:
        return RiskReport(
            has_history=False,
            total_value=total_value,
            days_analyzed=0,
            goals=goals,
            excluded_tickers=excluded_tickers,
        )

    avail_tickers = [a.ticker for a in available]
    asset_returns = returns[avail_tickers].dropna(how="any")
    while len(asset_returns) < 20 and len(available) > 1:
        shortest = min(
            available,
            key=lambda a: (int(returns[a.ticker].count()), -a.value),
        )
        available.remove(shortest)
        excluded_tickers.append(shortest.ticker)
        avail_tickers = [a.ticker for a in available]
        asset_returns = returns[avail_tickers].dropna(how="any")

    if len(asset_returns) < 20:
        for asset in available:
            if asset.ticker not in excluded_tickers:
                excluded_tickers.append(asset.ticker)
        return RiskReport(
            has_history=False,
            total_value=total_value,
            days_analyzed=0,
            goals=goals,
            excluded_tickers=excluded_tickers,
        )

    avail_value = sum(a.value for a in available)
    rf_value = sum(a.value for a in assets if a.divisible and a.value > 0)
    analyzed_value = avail_value + rf_value
    if analyzed_value <= 0:
        return RiskReport(
            has_history=False,
            total_value=total_value,
            days_analyzed=0,
            goals=goals,
            excluded_tickers=excluded_tickers,
        )

    weights = {a.ticker: a.value / analyzed_value for a in available}
    rf_weight = rf_value / analyzed_value
    rf_daily = (1.105 ** (1.0 / TRADING_DAYS_YEAR)) - 1.0

    rv_daily = sum(asset_returns[t] * w for t, w in weights.items())
    port_daily = pd.Series(
        rv_daily + rf_weight * rf_daily,
        index=asset_returns.index,
    ).dropna()

    bench: pd.Series | None = None
    if BENCHMARK_TICKER in returns.columns:
        bench = returns[BENCHMARK_TICKER].dropna()

    asset_risks: list[AssetRisk] = []
    weighted_vol_sum = 0.0
    for asset in sorted(available, key=lambda a: -a.value):
        aligned_s = asset_returns[asset.ticker]
        aligned_vol = float(aligned_s.std()) * math.sqrt(TRADING_DAYS_YEAR) * 100.0
        weighted_vol_sum += weights[asset.ticker] * aligned_vol

        full_s = returns[asset.ticker].dropna()
        vol = float(full_s.std()) * math.sqrt(TRADING_DAYS_YEAR) * 100.0
        dd = _max_drawdown(full_s)
        tail_12m = full_s.tail(TRADING_DAYS_YEAR)
        ret_12m: float | None = None
        if len(tail_12m) >= 2:
            ret_12m = round((float((1.0 + tail_12m).prod()) - 1.0) * 100.0, 1)
        beta = _compute_beta(full_s, bench)
        asset_risks.append(
            AssetRisk(
                ticker=asset.ticker,
                weight_pct=round(weights[asset.ticker] * 100.0, 1),
                annual_vol_pct=round(vol, 1),
                max_drawdown_pct=dd,
                return_12m_pct=ret_12m,
                beta_ibov=beta,
            )
        )

    port_std = float(port_daily.std()) * math.sqrt(TRADING_DAYS_YEAR)
    port_vol = round(port_std * 100.0, 1)
    weighted_avg_vol = round(weighted_vol_sum, 1)
    div_benefit = round(max(0.0, weighted_avg_vol - port_vol), 1)
    port_dd = _max_drawdown(port_daily)
    port_beta = _compute_beta(port_daily, bench)

    # VaR 95% para 30 dias (21 pregões) via bootstrap
    port_arr = port_daily.to_numpy(dtype=float)
    scenarios = _bootstrap_scenarios(port_arr, total_value)
    rng = np.random.default_rng(seed=99)
    sim_30d = np.prod(1.0 + rng.choice(port_arr, size=(1000, 21)), axis=1)
    var_pct = round(min(0.0, (float(np.percentile(sim_30d, 5)) - 1.0) * 100.0), 1)
    var_brl = round(abs(var_pct) / 100.0 * total_value, 2)

    # Matriz de correlação (top 10 ativos por peso para legibilidade)
    top_tickers = [r.ticker for r in asset_risks[:10]]
    corr_df = asset_returns[top_tickers].corr().fillna(0.0)
    corr_arr = corr_df.to_numpy()
    corr_matrix = [[round(float(v), 2) for v in row] for row in corr_arr]

    pairs: list[CorrelationPair] = []
    for i, t_a in enumerate(top_tickers):
        for j in range(i + 1, len(top_tickers)):
            pairs.append(CorrelationPair(t_a, top_tickers[j], corr_matrix[i][j]))
    pairs_desc = sorted(pairs, key=lambda p: -p.corr)
    high_corr = [p for p in pairs_desc if p.corr >= 0.45][:5]
    low_corr = sorted(pairs, key=lambda p: p.corr)[:4]

    return RiskReport(
        has_history=True,
        total_value=total_value,
        days_analyzed=len(port_daily),
        portfolio_vol_pct=port_vol,
        weighted_avg_vol_pct=weighted_avg_vol,
        diversification_benefit_pct=div_benefit,
        portfolio_max_drawdown_pct=port_dd,
        var_95_30d_pct=var_pct,
        var_95_30d_brl=var_brl,
        portfolio_beta=port_beta,
        asset_risks=asset_risks,
        corr_tickers=top_tickers,
        corr_matrix=corr_matrix,
        high_corr_pairs=high_corr,
        low_corr_pairs=low_corr,
        scenarios=scenarios,
        goals=goals,
        excluded_tickers=excluded_tickers,
    )


def compute_rv_daily_returns(session: Session) -> list[float]:
    """Calcula série limpa de retornos diários ponderados da renda variável.

    Usa os pesos atuais de valor de mercado dos ativos de renda variável com
    histórico em ``PricePoint``, descartando dias com variação anômala acima
    de ``MAX_ABS_DAILY_RETURN``.

    Args:
        session: Sessão ativa do banco de dados.

    Returns:
        Lista ordenada de retornos diários decimais ponderados.
    """
    assets = list(session.exec(select(Asset)).all())
    variable = [a for a in assets if not a.divisible and a.value > 0]
    if not variable:
        return []

    total_rv = sum(a.value for a in variable)
    weights = {a.ticker: a.value / total_rv for a in variable}
    tickers = list(weights.keys())

    points = list(
        session.exec(
            select(PricePoint).where(
                PricePoint.ticker.in_(tickers)  # type: ignore[attr-defined]
            )
        ).all()
    )
    if not points:
        return []

    df = pl.DataFrame(
        {
            "ticker": [p.ticker for p in points],
            "ref_date": [p.ref_date for p in points],
            "close": [float(p.close) for p in points],
        }
    )
    wide = (
        df.sort("ref_date")
        .pivot(on="ticker", index="ref_date", values="close", aggregate_function="last")
        .sort("ref_date")
    )
    available = [t for t in tickers if t in wide.columns]
    if not available:
        return []

    active_weight_sum = sum(weights[t] for t in available)
    if active_weight_sum <= 0:
        return []
    norm_weights = {t: weights[t] / active_weight_sum for t in available}

    ret_exprs = [pl.col(t).pct_change().alias(t) for t in available]
    returns_df = wide.select(["ref_date", *ret_exprs]).drop_nulls()
    if returns_df.height < 2:
        return []

    valid_mask = pl.all_horizontal(
        [pl.col(t).abs() <= MAX_ABS_DAILY_RETURN for t in available]
    )
    clean_df = returns_df.filter(valid_mask)
    if clean_df.height < 2:
        return []

    weighted_expr = pl.sum_horizontal([pl.col(t) * norm_weights[t] for t in available])
    series = clean_df.select(weighted_expr.alias("port_ret"))["port_ret"]
    return [float(val) for val in series.to_list()]
