"""Motor de valuation multi-método (Graham, Bazin/Barsi, Lynch/PEG e FIIs)."""

import math
import re
import statistics
import unicodedata
from dataclasses import dataclass
from typing import Literal

BAZIN_MIN_YIELD = 0.06  # 6% a.a. (Bazin / Barsi)
FII_TARGET_YIELD = 0.11  # 11% a.a. (referência conservadora para FIIs)
LYNCH_MAX_GROWTH_PCT = 25.0  # teto de crescimento para evitar distorções de ROE

AssetKind = Literal["stock", "fii", "other"]
_OTHER_TOKENS = frozenset({"etf", "etfs", "cripto", "crypto"})
_FII_TOKENS = frozenset({"fii", "fiis", "fiagro", "reit", "reits"})
_STOCK_TOKENS = frozenset(
    {
        "acao",
        "acoes",
        "stock",
        "stocks",
        "bdr",
        "bdrs",
        "equity",
        "equities",
    }
)


def _normalize_class_text(class_name: str) -> str:
    normalized = unicodedata.normalize("NFKD", class_name)
    folded = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    return folded.lower().strip()


def classify_asset_class(class_name: str) -> AssetKind:
    """Classifica o nome de classe de ativo em ``stock``, ``fii`` ou ``other``.

    Args:
        class_name: Nome da classe cadastrada (ex.: ``"Ações"``, ``"Fundo
            Imobiliário"``, ``"ETFs"``).

    Returns:
        Categoria normalizada: ``"stock"``, ``"fii"`` ou ``"other"``.
    """
    norm = _normalize_class_text(class_name)
    if not norm:
        return "other"

    tokens = set(re.findall(r"[a-z0-9]+", norm))
    if tokens & _OTHER_TOKENS or "renda fixa" in norm:
        return "other"

    if (
        norm.startswith("fii")
        or "fundo imob" in norm
        or "fundos imob" in norm
        or "fiagro" in norm
        or "fi-infra" in norm
        or "fi infra" in norm
        or bool(tokens & _FII_TOKENS)
    ):
        return "fii"

    if (
        norm == "ac"
        or norm.startswith("acao")
        or norm.startswith("acoes")
        or bool(tokens & _STOCK_TOKENS)
    ):
        return "stock"

    return "other"


def _clean_float(value: float | None) -> float | None:
    if value is None:
        return None
    return value if math.isfinite(value) else None


def _clean_required_float(value: float) -> float:
    return value if math.isfinite(value) else 0.0


@dataclass
class ValuationInput:
    """Dados de mercado e fundamentos para avaliar um ativo."""

    ticker: str
    class_name: str
    current_price: float
    avg_price: float = 0.0
    quantity: float = 0.0
    manual_ceiling: float | None = None
    lpa: float | None = None
    vpa: float | None = None
    pl: float | None = None
    pvp: float | None = None
    roe: float | None = None
    payout: float | None = None
    div_12m: float | None = None
    div_avg_5y: float | None = None


@dataclass
class ValuationResult:
    """Resultado consolidado de valuation e proventos de um ativo."""

    ticker: str
    class_name: str
    current_price: float
    graham: float | None = None
    bazin: float | None = None
    lynch: float | None = None
    fii_pvp_fair: float | None = None
    fii_yield_ceiling: float | None = None
    growth_pct: float | None = None
    peg: float | None = None
    pvp: float | None = None
    pl: float | None = None
    roe_pct: float | None = None
    consensus_ceiling: float | None = None
    effective_ceiling: float | None = None
    using_manual_ceiling: bool = False
    margin_of_safety_pct: float | None = None
    status: str = "sem_dados"  # barato | justo | caro | sem_dados
    dy_pct: float | None = None
    yoc_pct: float | None = None
    div_12m: float | None = None
    est_monthly_income: float = 0.0
    est_annual_income: float = 0.0


def _conservative_dividend(
    div_12m: float | None,
    div_avg_5y: float | None,
) -> float | None:
    """Usa o menor valor positivo entre 12m e média 5a."""
    candidates = [d for d in (div_12m, div_avg_5y) if d is not None and d > 0]
    return min(candidates) if candidates else None


def _graham_price(lpa: float | None, vpa: float | None) -> float | None:
    if lpa is None or vpa is None or lpa <= 0 or vpa <= 0:
        return None
    return round(math.sqrt(22.5 * lpa * vpa), 2)


def _bazin_price(
    div_12m: float | None,
    div_avg_5y: float | None,
    min_yield: float = BAZIN_MIN_YIELD,
) -> float | None:
    div = _conservative_dividend(div_12m, div_avg_5y)
    if div is None or not math.isfinite(min_yield) or min_yield <= 0:
        return None
    return round(div / min_yield, 2)


def _lynch_metrics(
    lpa: float | None, pl: float | None, roe: float | None, payout: float | None
) -> tuple[float | None, float | None, float | None]:
    """Calcula Growth sustentável, PEG e preço justo (PEG = 1)."""
    if roe is None or payout is None or roe <= 0 or payout < 0:
        return None, None, None
    if payout >= 1.0:
        return 0.0, None, None
    growth_pct = roe * (1.0 - payout) * 100.0
    if growth_pct <= 0:
        return 0.0, None, None
    peg = round(pl / growth_pct, 2) if pl is not None and pl > 0 else None
    fair = (
        round(lpa * min(growth_pct, LYNCH_MAX_GROWTH_PCT), 2)
        if lpa is not None and lpa > 0
        else None
    )
    return round(growth_pct, 1), peg, fair


def _status_from_margin(margin: float | None) -> str:
    if margin is None:
        return "sem_dados"
    if margin >= 15.0:
        return "barato"
    if margin >= 0.0:
        return "justo"
    return "caro"


def evaluate_asset(
    data: ValuationInput,
    bazin_yield: float = BAZIN_MIN_YIELD,
    fii_yield: float = FII_TARGET_YIELD,
) -> ValuationResult:
    """Calcula todos os preços teto aplicáveis, consenso, margem e proventos.

    Args:
        data: Dados de mercado e fundamentos do ativo.
        bazin_yield: Yield mínimo anual para ações (padrão 6%).
        fii_yield: Yield alvo anual para FIIs (padrão 11%).

    Returns:
        Resultado completo de valuation e dividendos.
    """
    current_price = _clean_required_float(data.current_price)
    avg_price = _clean_required_float(data.avg_price)
    quantity = max(0.0, _clean_required_float(data.quantity))
    manual_ceiling = _clean_float(data.manual_ceiling)
    lpa = _clean_float(data.lpa)
    vpa = _clean_float(data.vpa)
    pl = _clean_float(data.pl)
    pvp = _clean_float(data.pvp)
    roe = _clean_float(data.roe)
    payout = _clean_float(data.payout)
    div_12m = _clean_float(data.div_12m)
    div_avg_5y = _clean_float(data.div_avg_5y)

    if pl is None and lpa is not None and lpa > 0 and current_price > 0:
        pl = current_price / lpa
    if pvp is None and vpa is not None and vpa > 0 and current_price > 0:
        pvp = current_price / vpa

    kind = classify_asset_class(data.class_name)
    graham: float | None = None
    bazin: float | None = None
    lynch: float | None = None
    growth_pct: float | None = None
    peg: float | None = None
    fii_pvp_fair: float | None = None
    fii_yield_ceiling: float | None = None
    ceilings: list[float] = []

    if kind == "stock":
        graham = _graham_price(lpa, vpa)
        bazin = _bazin_price(div_12m, div_avg_5y, bazin_yield)
        growth_pct, peg, lynch = _lynch_metrics(lpa, pl, roe, payout)
        ceilings = [c for c in (graham, bazin, lynch) if c is not None and c > 0]
    elif kind == "fii":
        if vpa is not None and vpa > 0:
            fii_pvp_fair = round(vpa, 2)
        elif pvp is not None and pvp > 0 and current_price > 0:
            fii_pvp_fair = round(current_price / pvp, 2)
        fii_yield_ceiling = _bazin_price(div_12m, div_avg_5y, fii_yield)
        raw_ceilings = (fii_pvp_fair, fii_yield_ceiling)
        ceilings = [c for c in raw_ceilings if c is not None and c > 0]

    consensus = round(statistics.median(ceilings), 2) if ceilings else None
    using_manual = manual_ceiling is not None and manual_ceiling > 0
    effective = manual_ceiling if using_manual else consensus

    margin: float | None = None
    if effective is not None and current_price > 0:
        margin = round((effective / current_price - 1.0) * 100.0, 1)

    dy_pct = (
        round(div_12m / current_price * 100.0, 2)
        if div_12m is not None and div_12m > 0 and current_price > 0
        else None
    )
    yoc_pct = (
        round(div_12m / avg_price * 100.0, 2)
        if div_12m is not None and div_12m > 0 and avg_price > 0
        else None
    )
    safe_div_12m = div_12m if div_12m is not None and div_12m > 0 else 0.0
    est_annual = round(safe_div_12m * quantity, 2)

    return ValuationResult(
        ticker=data.ticker,
        class_name=data.class_name,
        current_price=current_price,
        graham=graham,
        bazin=bazin,
        lynch=lynch,
        fii_pvp_fair=fii_pvp_fair,
        fii_yield_ceiling=fii_yield_ceiling,
        growth_pct=growth_pct,
        peg=peg,
        pvp=round(pvp, 2) if pvp is not None else None,
        pl=round(pl, 2) if pl is not None else None,
        roe_pct=round(roe * 100.0, 1) if roe is not None else None,
        consensus_ceiling=consensus,
        effective_ceiling=effective,
        using_manual_ceiling=using_manual,
        margin_of_safety_pct=margin,
        status=_status_from_margin(margin),
        dy_pct=dy_pct,
        yoc_pct=yoc_pct,
        div_12m=round(div_12m, 4) if div_12m is not None else None,
        est_monthly_income=round(est_annual / 12.0, 2),
        est_annual_income=est_annual,
    )
