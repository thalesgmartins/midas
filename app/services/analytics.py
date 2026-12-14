"""Análise estatística, risco, correlação, cone de cenários e projeção de metas."""

import copy
import logging
import math
import threading
from dataclasses import dataclass, field
from datetime import date, timedelta

import httpx
import numpy as np
import pandas as pd
import polars as pl
from sqlalchemy import func
from sqlmodel import Session, col, delete, select

from app.database.models import (
    Asset,
    AssetClass,
    AssetFundamentals,
    AssetStatus,
    AssetType,
    PortfolioSnapshot,
    PricePoint,
    WatchlistAsset,
)
from app.services import b3_catalog, benchmarks, valuation

logger = logging.getLogger(__name__)

TRADING_DAYS_YEAR = 252
BENCHMARK_TICKER = "^BVSP"
IFIX_PRIMARY_SYMBOL = "IFIX.SA"
IFIX_FALLBACK_SYMBOL = "XFIX11.SA"
_BENCHMARK_INTERNAL_TICKERS = frozenset(
    {
        BENCHMARK_TICKER,
        benchmarks.IFIX_TICKER,
        benchmarks.CDI_TICKER,
        benchmarks.IPCA_TICKER,
    }
)
# Descarta ticks corrompidos do Yahoo (ex.: -99% / +75000% em FIIs)
MAX_ABS_DAILY_RETURN = 0.45
MAX_ASSET_WEIGHT_PCT = 15.0
MAX_SEGMENT_WEIGHT_PCT = 35.0
MIN_TAIL_WEIGHT_PCT = 1.5
ACAO_WINDOW_MIN = 8
ACAO_WINDOW_MAX = 15
SHARPE_REG_DELTA = 0.05
RISK_PARITY_SHRINKAGE_LAMBDA = 0.1
_DIVERSIFIED_KEYWORDS = ("etf", "índice", "indice", "fundo", "internacional")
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
    risk_contribution_pct: float = 0.0
    class_name: str = ""


@dataclass(frozen=True)
class ClassRiskContribution:
    """Agregado de contribuição de risco (%RC) vs peso patrimonial por classe."""

    class_name: str
    weight_pct: float
    risk_contribution_pct: float
    delta_pp: float


@dataclass(frozen=True)
class ConcentrationInput:
    """Entrada pura de uma posição para avaliação de guardrails de concentração."""

    ticker: str
    class_name: str
    segment: str
    value: float
    divisible: bool = False


@dataclass(frozen=True)
class ConcentrationAlert:
    """Alerta de violação de guardrail de concentração por ativo ou segmento."""

    scope: str
    name: str
    weight_pct: float
    limit_pct: float
    excess_pp: float
    severity: str
    message: str


@dataclass(frozen=True)
class PulverizationInput:
    """Entrada pura para avaliação de guardrails anti-pulverização."""

    ticker: str
    class_name: str
    asset_type: str
    value: float
    divisible: bool = False
    is_active: bool = True


@dataclass(frozen=True)
class PulverizationAlert:
    """Alerta não-bloqueante de cauda (<1,5%) ou janela de ações (8–15)."""

    scope: str  # "cauda" | "contagem_acoes"
    ticker: str | None
    weight_pct: float | None
    count: int | None
    limit_label: str
    message: str


@dataclass(frozen=True)
class SharpeAttributionItem:
    """Decomposição individual de excesso de retorno, risco e papel no Sharpe."""

    ticker: str
    class_name: str
    weight_pct: float
    excess_return_12m_pct: float
    annual_vol_pct: float
    sharpe_i: float | None
    rc_pct: float
    corr_with_portfolio: float
    role: str  # "detrator" | "amortecedor" | "neutro"


@dataclass(frozen=True)
class SharpeRegularizationScenario:
    """Simulação determinística de aporte (+5 p.p.) para regularização do Sharpe."""

    target: str
    target_type: str  # "asset" | "rf_cdi" | "exterior"
    delta_sharpe: float
    delta_vol_pp: float
    delta_dy_pp: float
    margin_of_safety_pct: float | None
    markowitz_improves: bool
    pros: list[str]
    cons: list[str]
    hindsight_warning: str | None = None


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
    avg_pairwise_corr: float | None = None
    effective_bets: float | None = None
    correlation_clusters: list[dict[str, object]] = field(default_factory=list)
    correlation_shields: list[dict[str, object]] = field(default_factory=list)
    correlation_insights: list[dict[str, str]] = field(default_factory=list)
    asset_avg_corr: dict[str, float] = field(default_factory=dict)
    class_risk_contributions: list[ClassRiskContribution] = field(default_factory=list)
    concentration_alerts: list[ConcentrationAlert] = field(default_factory=list)
    pulverization_alerts: list[PulverizationAlert] = field(default_factory=list)
    sharpe_attribution: list[SharpeAttributionItem] = field(default_factory=list)
    sharpe_regularization_scenarios: list[SharpeRegularizationScenario] = field(
        default_factory=list
    )
    rf_source: str = "default_fallback_10.5pct"
    window_start: str | None = None
    window_end: str | None = None
    shrinkage_applied: bool = False
    var_horizon_trading_days: int = 21
    bootstrap_simulations: int = 1000
    bootstrap_seed: int = 99


@dataclass(frozen=True)
class _CorrelationAnalysis:
    """Agregado interno de correlação completa sobre todos os ativos RV."""

    top_tickers: list[str]
    corr_matrix: list[list[float]]
    high_corr_pairs: list[CorrelationPair]
    low_corr_pairs: list[CorrelationPair]
    avg_pairwise_corr: float | None
    effective_bets: float | None
    correlation_clusters: list[dict[str, object]]
    correlation_shields: list[dict[str, object]]
    correlation_insights: list[dict[str, str]]
    asset_avg_corr: dict[str, float]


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


def _extract_valid_points(series: pd.Series) -> dict[date, float]:
    points_by_date: dict[date, float] = {}
    for idx, val in series.items():
        try:
            ref = _parse_ref_date(idx)
        except (ValueError, TypeError):
            continue
        close_val = float(val)
        if math.isfinite(close_val) and close_val > 0:
            points_by_date[ref] = round(close_val, 4)
    return points_by_date


def _save_price_points(
    session: Session, ticker: str, points_by_date: dict[date, float]
) -> None:
    session.exec(
        delete(PricePoint).where(
            PricePoint.ticker == ticker  # type: ignore[arg-type]
        )
    )
    for ref_date, close_val in points_by_date.items():
        session.add(PricePoint(ticker=ticker, ref_date=ref_date, close=close_val))


def update_price_history(
    session: Session,
    period: str = "2y",
    bcb_transport: httpx.BaseTransport | None = None,
) -> tuple[int, list[str]]:
    """Baixa fechamentos diários (2 anos) dos ativos da carteira e benchmarks.

    Coleta ativos de renda variável, ``^BVSP`` (IBOV) e ``IFIX.SA`` (com
    fallback para ``XFIX11.SA``, salvo sob o ticker ``IFIX``), além de ``^CDI``
    (BCB SGS 12) e ``^IPCA`` (BCB SGS 433).

    Args:
        session: Sessão do banco.
        period: Janela histórica do yfinance (padrão ``"2y"``).
        bcb_transport: Transporte ``httpx`` opcional para testes isolados do BCB.

    Returns:
        Quantidade de séries de ativos atualizadas e lista de tickers sem dados.
    """
    import yfinance as yf

    assets = [a for a in session.exec(select(Asset)).all() if not a.divisible]
    if not assets:
        benchmarks.sync_bcb_benchmarks(session, years=2, transport=bcb_transport)
        return 0, []

    symbol_map = {f"{a.ticker}.SA": a.ticker for a in assets}
    symbol_map[BENCHMARK_TICKER] = BENCHMARK_TICKER
    symbol_map[IFIX_PRIMARY_SYMBOL] = benchmarks.IFIX_TICKER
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
        benchmarks.sync_bcb_benchmarks(session, years=2, transport=bcb_transport)
        return 0, [a.ticker for a in assets]

    if data is None or getattr(data, "empty", True):
        benchmarks.sync_bcb_benchmarks(session, years=2, transport=bcb_transport)
        return 0, [a.ticker for a in assets]

    updated = 0
    failed: list[str] = []
    symbol_count = len(symbols)
    ifix_saved = False
    any_series_saved = False

    for sym, ticker in symbol_map.items():
        try:
            series = _extract_close_series(data, sym, symbol_count)
            if series.empty:
                raise ValueError("série vazia")
            points_by_date = _extract_valid_points(series)
            if not points_by_date:
                raise ValueError("sem pontos positivos válidos")
            if ticker == benchmarks.IFIX_TICKER and len(points_by_date) < 20:
                raise ValueError("série IFIX insuficiente para benchmark")
        except (KeyError, ValueError, TypeError):
            if ticker not in _BENCHMARK_INTERNAL_TICKERS:
                failed.append(ticker)
            continue

        _save_price_points(session, ticker, points_by_date)
        any_series_saved = True
        if ticker == benchmarks.IFIX_TICKER:
            ifix_saved = True
        elif ticker not in _BENCHMARK_INTERNAL_TICKERS:
            updated += 1

    if not ifix_saved and any_series_saved:
        try:
            fb_data = yf.download(
                [IFIX_FALLBACK_SYMBOL],
                period=period,
                progress=False,
                auto_adjust=True,
                threads=False,
            )
            if fb_data is not None and not getattr(fb_data, "empty", True):
                fb_series = _extract_close_series(fb_data, IFIX_FALLBACK_SYMBOL, 1)
                fb_points = _extract_valid_points(fb_series)
                if fb_points:
                    _save_price_points(session, benchmarks.IFIX_TICKER, fb_points)
        except _DOWNLOAD_ERRORS as exc:
            logger.warning("Fallback %s indisponível: %s", IFIX_FALLBACK_SYMBOL, exc)

    session.commit()
    benchmarks.sync_bcb_benchmarks(session, years=2, transport=bcb_transport)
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


def _max_drawdown_arr(returns: np.ndarray) -> float:
    if returns.size == 0:
        return 0.0
    cum = np.cumprod(1.0 + returns)
    running_max = np.maximum.accumulate(cum)
    drawdown = cum / running_max - 1.0
    return round(float(np.min(drawdown)) * 100.0, 1)


def _compute_beta_arrays(
    asset_arr: np.ndarray,
    bench_arr: np.ndarray,
) -> float | None:
    if asset_arr.size < 20 or bench_arr.size != asset_arr.size:
        return None
    b_var = float(np.var(bench_arr, ddof=1))
    if not (math.isfinite(b_var) and b_var > 0):
        return None
    cov = float(np.cov(asset_arr, bench_arr, ddof=1)[0, 1])
    if not math.isfinite(cov):
        return None
    return round(cov / b_var, 2)


_RISK_CACHE_LOCK = threading.Lock()
_RISK_CACHE: dict[tuple[object, ...], RiskReport] = {}
_AVG_CORR_CACHE: dict[tuple[object, ...], dict[str, float]] = {}
_DAILY_SERIES_CACHE: dict[tuple[object, ...], tuple[list[float], list[float]]] = {}
_RISK_CACHE_MAX_ENTRIES = 16


def clear_risk_cache() -> None:
    """Limpa os caches em memória de risco, correlações e séries diárias."""
    with _RISK_CACHE_LOCK:
        _RISK_CACHE.clear()
        _AVG_CORR_CACHE.clear()
        _DAILY_SERIES_CACHE.clear()


def _risk_cache_key(
    session: Session,
    assets: list[Asset],
    monthly_contribution: float,
    annual_rate_pct: float,
) -> tuple[object, ...]:
    assets_sig = tuple(
        sorted(
            (
                a.id,
                a.ticker,
                a.asset_class_id,
                a.segment,
                a.divisible,
                round(a.quantity, 6),
                round(a.current_price, 4),
                round(a.balance, 2),
                a.rf_indexer,
                a.asset_type.value,
                a.status.value,
            )
            for a in assets
        )
    )
    pp_stats = session.exec(
        select(func.count(col(PricePoint.id)), func.max(col(PricePoint.ref_date)))
    ).one()
    fund_stats = session.exec(
        select(
            func.count(col(AssetFundamentals.id)),
            func.max(col(AssetFundamentals.updated_at)),
        )
    ).one()
    pp_count = int(pp_stats[0] or 0)
    pp_max_date = pp_stats[1]
    return (
        assets_sig,
        pp_count,
        pp_max_date,
        int(fund_stats[0] or 0),
        fund_stats[1],
        round(monthly_contribution, 2),
        round(annual_rate_pct, 4),
    )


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

    Usa Polars + NumPy para o pivô de retornos e cache em memória indexado pela
    assinatura atual de ``Asset`` e ``PricePoint`` (invalidação instantânea).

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

    cache_key = _risk_cache_key(session, assets, monthly_contribution, annual_rate_pct)
    with _RISK_CACHE_LOCK:
        cached = _RISK_CACHE.get(cache_key)
    if cached is not None:
        return copy.deepcopy(cached)

    report = _compute_risk_report(session, assets, total_value, goals)
    with _RISK_CACHE_LOCK:
        if len(_RISK_CACHE) >= _RISK_CACHE_MAX_ENTRIES:
            _RISK_CACHE.clear()
        _RISK_CACHE[cache_key] = copy.deepcopy(report)
    return report


def compute_risk_contributions(
    returns_matrix: np.ndarray,
    weights: np.ndarray,
    shrinkage_lambda: float = RISK_PARITY_SHRINKAGE_LAMBDA,
) -> tuple[np.ndarray, np.ndarray]:
    """Calcula contribuição de risco absoluta (RC_i) e percentual (%RC_i).

    Implementa decomposição de Euler da volatilidade anualizada da carteira
    ``RC_i = w_i * (Sigma @ w)_i / sigma_p`` e ``%RC_i = RC_i / sigma_p * 100``,
    com shrinkage leve na diagonal (``lambda=0.1``) quando ``n < 2 * k``.

    Args:
        returns_matrix: Matriz ``(n, k)`` de retornos diários alinhados.
        weights: Vetor ``(k,)`` de pesos da carteira.
        shrinkage_lambda: Peso de shrinkage diagonal quando ``n < 2 * k``.

    Returns:
        Tupla ``(rc_annual_pct, rc_share_pct)`` de vetores ``(k,)``.
    """
    k = int(weights.size)
    zeros = np.zeros(k, dtype=float)
    if k == 0 or returns_matrix.ndim != 2 or returns_matrix.shape[0] < 2:
        return zeros, zeros.copy()
    if returns_matrix.shape[1] != k:
        raise ValueError("Dimensões de returns_matrix e weights incompatíveis.")

    n_obs = int(returns_matrix.shape[0])
    cov = np.atleast_2d(np.cov(returns_matrix, rowvar=False, ddof=1)) * float(
        TRADING_DAYS_YEAR
    )
    if not np.all(np.isfinite(cov)):
        return zeros, zeros.copy()

    if n_obs < 2 * k and shrinkage_lambda > 0.0:
        diag = np.diag(np.diag(cov))
        cov = (1.0 - shrinkage_lambda) * cov + shrinkage_lambda * diag

    sigma_w = cov @ weights
    port_var = float(weights @ sigma_w)
    if not math.isfinite(port_var) or port_var <= 1e-18:
        return zeros, zeros.copy()

    sigma_p = math.sqrt(port_var)
    rc_abs = weights * (sigma_w / sigma_p)
    rc_share = (rc_abs / sigma_p) * 100.0
    return rc_abs * 100.0, rc_share


def is_diversified_vehicle(
    ticker: str,
    class_name: str,
    segment: str,
    divisible: bool = False,
) -> bool:
    """Identifica ETFs, fundos diversificados e RF isentos do teto por ativo.

    Args:
        ticker: Código do ativo.
        class_name: Nome da classe do ativo.
        segment: Segmento ou setor do ativo.
        divisible: Se o ativo é divisível (Renda Fixa / caixa).

    Returns:
        ``True`` quando o ativo é isento do limite individual de concentração.
    """
    if divisible:
        return True
    tk_upper = ticker.strip().upper()
    if tk_upper in b3_catalog.KNOWN_ETF_TICKERS:
        return True
    blob = f"{class_name} {segment}".lower()
    if "renda fixa" in blob:
        return True
    return any(kw in blob for kw in _DIVERSIFIED_KEYWORDS)


def evaluate_concentration_guardrails(
    items: list[ConcentrationInput],
    max_asset_pct: float = MAX_ASSET_WEIGHT_PCT,
    max_segment_pct: float = MAX_SEGMENT_WEIGHT_PCT,
) -> list[ConcentrationAlert]:
    """Avalia violações dos guardrails de concentração por ativo e segmento.

    Args:
        items: Posições da carteira com valor positivo.
        max_asset_pct: Limite máximo (%) por ativo individual não diversificado.
        max_segment_pct: Limite máximo (%) por segmento econômico.

    Returns:
        Lista de alertas ordenada por ``excess_pp`` decrescente.
    """
    valid = [item for item in items if math.isfinite(item.value) and item.value > 0]
    total = sum(item.value for item in valid)
    if total <= 0:
        return []

    alerts: list[ConcentrationAlert] = []
    seg_values: dict[str, float] = {}

    for item in valid:
        w_pct = item.value / total * 100.0
        if (
            not is_diversified_vehicle(
                item.ticker, item.class_name, item.segment, item.divisible
            )
            and w_pct > max_asset_pct
        ):
            excess = round(w_pct - max_asset_pct, 1)
            severity = "critico" if w_pct > max_asset_pct * 1.2 else "aviso"
            alerts.append(
                ConcentrationAlert(
                    scope="ativo",
                    name=item.ticker,
                    weight_pct=round(w_pct, 1),
                    limit_pct=max_asset_pct,
                    excess_pp=excess,
                    severity=severity,
                    message=(
                        f"{item.ticker} representa {_fmt_pt(w_pct, 1)}% "
                        f"(teto {_fmt_pt(max_asset_pct, 0)}%, "
                        f"+{_fmt_pt(excess, 1)} p.p.)."
                    ),
                )
            )

        seg_key = item.segment.strip()
        if seg_key and not item.divisible:
            seg_values[seg_key] = seg_values.get(seg_key, 0.0) + item.value

    for seg_name, seg_val in seg_values.items():
        seg_pct = seg_val / total * 100.0
        if seg_pct > max_segment_pct:
            excess = round(seg_pct - max_segment_pct, 1)
            severity = "critico" if seg_pct > max_segment_pct * 1.2 else "aviso"
            alerts.append(
                ConcentrationAlert(
                    scope="segmento",
                    name=seg_name,
                    weight_pct=round(seg_pct, 1),
                    limit_pct=max_segment_pct,
                    excess_pp=excess,
                    severity=severity,
                    message=(
                        f"Segmento {seg_name} soma {_fmt_pt(seg_pct, 1)}% "
                        f"(teto {_fmt_pt(max_segment_pct, 0)}%, "
                        f"+{_fmt_pt(excess, 1)} p.p.)."
                    ),
                )
            )

    alerts.sort(key=lambda a: (-a.excess_pp, -a.weight_pct, a.name))
    return alerts


def evaluate_pulverization_guardrails(
    items: list[PulverizationInput],
    min_tail_pct: float = MIN_TAIL_WEIGHT_PCT,
    acao_min: int = ACAO_WINDOW_MIN,
    acao_max: int = ACAO_WINDOW_MAX,
) -> list[PulverizationAlert]:
    """Avalia guardrails não-bloqueantes de cauda (<1,5%) e janela de ações (8–15).

    Args:
        items: Posições da carteira com valor, tipo de ativo e status.
        min_tail_pct: Limite mínimo (%) na carteira para posições RV individuais.
        acao_min: Quantidade mínima recomendada de posições do tipo ``acao``.
        acao_max: Quantidade máxima recomendada de posições do tipo ``acao``.

    Returns:
        Lista de ``PulverizationAlert`` em ordem determinística.
    """
    valid = [it for it in items if math.isfinite(it.value) and it.value > 0]
    total = sum(it.value for it in valid)
    if total <= 0:
        return []

    alerts: list[PulverizationAlert] = []
    acao_count = 0

    for it in sorted(valid, key=lambda x: (x.value, x.ticker)):
        if (
            it.is_active
            and not it.divisible
            and it.asset_type.strip().lower() == AssetType.ACAO.value
        ):
            acao_count += 1
        if it.divisible or not it.is_active:
            continue
        w_pct = round(it.value / total * 100.0, 2)
        if 0.0 < w_pct < min_tail_pct:
            alerts.append(
                PulverizationAlert(
                    scope="cauda",
                    ticker=it.ticker,
                    weight_pct=w_pct,
                    count=None,
                    limit_label=f">= {_fmt_pt(min_tail_pct, 1)}%",
                    message=(
                        f"{it.ticker} representa {_fmt_pt(w_pct, 2)}% da carteira "
                        f"(< {_fmt_pt(min_tail_pct, 1)}%; posição de cauda)."
                    ),
                )
            )

    if acao_count > 0 and (acao_count < acao_min or acao_count > acao_max):
        cond = f"< {acao_min}" if acao_count < acao_min else f"> {acao_max}"
        alerts.append(
            PulverizationAlert(
                scope="contagem_acoes",
                ticker=None,
                weight_pct=None,
                count=acao_count,
                limit_label=f"{acao_min}–{acao_max} ações",
                message=(
                    f"Carteira possui {acao_count} ação(ões) ativa(s) "
                    f"({cond}; janela sugerida {acao_min}–{acao_max})."
                ),
            )
        )
    return alerts


def compute_concentration_alerts(session: Session) -> list[ConcentrationAlert]:
    """Calcula alertas de concentração direto da composição atual do banco.

    Args:
        session: Sessão do banco de dados.

    Returns:
        Lista de alertas ordenada por excesso decrescente.
    """
    class_map = {
        c.id: c.name for c in session.exec(select(AssetClass)).all() if c.id is not None
    }
    assets = list(session.exec(select(Asset)).all())
    inputs = [
        ConcentrationInput(
            ticker=a.ticker,
            class_name=class_map.get(a.asset_class_id, "Sem classe"),
            segment=a.segment,
            value=a.value,
            divisible=a.divisible,
        )
        for a in assets
        if a.value > 0
    ]
    return evaluate_concentration_guardrails(inputs)


def _compute_risk_report(
    session: Session,
    assets: list[Asset],
    total_value: float,
    goals: list[GoalProjection],
) -> RiskReport:
    class_map = {
        c.id: c.name for c in session.exec(select(AssetClass)).all() if c.id is not None
    }
    conc_inputs = [
        ConcentrationInput(
            ticker=a.ticker,
            class_name=class_map.get(a.asset_class_id, "Sem classe"),
            segment=a.segment,
            value=a.value,
            divisible=a.divisible,
        )
        for a in assets
        if a.value > 0
    ]
    concentration_alerts = evaluate_concentration_guardrails(conc_inputs)
    pulv_inputs = [
        PulverizationInput(
            ticker=a.ticker,
            class_name=class_map.get(a.asset_class_id, "Sem classe"),
            asset_type=a.asset_type.value if a.asset_type else AssetType.ACAO.value,
            value=a.value,
            divisible=a.divisible,
            is_active=a.status == AssetStatus.ATIVO,
        )
        for a in assets
        if a.value > 0
    ]
    pulverization_alerts = evaluate_pulverization_guardrails(pulv_inputs)

    variable = [a for a in assets if not a.divisible and a.value > 0]
    if not variable:
        return RiskReport(
            has_history=False,
            total_value=total_value,
            days_analyzed=0,
            goals=goals,
            concentration_alerts=concentration_alerts,
            pulverization_alerts=pulverization_alerts,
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
            concentration_alerts=concentration_alerts,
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

    col_counts: dict[str, int] = {
        c: int(pivoted[c].drop_nulls().len()) for c in pivoted.columns if c != "date"
    }
    available: list[Asset] = [
        asset for asset in variable if col_counts.get(asset.ticker, 0) >= 20
    ]
    excluded_tickers = [a.ticker for a in variable if a not in available]
    if not available:
        return RiskReport(
            has_history=False,
            total_value=total_value,
            days_analyzed=0,
            goals=goals,
            excluded_tickers=excluded_tickers,
            concentration_alerts=concentration_alerts,
            pulverization_alerts=pulverization_alerts,
        )

    avail_tickers = [a.ticker for a in available]
    aligned_pl = pivoted.select(["date", *avail_tickers]).drop_nulls()
    while aligned_pl.height < 20 and len(available) > 1:
        shortest = min(
            available,
            key=lambda a: (col_counts.get(a.ticker, 0), -a.value),
        )
        available.remove(shortest)
        excluded_tickers.append(shortest.ticker)
        avail_tickers = [a.ticker for a in available]
        aligned_pl = pivoted.select(["date", *avail_tickers]).drop_nulls()

    if aligned_pl.height < 20:
        for asset in available:
            if asset.ticker not in excluded_tickers:
                excluded_tickers.append(asset.ticker)
        return RiskReport(
            has_history=False,
            total_value=total_value,
            days_analyzed=0,
            goals=goals,
            excluded_tickers=excluded_tickers,
            concentration_alerts=concentration_alerts,
            pulverization_alerts=pulverization_alerts,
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
            concentration_alerts=concentration_alerts,
            pulverization_alerts=pulverization_alerts,
        )

    weights = {a.ticker: a.value / analyzed_value for a in available}
    rf_weight = rf_value / analyzed_value
    aligned_dates: list[date] = [d for d in aligned_pl["date"].to_list()]
    window_start = aligned_dates[0].isoformat() if aligned_dates else None
    window_end = aligned_dates[-1].isoformat() if aligned_dates else None

    cdi_rates = benchmarks.load_cached_daily_rates(session, benchmarks.CDI_TICKER)
    rf_series = (
        _align_cdi_for_dates(aligned_dates, cdi_rates) if len(cdi_rates) >= 2 else []
    )
    rv_mat = aligned_pl.select(avail_tickers).to_numpy()
    w_vec = np.array([weights[t] for t in avail_tickers], dtype=float)
    if rf_series and len(rf_series) == aligned_pl.height:
        rf_source = "bcb_sgs_12_cdi"
        rf_contrib = rf_weight * np.asarray(rf_series, dtype=float)
        port_arr = np.asarray(rv_mat @ w_vec + rf_contrib, dtype=float)
    else:
        rf_source = "default_fallback_10.5pct"
        rf_daily = (1.105 ** (1.0 / TRADING_DAYS_YEAR)) - 1.0
        port_arr = np.asarray(rv_mat @ w_vec + rf_weight * rf_daily, dtype=float)

    shrinkage_applied = (
        rv_mat.ndim == 2
        and int(rv_mat.shape[0]) >= 2
        and int(rv_mat.shape[0]) < 2 * len(avail_tickers)
    )
    _, rc_share_arr = compute_risk_contributions(rv_mat, w_vec)
    rc_share_by_ticker = {
        tk: round(float(rc_share_arr[idx]), 1) for idx, tk in enumerate(avail_tickers)
    }

    has_bench = BENCHMARK_TICKER in pivoted.columns

    asset_risks: list[AssetRisk] = []
    weighted_vol_sum = 0.0
    for asset in sorted(available, key=lambda a: -a.value):
        aligned_arr = aligned_pl[asset.ticker].to_numpy()
        aligned_vol = float(np.std(aligned_arr, ddof=1)) * math.sqrt(TRADING_DAYS_YEAR)
        weighted_vol_sum += weights[asset.ticker] * (aligned_vol * 100.0)

        full_arr = pivoted[asset.ticker].drop_nulls().to_numpy()
        vol = float(np.std(full_arr, ddof=1)) * math.sqrt(TRADING_DAYS_YEAR) * 100.0
        dd = _max_drawdown_arr(full_arr)
        tail_12m = full_arr[-TRADING_DAYS_YEAR:]
        ret_12m: float | None = None
        if tail_12m.size >= 2:
            ret_12m = round((float(np.prod(1.0 + tail_12m)) - 1.0) * 100.0, 1)

        beta: float | None = None
        if has_bench:
            pair_df = pivoted.select([asset.ticker, BENCHMARK_TICKER]).drop_nulls()
            if pair_df.height >= 20:
                beta = _compute_beta_arrays(
                    pair_df[asset.ticker].to_numpy(),
                    pair_df[BENCHMARK_TICKER].to_numpy(),
                )
        asset_risks.append(
            AssetRisk(
                ticker=asset.ticker,
                weight_pct=round(weights[asset.ticker] * 100.0, 1),
                annual_vol_pct=round(vol, 1),
                max_drawdown_pct=dd,
                return_12m_pct=ret_12m,
                beta_ibov=beta,
                risk_contribution_pct=rc_share_by_ticker.get(asset.ticker, 0.0),
                class_name=class_map.get(asset.asset_class_id, "Sem classe"),
            )
        )

    # Agregado %RC por classe (inclui RF e ativos sem histórico com %RC = 0)
    class_weights: dict[str, float] = {}
    class_rc: dict[str, float] = {}
    for asset in assets:
        if asset.value <= 0:
            continue
        cname = class_map.get(asset.asset_class_id, "Sem classe")
        w_pct = (asset.value / total_value * 100.0) if total_value > 0 else 0.0
        class_weights[cname] = class_weights.get(cname, 0.0) + w_pct
        class_rc.setdefault(cname, 0.0)
    for idx, asset_obj in enumerate(available):
        cname = class_map.get(asset_obj.asset_class_id, "Sem classe")
        class_rc[cname] = class_rc.get(cname, 0.0) + float(rc_share_arr[idx])

    class_risk_contributions = sorted(
        (
            ClassRiskContribution(
                class_name=cname,
                weight_pct=round(w_pct, 1),
                risk_contribution_pct=round(class_rc.get(cname, 0.0), 1),
                delta_pp=round(class_rc.get(cname, 0.0) - w_pct, 1),
            )
            for cname, w_pct in class_weights.items()
        ),
        key=lambda item: (
            -item.risk_contribution_pct,
            -item.weight_pct,
            item.class_name,
        ),
    )

    port_std = float(np.std(port_arr, ddof=1)) * math.sqrt(TRADING_DAYS_YEAR)
    port_vol = round(port_std * 100.0, 1)
    weighted_avg_vol = round(weighted_vol_sum, 1)
    div_benefit = round(max(0.0, weighted_avg_vol - port_vol), 1)
    port_dd = _max_drawdown_arr(port_arr)

    port_beta: float | None = None
    if has_bench:
        port_df = pl.DataFrame(
            {"date": aligned_pl["date"], "port": port_arr.tolist()}
        ).join(
            pivoted.select(["date", BENCHMARK_TICKER]).drop_nulls(),
            on="date",
            how="inner",
        )
        if port_df.height >= 20:
            port_beta = _compute_beta_arrays(
                port_df["port"].to_numpy(),
                port_df[BENCHMARK_TICKER].to_numpy(),
            )

    # VaR 95% para 30 dias (21 pregões) via bootstrap
    scenarios = _bootstrap_scenarios(port_arr, total_value)
    rng = np.random.default_rng(seed=99)
    sim_30d = np.prod(1.0 + rng.choice(port_arr, size=(1000, 21)), axis=1)
    var_pct = round(min(0.0, (float(np.percentile(sim_30d, 5)) - 1.0) * 100.0), 1)
    var_brl = round(abs(var_pct) / 100.0 * total_value, 2)

    # Análise completa de correlação sobre todos os ativos RV com histórico válido
    all_rv_tickers = [r.ticker for r in asset_risks]
    corr_analysis = _analyze_correlations(aligned_pl, all_rv_tickers, weights)

    cdi_vec = (
        np.asarray(rf_series, dtype=float)
        if rf_source == "bcb_sgs_12_cdi"
        else np.full(
            int(port_arr.size),
            (1.105 ** (1.0 / TRADING_DAYS_YEAR)) - 1.0,
            dtype=float,
        )
    )
    sharpe_attribution, sharpe_scenarios = _compute_sharpe_diagnosis(
        session=session,
        available=available,
        avail_tickers=avail_tickers,
        class_map=class_map,
        weights=weights,
        rf_weight=rf_weight,
        rv_mat=rv_mat,
        w_vec=w_vec,
        port_arr=port_arr,
        cdi_vec=cdi_vec,
        rc_share_by_ticker=rc_share_by_ticker,
    )

    return RiskReport(
        has_history=True,
        total_value=total_value,
        days_analyzed=int(port_arr.size),
        portfolio_vol_pct=port_vol,
        weighted_avg_vol_pct=weighted_avg_vol,
        diversification_benefit_pct=div_benefit,
        portfolio_max_drawdown_pct=port_dd,
        var_95_30d_pct=var_pct,
        var_95_30d_brl=var_brl,
        portfolio_beta=port_beta,
        asset_risks=asset_risks,
        corr_tickers=corr_analysis.top_tickers,
        corr_matrix=corr_analysis.corr_matrix,
        high_corr_pairs=corr_analysis.high_corr_pairs,
        low_corr_pairs=corr_analysis.low_corr_pairs,
        scenarios=scenarios,
        goals=goals,
        excluded_tickers=excluded_tickers,
        avg_pairwise_corr=corr_analysis.avg_pairwise_corr,
        effective_bets=corr_analysis.effective_bets,
        correlation_clusters=corr_analysis.correlation_clusters,
        correlation_shields=corr_analysis.correlation_shields,
        correlation_insights=corr_analysis.correlation_insights,
        asset_avg_corr=corr_analysis.asset_avg_corr,
        class_risk_contributions=class_risk_contributions,
        concentration_alerts=concentration_alerts,
        pulverization_alerts=pulverization_alerts,
        sharpe_attribution=sharpe_attribution,
        sharpe_regularization_scenarios=sharpe_scenarios,
        rf_source=rf_source,
        window_start=window_start,
        window_end=window_end,
        shrinkage_applied=shrinkage_applied,
        var_horizon_trading_days=21,
        bootstrap_simulations=1000,
        bootstrap_seed=99,
    )


def _safe_sharpe_from_excess(excess: np.ndarray) -> float | None:
    if excess.size < 2:
        return None
    std_e = float(np.std(excess, ddof=1))
    if not math.isfinite(std_e) or std_e <= 1e-12:
        return None
    val = float(np.mean(excess)) / std_e * math.sqrt(TRADING_DAYS_YEAR)
    return val if math.isfinite(val) else None


def _safe_pair_corr(x: np.ndarray, y: np.ndarray) -> float:
    if x.size < 2 or y.size < 2:
        return 0.0
    std_x = float(np.std(x, ddof=1))
    std_y = float(np.std(y, ddof=1))
    if std_x <= 1e-12 or std_y <= 1e-12:
        return 1.0 if np.allclose(x, y) else 0.0
    corr = float(np.corrcoef(x, y)[0, 1])
    if not math.isfinite(corr):
        return 0.0
    return max(-1.0, min(1.0, corr))


def _build_asset_valuation_hints(
    session: Session,
    available: list[Asset],
    class_map: dict[int, str],
) -> tuple[dict[str, float], dict[str, float | None]]:
    asset_ids = [a.id for a in available if a.id is not None]
    funds: dict[int, AssetFundamentals] = {}
    if asset_ids:
        funds = {
            f.asset_id: f
            for f in session.exec(
                select(AssetFundamentals).where(
                    AssetFundamentals.asset_id.in_(asset_ids)  # type: ignore[attr-defined]
                )
            ).all()
        }
    tickers = [a.ticker.upper() for a in available]
    wl_map: dict[str, WatchlistAsset] = {}
    if tickers:
        wl_map = {
            w.ticker.upper(): w
            for w in session.exec(
                select(WatchlistAsset).where(
                    WatchlistAsset.ticker.in_(tickers)  # type: ignore[attr-defined]
                )
            ).all()
        }

    dy_map: dict[str, float] = {}
    mos_map: dict[str, float | None] = {}
    for asset in available:
        cname = class_map.get(asset.asset_class_id, "")
        fund = funds.get(asset.id) if asset.id is not None else None
        wl = wl_map.get(asset.ticker.upper())
        val_res = valuation.evaluate_asset(
            valuation.ValuationInput(
                ticker=asset.ticker,
                class_name=cname,
                current_price=asset.current_price,
                avg_price=asset.avg_price,
                quantity=asset.quantity,
                manual_ceiling=asset.price_ceiling,
                lpa=fund.lpa if fund else None,
                vpa=fund.vpa if fund else None,
                pl=fund.pl if fund else None,
                pvp=fund.pvp if fund else None,
                roe=fund.roe if fund else None,
                payout=fund.payout if fund else None,
                div_12m=fund.div_12m if fund else None,
                div_avg_5y=fund.div_avg_5y if fund else None,
                segment=asset.segment,
                drawdown_52w=wl.drawdown_52w if wl else None,
                debt_to_equity=wl.debt_to_equity if wl else None,
                profit_margin=wl.profit_margin if wl else None,
                asset_type=asset.asset_type.value if asset.asset_type else None,
            )
        )
        dy_map[asset.ticker] = val_res.dy_pct if val_res.dy_pct is not None else 0.0
        mos_map[asset.ticker] = val_res.margin_of_safety_pct
    return dy_map, mos_map


def _compute_sharpe_diagnosis(
    *,
    session: Session,
    available: list[Asset],
    avail_tickers: list[str],
    class_map: dict[int, str],
    weights: dict[str, float],
    rf_weight: float,
    rv_mat: np.ndarray,
    w_vec: np.ndarray,
    port_arr: np.ndarray,
    cdi_vec: np.ndarray,
    rc_share_by_ticker: dict[str, float],
) -> tuple[list[SharpeAttributionItem], list[SharpeRegularizationScenario]]:
    if port_arr.size < 2 or not avail_tickers:
        return [], []

    e_p = port_arr - cdi_vec
    sharpe_p = _safe_sharpe_from_excess(e_p)
    port_vol_full = (
        float(np.std(port_arr, ddof=1)) * math.sqrt(TRADING_DAYS_YEAR) * 100.0
    )
    tail_len = min(TRADING_DAYS_YEAR, int(port_arr.size))
    cdi_cum_tail = float(np.prod(1.0 + cdi_vec[-tail_len:]))
    cdi_ann_pct = (
        ((cdi_cum_tail ** (TRADING_DAYS_YEAR / tail_len)) - 1.0) * 100.0
        if tail_len > 0 and cdi_cum_tail > 0
        else 10.5
    )

    class_by_ticker = {
        a.ticker: class_map.get(a.asset_class_id, "Sem classe") for a in available
    }
    dy_map, mos_map = _build_asset_valuation_hints(session, available, class_map)

    attributions: list[SharpeAttributionItem] = []
    stats_by_ticker: dict[str, tuple[float | None, float, str]] = {}

    for idx, ticker in enumerate(avail_tickers):
        r_i = rv_mat[:, idx]
        e_i = r_i - cdi_vec
        sharpe_i = _safe_sharpe_from_excess(e_i)
        vol_i = round(
            float(np.std(r_i, ddof=1)) * math.sqrt(TRADING_DAYS_YEAR) * 100.0, 1
        )
        excess_12m = round(
            (float(np.prod(1.0 + r_i[-tail_len:])) - cdi_cum_tail) * 100.0, 2
        )
        corr_p = round(_safe_pair_corr(r_i, port_arr), 3)
        w_pct = round(weights[ticker] * 100.0, 1)
        rc_pct = rc_share_by_ticker.get(ticker, 0.0)

        if excess_12m < 0.0 and (rc_pct >= w_pct or rc_pct >= 10.0):
            role = "detrator"
        elif corr_p <= 0.10 or (
            sharpe_p is not None
            and sharpe_i is not None
            and sharpe_i > max(0.0, sharpe_p)
        ):
            role = "amortecedor"
        else:
            role = "neutro"

        attributions.append(
            SharpeAttributionItem(
                ticker=ticker,
                class_name=class_by_ticker.get(ticker, "Sem classe"),
                weight_pct=w_pct,
                excess_return_12m_pct=excess_12m,
                annual_vol_pct=vol_i,
                sharpe_i=round(sharpe_i, 4) if sharpe_i is not None else None,
                rc_pct=rc_pct,
                corr_with_portfolio=corr_p,
                role=role,
            )
        )
        stats_by_ticker[ticker] = (sharpe_i, corr_p, role)

    attributions.sort(
        key=lambda item: (
            item.excess_return_12m_pct,
            -item.rc_pct,
            item.ticker,
        )
    )

    dy_before = (
        sum(float(w_vec[i]) * dy_map.get(tk, 0.0) for i, tk in enumerate(avail_tickers))
        + rf_weight * cdi_ann_pct
    )

    delta = SHARPE_REG_DELTA
    inv_norm = 1.0 / (1.0 + delta)

    def _simulate_mix(
        target_name: str,
        target_type: str,
        alloc_vec: np.ndarray,
        rf_add: float,
        mos: float | None,
        markowitz_improves: bool,
        hindsight: str | None,
        force_zero_sharpe: bool = False,
    ) -> SharpeRegularizationScenario:
        new_w = (w_vec + alloc_vec) * inv_norm
        new_rf_w = (rf_weight + rf_add) * inv_norm
        new_port = rv_mat @ new_w + new_rf_w * cdi_vec
        new_vol = float(np.std(new_port, ddof=1)) * math.sqrt(TRADING_DAYS_YEAR) * 100.0
        delta_vol_pp = round(new_vol - port_vol_full, 2)

        if force_zero_sharpe:
            delta_sharpe = 0.0
        else:
            new_sharpe = _safe_sharpe_from_excess(new_port - cdi_vec)
            if new_sharpe is not None and sharpe_p is not None:
                delta_sharpe = round(new_sharpe - sharpe_p, 4)
            else:
                delta_sharpe = 0.0

        dy_after = (
            sum(
                float(new_w[k]) * dy_map.get(tk, 0.0)
                for k, tk in enumerate(avail_tickers)
            )
            + new_rf_w * cdi_ann_pct
        )
        delta_dy_pp = round(dy_after - dy_before, 2)

        pros: list[str] = []
        cons: list[str] = []
        if force_zero_sharpe:
            pros.append(
                f"Reduz volatilidade em {_fmt_pt(abs(delta_vol_pp), 2)} p.p. "
                "e drawdown esperado em R$."
            )
            cons.append("Neutro no Sharpe (delta_sharpe = 0,0) por acompanhar o CDI.")
        else:
            if delta_sharpe > 0:
                pros.append(
                    f"Eleva o Sharpe estimado em +{_fmt_pt(delta_sharpe, 3)} "
                    "via novo aporte."
                )
            elif delta_sharpe < 0:
                cons.append(
                    f"Comprime o Sharpe estimado em {_fmt_pt(delta_sharpe, 3)}."
                )
            if markowitz_improves:
                pros.append("Atende a condição marginal de Markowitz (S_i > r*S_p).")
            else:
                cons.append("Não supera o limiar marginal de Markowitz (r*S_p).")
            if delta_vol_pp < 0:
                pros.append(
                    f"Reduz a volatilidade em {_fmt_pt(abs(delta_vol_pp), 2)} p.p."
                )
            elif delta_vol_pp > 0:
                cons.append(
                    "Eleva a volatilidade da carteira em "
                    f"+{_fmt_pt(delta_vol_pp, 2)} p.p."
                )
            if mos is not None and mos >= 0:
                pros.append(f"Margem de segurança positiva (+{_fmt_pt(mos, 1)}%).")
            elif mos is not None and mos < 0:
                cons.append(f"Preço atual acima do teto ({_fmt_pt(mos, 1)}%).")

        return SharpeRegularizationScenario(
            target=target_name,
            target_type=target_type,
            delta_sharpe=delta_sharpe,
            delta_vol_pp=delta_vol_pp,
            delta_dy_pp=delta_dy_pp,
            margin_of_safety_pct=mos,
            markowitz_improves=markowitz_improves,
            pros=pros,
            cons=cons,
            hindsight_warning=hindsight,
        )

    candidates: list[SharpeRegularizationScenario] = []
    for idx, ticker in enumerate(avail_tickers):
        sharpe_i, corr_p, role = stats_by_ticker[ticker]
        alloc = np.zeros(len(avail_tickers), dtype=float)
        alloc[idx] = delta
        mos = mos_map.get(ticker)
        markowitz_ok = bool(
            sharpe_i is not None
            and sharpe_p is not None
            and sharpe_i > corr_p * sharpe_p
        )
        hindsight: str | None = None
        if role == "detrator" and mos is not None and mos >= 15.0:
            hindsight = (
                f"{ticker} está descontado ({_fmt_pt(mos, 1)}% de margem): "
                "evite vender ativo barato no fundo (viés de retrospectiva); "
                "prefira diluir o peso via novos aportes."
            )
        candidates.append(
            _simulate_mix(
                target_name=ticker,
                target_type="asset",
                alloc_vec=alloc,
                rf_add=0.0,
                mos=mos,
                markowitz_improves=markowitz_ok,
                hindsight=hindsight,
            )
        )

    ext_indices = [
        idx
        for idx, tk in enumerate(avail_tickers)
        if any(
            kw in class_by_ticker.get(tk, "").lower()
            for kw in ("exterior", "internacional", "global")
        )
    ]
    if ext_indices:
        ext_w_sum = sum(float(w_vec[idx]) for idx in ext_indices)
        ext_alloc = np.zeros(len(avail_tickers), dtype=float)
        for idx in ext_indices:
            share = (
                float(w_vec[idx]) / ext_w_sum
                if ext_w_sum > 0
                else 1.0 / len(ext_indices)
            )
            ext_alloc[idx] = delta * share
        ext_ret = rv_mat @ (ext_alloc / delta)
        ext_sharpe = _safe_sharpe_from_excess(ext_ret - cdi_vec)
        ext_corr = _safe_pair_corr(ext_ret, port_arr)
        ext_mos_vals = [
            (
                float(ext_alloc[idx]),
                mos_map[avail_tickers[idx]],
            )
            for idx in ext_indices
            if mos_map.get(avail_tickers[idx]) is not None
        ]
        ext_mos: float | None = None
        if ext_mos_vals:
            w_m = sum(w for w, _ in ext_mos_vals)
            ext_mos = (
                round(sum(w * (m or 0.0) for w, m in ext_mos_vals) / w_m, 1)
                if w_m > 0
                else None
            )
        ext_markowitz = bool(
            ext_sharpe is not None
            and sharpe_p is not None
            and ext_sharpe > ext_corr * sharpe_p
        )
        candidates.append(
            _simulate_mix(
                target_name="Exterior",
                target_type="exterior",
                alloc_vec=ext_alloc,
                rf_add=0.0,
                mos=ext_mos,
                markowitz_improves=ext_markowitz,
                hindsight=None,
            )
        )

    candidates.sort(key=lambda sc: (-sc.delta_sharpe, sc.delta_vol_pp, sc.target))
    selected = candidates[:5]
    rf_scenario = _simulate_mix(
        target_name="Renda Fixa (CDI)",
        target_type="rf_cdi",
        alloc_vec=np.zeros(len(avail_tickers), dtype=float),
        rf_add=delta,
        mos=None,
        markowitz_improves=False,
        hindsight=None,
        force_zero_sharpe=True,
    )
    selected.append(rf_scenario)
    selected.sort(key=lambda sc: (-sc.delta_sharpe, sc.delta_vol_pp, sc.target))
    return attributions, selected


def _fmt_pt(val: float, digits: int = 2) -> str:
    return f"{val:.{digits}f}".replace(".", ",")


def _build_correlation_insights(
    all_tickers: list[str],
    avg_corr: float | None,
    effective_bets: float | None,
    clusters: list[dict[str, object]],
    shields: list[dict[str, object]],
) -> list[dict[str, str]]:
    if len(all_tickers) < 2 or avg_corr is None or effective_bets is None:
        return []

    n_assets = len(all_tickers)
    n_eff_str = _fmt_pt(effective_bets, 1)
    rho_str = _fmt_pt(avg_corr, 2)

    if clusters:
        top_cluster = clusters[0]
        c_pair = f"{top_cluster['ticker_a']} × {top_cluster['ticker_b']}"
        c_corr = _fmt_pt(float(str(top_cluster["corr"])), 2)
        c_wt = _fmt_pt(float(str(top_cluster["combined_weight_pct"])), 1)
        conc_title = (
            "Risco duplicado detectado"
            if top_cluster["severity"] == "duplicado"
            else "Concentração fatorial identificada"
        )
        conc_summary = (
            f"Sua RV tem {n_assets} ativos, mas apenas {n_eff_str} apostas "
            f"independentes efetivas (correlação média {rho_str}). Maior "
            f"sobreposição: {c_pair} (r = {c_corr}; {c_wt}% da carteira)."
        )
    else:
        conc_title = "Baixa sobreposição entre ativos"
        conc_summary = (
            f"Sua RV tem {n_assets} ativos equivalentes a {n_eff_str} apostas "
            f"independentes efetivas (correlação média {rho_str}), sem pares "
            f"com correlação acima de 0,45."
        )

    if shields:
        top_shield = shields[0]
        s_ticker = str(top_shield["ticker"])
        s_corr = _fmt_pt(float(str(top_shield["corr"])), 2)
        s_wt = _fmt_pt(float(str(top_shield["weight_pct"])), 1)
        escudo_title = f"Amortecedor de risco: {s_ticker}"
        escudo_summary = (
            f"{s_ticker} apresenta correlação de {s_corr} frente à carteira "
            f"(peso de {s_wt}%), ajudando a suavizar quedas sincronizadas."
        )
    else:
        escudo_title = "Carteira sem amortecedor forte (r <= 0,10)"
        escudo_summary = (
            f"Nenhum ativo RV atual opera com correlação média <= 0,10 frente "
            f"aos demais (média ponderada em {rho_str})."
        )

    if clusters and shields:
        top_cluster = clusters[0]
        top_shield = shields[0]
        acao_title = "Priorize aportes fora do cluster principal"
        acao_summary = (
            f"Direcione novos aportes para ativos descorrelacionados como "
            f"{top_shield['ticker']} ou novas teses fora de "
            f"{top_cluster['ticker_a']}/{top_cluster['ticker_b']} para elevar "
            f"suas {n_eff_str} apostas efetivas."
        )
    elif clusters:
        top_cluster = clusters[0]
        acao_title = "Amplie descorrelação nos próximos aportes"
        acao_summary = (
            f"Evite concentrar novos aportes em "
            f"{top_cluster['ticker_a']}/{top_cluster['ticker_b']} e avalie "
            f"classes ou setores pouco correlacionados no Screener."
        )
    else:
        acao_title = "Mantenha disciplina de diversificação"
        acao_summary = (
            f"Com {n_eff_str} apostas efetivas em {n_assets} ativos RV, siga "
            f"as bandas de rebalanceamento e preserve os ativos amortecedores."
        )

    return [
        {"type": "concentracao", "title": conc_title, "summary": conc_summary},
        {"type": "escudo", "title": escudo_title, "summary": escudo_summary},
        {"type": "acao", "title": acao_title, "summary": acao_summary},
    ]


def _analyze_correlations(
    aligned_pl: pl.DataFrame,
    all_tickers: list[str],
    portfolio_weights: dict[str, float],
) -> _CorrelationAnalysis:
    if not all_tickers:
        return _CorrelationAnalysis([], [], [], [], None, None, [], [], [], {})

    mat = aligned_pl.select(all_tickers).to_numpy()
    if len(all_tickers) == 1:
        full_arr = np.array([[1.0]], dtype=float)
    else:
        with np.errstate(divide="ignore", invalid="ignore"):
            raw_corr = np.corrcoef(mat, rowvar=False)
        full_arr = np.nan_to_num(raw_corr, nan=0.0, posinf=0.0, neginf=0.0)

    top_tickers = all_tickers[:10]
    top_n = len(top_tickers)
    corr_matrix = [
        [round(float(full_arr[i, j]), 2) for j in range(top_n)] for i in range(top_n)
    ]

    rv_weight_sum = sum(portfolio_weights.get(t, 0.0) for t in all_tickers)
    if rv_weight_sum > 0:
        rv_w = {t: portfolio_weights.get(t, 0.0) / rv_weight_sum for t in all_tickers}
    else:
        equal = 1.0 / len(all_tickers)
        rv_w = {t: equal for t in all_tickers}

    pairs: list[CorrelationPair] = []
    clusters: list[dict[str, object]] = []
    low_corr_pair_shields: list[dict[str, object]] = []

    num_rho = 0.0
    den_rho = 0.0
    denom_neff = sum(rv_w[t] ** 2 for t in all_tickers)

    for i, t_a in enumerate(all_tickers):
        for j in range(i + 1, len(all_tickers)):
            t_b = all_tickers[j]
            raw_r = float(full_arr[i, j])
            if not math.isfinite(raw_r):
                raw_r = 0.0
            r_clamped = max(-1.0, min(1.0, raw_r))
            r_round = round(r_clamped, 2)
            pairs.append(CorrelationPair(t_a, t_b, r_round))

            wi_wj = rv_w[t_a] * rv_w[t_b]
            num_rho += wi_wj * r_clamped
            den_rho += wi_wj
            denom_neff += 2.0 * wi_wj * max(0.0, r_clamped)

            combined_wt = round(
                (portfolio_weights.get(t_a, 0.0) + portfolio_weights.get(t_b, 0.0))
                * 100.0,
                1,
            )
            if r_clamped >= 0.45:
                is_dup = r_clamped >= 0.70
                clusters.append(
                    {
                        "ticker_a": t_a,
                        "ticker_b": t_b,
                        "corr": r_round,
                        "severity": "duplicado" if is_dup else "cluster",
                        "label": (
                            "Risco duplicado" if is_dup else "Cluster setorial/fatorial"
                        ),
                        "combined_weight_pct": combined_wt,
                    }
                )
            elif r_clamped <= 0.10:
                low_corr_pair_shields.append(
                    {
                        "kind": "pair",
                        "ticker": f"{t_a} × {t_b}",
                        "ticker_a": t_a,
                        "ticker_b": t_b,
                        "corr": r_round,
                        "weight_pct": combined_wt,
                        "label": "Amortecedor de risco",
                    }
                )

    avg_pairwise_corr: float | None = (
        round(num_rho / den_rho, 3) if den_rho > 0 and len(all_tickers) >= 2 else None
    )
    effective_bets: float | None = (
        round(1.0 / denom_neff, 2) if denom_neff > 0 else None
    )

    asset_avg_corr: dict[str, float] = {}
    asset_shields: list[dict[str, object]] = []
    if len(all_tickers) >= 2:
        for i, t_i in enumerate(all_tickers):
            w_num = 0.0
            w_den = 0.0
            for j, t_j in enumerate(all_tickers):
                if i == j:
                    continue
                raw_r = float(full_arr[i, j])
                if not math.isfinite(raw_r):
                    raw_r = 0.0
                r_clamped = max(-1.0, min(1.0, raw_r))
                w_num += rv_w[t_j] * r_clamped
                w_den += rv_w[t_j]
            if w_den > 0:
                avg_i = round(w_num / w_den, 3)
                asset_avg_corr[t_i] = avg_i
                if avg_i <= 0.10:
                    asset_shields.append(
                        {
                            "kind": "asset",
                            "ticker": t_i,
                            "corr": round(avg_i, 2),
                            "weight_pct": round(
                                portfolio_weights.get(t_i, 0.0) * 100.0, 1
                            ),
                            "label": "Amortecedor de risco",
                        }
                    )

    pairs_desc = sorted(pairs, key=lambda p: -p.corr)
    high_corr = [p for p in pairs_desc if p.corr >= 0.45][:5]
    low_corr = sorted(pairs, key=lambda p: p.corr)[:4]
    clusters.sort(key=lambda item: -float(str(item["corr"])))
    asset_shields.sort(key=lambda item: float(str(item["corr"])))
    low_corr_pair_shields.sort(key=lambda item: float(str(item["corr"])))
    shields = asset_shields if asset_shields else low_corr_pair_shields[:5]

    insights = _build_correlation_insights(
        all_tickers, avg_pairwise_corr, effective_bets, clusters, shields
    )

    return _CorrelationAnalysis(
        top_tickers=top_tickers,
        corr_matrix=corr_matrix,
        high_corr_pairs=high_corr,
        low_corr_pairs=low_corr,
        avg_pairwise_corr=avg_pairwise_corr,
        effective_bets=effective_bets,
        correlation_clusters=clusters,
        correlation_shields=shields,
        correlation_insights=insights,
        asset_avg_corr=asset_avg_corr,
    )


def compute_asset_avg_correlations(session: Session) -> dict[str, float]:
    """Calcula de forma leve a correlação média ponderada de cada ativo RV.

    Usada pelo motor de aporte para identificar ativos que descorrelacionam a
    carteira sem executar simulações bootstrap completas. Possui cache em
    memória invalidado automaticamente por assinatura de ``Asset`` e ``PricePoint``.

    Args:
        session: Sessão ativa do banco de dados.

    Returns:
        Mapa ``ticker -> correlacao_media_ponderada`` (vazio se histórico
        insuficiente ou menos de 2 ativos RV com série comum).
    """
    assets = list(session.exec(select(Asset)).all())
    variable = [a for a in assets if not a.divisible and a.value > 0]
    if len(variable) < 2:
        return {}

    pp_stats = session.exec(
        select(func.count(col(PricePoint.id)), func.max(col(PricePoint.ref_date)))
    ).one()
    cache_key: tuple[object, ...] = (
        tuple(
            sorted(
                (a.id, a.ticker, round(a.quantity, 6), round(a.current_price, 4))
                for a in variable
            )
        ),
        int(pp_stats[0] or 0),
        pp_stats[1],
    )
    with _RISK_CACHE_LOCK:
        cached = _AVG_CORR_CACHE.get(cache_key)
    if cached is not None:
        return dict(cached)

    result = _compute_asset_avg_correlations(session, variable)
    with _RISK_CACHE_LOCK:
        if len(_AVG_CORR_CACHE) >= _RISK_CACHE_MAX_ENTRIES:
            _AVG_CORR_CACHE.clear()
        _AVG_CORR_CACHE[cache_key] = dict(result)
    return result


def _compute_asset_avg_correlations(
    session: Session,
    variable: list[Asset],
) -> dict[str, float]:

    tickers = [a.ticker for a in variable]
    points = list(
        session.exec(
            select(PricePoint).where(
                PricePoint.ticker.in_(tickers)  # type: ignore[attr-defined]
            )
        ).all()
    )
    if not points:
        return {}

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
    available = [a for a in variable if a.ticker in wide.columns]
    if len(available) < 2:
        return {}

    avail_tickers = [a.ticker for a in available]
    ret_exprs = [pl.col(t).pct_change().alias(t) for t in avail_tickers]
    ret_df = wide.select(ret_exprs).drop_nulls()
    if ret_df.height < 15:
        return {}

    valid_mask = pl.all_horizontal(
        [pl.col(t).abs() <= MAX_ABS_DAILY_RETURN for t in avail_tickers]
    )
    clean_df = ret_df.filter(valid_mask)
    if clean_df.height < 15:
        return {}

    mat = clean_df.to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        corr_mat = np.corrcoef(mat, rowvar=False)
    corr_mat = np.nan_to_num(corr_mat, nan=0.0, posinf=0.0, neginf=0.0)

    total_rv = sum(a.value for a in available)
    if total_rv <= 0:
        return {}
    rv_w = {a.ticker: a.value / total_rv for a in available}

    result: dict[str, float] = {}
    for i, t_i in enumerate(avail_tickers):
        w_num = 0.0
        w_den = 0.0
        for j, t_j in enumerate(avail_tickers):
            if i == j:
                continue
            r_val = max(-1.0, min(1.0, float(corr_mat[i, j])))
            w_num += rv_w[t_j] * r_val
            w_den += rv_w[t_j]
        if w_den > 0:
            result[t_i] = round(w_num / w_den, 3)
    return result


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


def _align_cdi_for_dates(
    target_dates: list[date],
    cdi_rates: list[tuple[date, float]],
) -> list[float]:
    if not target_dates or not cdi_rates:
        return []
    cdi_map = dict(cdi_rates)
    mean_rate = sum(r for _, r in cdi_rates) / len(cdi_rates)
    sorted_days = [d for d, _ in cdi_rates]

    aligned: list[float] = []
    idx = 0
    last_seen: float | None = None
    for ref in target_dates:
        if ref in cdi_map:
            rate = cdi_map[ref]
            last_seen = rate
            aligned.append(rate)
            continue
        while idx < len(sorted_days) and sorted_days[idx] <= ref:
            last_seen = cdi_map[sorted_days[idx]]
            idx += 1
        aligned.append(last_seen if last_seen is not None else mean_rate)
    return aligned


def compute_portfolio_daily_series(
    session: Session,
) -> tuple[list[float], list[float]]:
    """Retorna séries diárias alinhadas da carteira e do CDI real (``^CDI``).

    Usa os retornos das cotas em ``PortfolioSnapshot`` quando houver ao menos
    20 pontos válidos; caso contrário, usa proxy ponderado de RV + RF com
    ``^CDI`` em ``PricePoint`` (ou taxa constante na parcela RF se ``^CDI``
    ainda não estiver em cache). Possui cache em memória invalidado pela
    assinatura de ``Asset``, ``PortfolioSnapshot`` e ``PricePoint``.

    Args:
        session: Sessão ativa do banco de dados.

    Returns:
        Tupla ``(retornos_carteira, retornos_cdi)``. ``retornos_cdi`` vem vazia
        quando ``^CDI`` não possui histórico suficiente no banco.
    """
    assets = list(session.exec(select(Asset)).all())
    snap_stats = session.exec(
        select(
            func.count(col(PortfolioSnapshot.id)),
            func.max(col(PortfolioSnapshot.ref_date)),
            func.coalesce(func.sum(col(PortfolioSnapshot.quota_value)), 0.0),
        )
    ).one()
    pp_stats = session.exec(
        select(func.count(col(PricePoint.id)), func.max(col(PricePoint.ref_date)))
    ).one()
    cache_key: tuple[object, ...] = (
        tuple(
            sorted(
                (
                    a.id,
                    a.divisible,
                    round(a.quantity, 6),
                    round(a.current_price, 4),
                    round(a.balance, 2),
                )
                for a in assets
            )
        ),
        int(snap_stats[0] or 0),
        snap_stats[1],
        round(float(snap_stats[2] or 0.0), 6),
        int(pp_stats[0] or 0),
        pp_stats[1],
    )
    with _RISK_CACHE_LOCK:
        cached = _DAILY_SERIES_CACHE.get(cache_key)
    if cached is not None:
        return list(cached[0]), list(cached[1])

    result = _compute_portfolio_daily_series(session, assets)
    with _RISK_CACHE_LOCK:
        if len(_DAILY_SERIES_CACHE) >= _RISK_CACHE_MAX_ENTRIES:
            _DAILY_SERIES_CACHE.clear()
        _DAILY_SERIES_CACHE[cache_key] = (list(result[0]), list(result[1]))
    return result


def _compute_portfolio_daily_series(
    session: Session,
    assets: list[Asset],
) -> tuple[list[float], list[float]]:
    cdi_rates = benchmarks.load_cached_daily_rates(session, benchmarks.CDI_TICKER)

    snapshots = list(
        session.exec(
            select(PortfolioSnapshot)
            .where(PortfolioSnapshot.quota_value > 0)
            .order_by(col(PortfolioSnapshot.ref_date))
        ).all()
    )
    if len(snapshots) >= 21:
        snap_dates: list[date] = []
        snap_returns: list[float] = []
        for prev_s, cur_s in zip(snapshots, snapshots[1:], strict=False):
            if prev_s.quota_value <= 0:
                continue
            ret = cur_s.quota_value / prev_s.quota_value - 1.0
            if math.isfinite(ret) and abs(ret) <= MAX_ABS_DAILY_RETURN:
                snap_dates.append(cur_s.ref_date)
                snap_returns.append(ret)
        if len(snap_returns) >= 20:
            return snap_returns, _align_cdi_for_dates(snap_dates, cdi_rates)

    variable = [a for a in assets if not a.divisible and a.value > 0]
    rf_value = sum(a.value for a in assets if a.divisible and a.value > 0)

    if not variable:
        if rf_value > 0 and len(cdi_rates) >= 2:
            rates = [r for _, r in cdi_rates]
            return rates, list(rates)
        return [], []

    tickers = [a.ticker for a in variable]
    points = list(
        session.exec(
            select(PricePoint).where(
                PricePoint.ticker.in_(tickers)  # type: ignore[attr-defined]
            )
        ).all()
    )
    if not points:
        return [], []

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
    available = [a for a in variable if a.ticker in wide.columns]
    if not available:
        return [], []

    avail_tickers = [a.ticker for a in available]
    ret_exprs = [pl.col(t).pct_change().alias(t) for t in avail_tickers]
    returns_df = wide.select(["ref_date", *ret_exprs]).drop_nulls()
    if returns_df.height < 2:
        return [], []

    valid_mask = pl.all_horizontal(
        [pl.col(t).abs() <= MAX_ABS_DAILY_RETURN for t in avail_tickers]
    )
    clean_df = returns_df.filter(valid_mask)
    if clean_df.height < 2:
        return [], []

    analyzed_value = sum(a.value for a in available) + rf_value
    if analyzed_value <= 0:
        return [], []
    rv_weights = {a.ticker: a.value / analyzed_value for a in available}
    rf_weight = rf_value / analyzed_value

    weighted_expr = pl.sum_horizontal(
        [pl.col(t) * rv_weights[t] for t in avail_tickers]
    )
    rv_part = [
        float(v)
        for v in clean_df.select(weighted_expr.alias("rv_ret"))["rv_ret"].to_list()
    ]
    dates_list: list[date] = [d for d in clean_df["ref_date"].to_list()]
    rf_series = _align_cdi_for_dates(dates_list, cdi_rates)

    if rf_series:
        port_returns = [
            rv + rf_weight * rf for rv, rf in zip(rv_part, rf_series, strict=True)
        ]
        return port_returns, rf_series

    fallback_daily_rf = (1.105 ** (1.0 / TRADING_DAYS_YEAR)) - 1.0
    port_returns = [rv + rf_weight * fallback_daily_rf for rv in rv_part]
    return port_returns, []


def _benchmark_period_return(
    points: list[tuple[date, float]],
    target_start: date,
) -> float | None:
    if len(points) < 2:
        return None
    end_close = points[-1][1]
    if end_close <= 0:
        return None
    base_close: float | None = None
    for ref_date, close_val in points:
        if ref_date <= target_start and close_val > 0:
            base_close = close_val
        elif ref_date > target_start:
            break
    if base_close is None:
        for ref_date, close_val in points[:-1]:
            if ref_date >= target_start and close_val > 0:
                base_close = close_val
                break
    if base_close is None or base_close <= 0:
        return None
    return round((end_close / base_close - 1.0) * 100.0, 2)


def compute_benchmarks_report(
    session: Session,
    start_date: date | None = None,
) -> dict[str, dict[str, float | int | str | None]]:
    """Calcula retornos acumulados (12m e desde o início) de CDI, IPCA, IBOV e IFIX.

    Args:
        session: Sessão ativa do banco de dados.
        start_date: Data inicial opcional da carteira para cálculo ``since_start``.

    Returns:
        Dicionário indexado por ``CDI``, ``IPCA``, ``IBOV`` e ``IFIX``.
    """
    mapping = (
        ("CDI", benchmarks.CDI_TICKER),
        ("IPCA", benchmarks.IPCA_TICKER),
        ("IBOV", BENCHMARK_TICKER),
        ("IFIX", benchmarks.IFIX_TICKER),
    )
    tickers = [tkr for _, tkr in mapping]
    rows = list(
        session.exec(
            select(PricePoint)
            .where(PricePoint.ticker.in_(tickers))  # type: ignore[attr-defined]
            .order_by(col(PricePoint.ref_date))
        ).all()
    )
    by_ticker: dict[str, list[tuple[date, float]]] = {tkr: [] for tkr in tickers}
    for pt in rows:
        if pt.close > 0 and math.isfinite(pt.close):
            by_ticker[pt.ticker].append((pt.ref_date, float(pt.close)))

    report: dict[str, dict[str, float | int | str | None]] = {}
    for label, tkr in mapping:
        pts = by_ticker[tkr]
        if len(pts) < 2:
            report[label] = {
                "ticker": tkr,
                "return_12m_pct": None,
                "return_since_start_pct": None,
                "last_date": pts[-1][0].isoformat() if pts else None,
                "points_count": len(pts),
            }
            continue

        last_day = pts[-1][0]
        ret_12m = _benchmark_period_return(pts, last_day - timedelta(days=365))
        ret_since = (
            _benchmark_period_return(pts, start_date)
            if start_date is not None
            else None
        )
        report[label] = {
            "ticker": tkr,
            "return_12m_pct": ret_12m,
            "return_since_start_pct": ret_since,
            "last_date": last_day.isoformat(),
            "points_count": len(pts),
        }
    return report
