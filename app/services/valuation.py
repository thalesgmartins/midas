"""Motor de valuation multi-método (Graham, Bazin/Barsi, Lynch/PEG e FIIs)."""

import math
import re
import statistics
import unicodedata
from dataclasses import dataclass
from typing import Literal

BAZIN_MIN_YIELD = 0.06  # 6% a.a. (Bazin / Barsi)
FII_TARGET_YIELD = 0.10  # 10% a.a. (tijolo / padrão conservador)
FII_PAPEL_TARGET_YIELD = 0.125  # 12,5% a.a. (papel / CRI / Fiagro / recebíveis)
LYNCH_MAX_GROWTH_PCT = 20.0  # teto de g_eff no modelo Lynch/PEGY
LYNCH_MAX_DY_PCT = 12.0  # teto de DY somado ao crescimento em PEGY

_FII_PAPEL_TERMS = ("papel", "cri", "fiagro", "receb", "multi")
_ASSET_LIGHT_TERMS = ("segur", "corretor")
_FINANCIAL_SEGMENTS = ("bancos", "seguros", "holding", "financeiro")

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


def infer_asset_type(
    ticker: str,
    divisible: bool = False,
    class_name: str = "",
) -> str:
    """Infere o tipo fiscal/valuation do ativo a partir de ticker, classe e liquidez.

    Garante que ETFs terminados em ``11`` (ex.: ``LFTB11`` em Renda Fixa ou
    ``WRLD11`` em Exterior) sejam classificados como ``"etf"`` e não como FII.

    Args:
        ticker: Código de negociação ou identificador do ativo.
        divisible: ``True`` para títulos divisíveis de Renda Fixa.
        class_name: Nome opcional da classe patrimonial associada.

    Returns:
        Valor string compatível com ``AssetType`` (``"acao"``, ``"fii"``,
        ``"etf"``, ``"bdr"``, ``"rf_titulo"``, ``"fundo"`` ou ``"cripto"``).
    """
    from app.services import b3_catalog

    if divisible:
        return "rf_titulo"
    clean_ticker = ticker.strip().upper()
    norm_cls = _normalize_class_text(class_name)
    if clean_ticker in b3_catalog.KNOWN_ETF_TICKERS or "etf" in norm_cls:
        return "etf"
    if clean_ticker.endswith(("34", "35")) or "bdr" in norm_cls:
        return "bdr"
    if clean_ticker.endswith("11") or any(
        tok in norm_cls for tok in ("fii", "fundo imob", "fundos imob", "fiagro")
    ):
        return "fii"
    if "cripto" in norm_cls or "crypto" in norm_cls:
        return "cripto"
    if "renda fixa" in norm_cls:
        return "rf_titulo"
    if "fundo" in norm_cls:
        return "fundo"
    return "acao"


def classify_asset_class(class_name: str, asset_type: str | None = None) -> AssetKind:
    """Classifica o ativo em ``stock``, ``fii`` ou ``other``.

    Quando ``asset_type`` (``acao``, ``fii``, ``etf``, ``bdr``, ``rf_titulo``,
    ``fundo``, ``cripto``) é informado, ele governa o motor de valuation
    independentemente do nome da classe/sub-meta (ex.: ``LFTB11`` em
    Renda Fixa ou ``WRLD11`` em Exterior sempre retornam ``"other"``).

    Args:
        class_name: Nome da classe cadastrada (fallback legado).
        asset_type: Veículo explícito ``AssetType`` opcional do ativo.

    Returns:
        Categoria normalizada: ``"stock"``, ``"fii"`` ou ``"other"``.
    """
    if asset_type:
        norm_type = asset_type.strip().lower()
        if norm_type in ("acao", "bdr"):
            return "stock"
        if norm_type == "fii":
            return "fii"
        if norm_type in ("etf", "rf_titulo", "fundo", "cripto"):
            return "other"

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
    segment: str = ""
    drawdown_52w: float | None = None
    debt_to_equity: float | None = None
    profit_margin: float | None = None
    asset_type: str | None = None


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
    fii_target_yield_pct: float | None = None
    growth_pct: float | None = None
    peg: float | None = None
    pegy: float | None = None
    pvp: float | None = None
    pl: float | None = None
    roe_pct: float | None = None
    lpa: float | None = None
    vpa: float | None = None
    div_avg_5y: float | None = None
    payout: float | None = None
    consensus_ceiling: float | None = None
    effective_ceiling: float | None = None
    using_manual_ceiling: bool = False
    margin_of_safety_pct: float | None = None
    status: str = "sem_dados"  # barato | justo | caro | alerta | sem_dados
    risk_flags: tuple[str, ...] = ()
    dy_pct: float | None = None
    yoc_pct: float | None = None
    div_12m: float | None = None
    est_monthly_income: float = 0.0
    est_annual_income: float = 0.0
    bazin_div_source: str | None = None
    bazin_div_brl: float | None = None
    graham_excluded_reason: str | None = None
    methods_used: tuple[str, ...] = ()

    @property
    def audit(self) -> dict[str, object]:
        """Memória de auditoria do valuation (dividendo Bazin, exclusões e métodos).

        Returns:
            Dicionário serializável com a trilha de decisão dos modelos.
        """
        return {
            "bazin_div_source": self.bazin_div_source,
            "bazin_div_brl": self.bazin_div_brl,
            "graham_excluded_reason": self.graham_excluded_reason,
            "methods_used": list(self.methods_used),
        }


def _conservative_dividend_with_source(
    div_12m: float | None,
    div_avg_5y: float | None,
) -> tuple[float | None, str | None]:
    """Usa o menor valor positivo entre 12m e média 5a e informa a origem."""
    has_12m = div_12m is not None and div_12m > 0
    has_5y = div_avg_5y is not None and div_avg_5y > 0
    if has_12m and has_5y:
        assert div_12m is not None and div_avg_5y is not None
        if div_12m <= div_avg_5y:
            return div_12m, "div_12m"
        return div_avg_5y, "div_avg_5y"
    if has_12m:
        return div_12m, "div_12m"
    if has_5y:
        return div_avg_5y, "div_avg_5y"
    return None, None


def _conservative_dividend(
    div_12m: float | None,
    div_avg_5y: float | None,
) -> float | None:
    """Usa o menor valor positivo entre 12m e média 5a."""
    div, _ = _conservative_dividend_with_source(div_12m, div_avg_5y)
    return div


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


def is_financial_segment(segment: str) -> bool:
    """Indica se o segmento pertence ao setor financeiro (bancos/seguros/holding).

    Args:
        segment: Texto do segmento do ativo.

    Returns:
        ``True`` para ativos financeiros onde Dívida/PL não se aplica.
    """
    low = _normalize_class_text(segment)
    return any(term in low for term in _FINANCIAL_SEGMENTS)


def fii_target_yield_for_segment(segment: str) -> float:
    """Define o yield alvo anual do FII conforme subclasse (Tijolo vs Papel).

    Args:
        segment: Descrição do segmento do FII.

    Returns:
        ``0.125`` (12,5%) para Papel/CRI/Fiagro/Recebíveis/Multi sem ``tijolo``;
        caso contrário ``0.10`` (10,0%).
    """
    seg_low = _normalize_class_text(segment)
    if "tijolo" not in seg_low and any(term in seg_low for term in _FII_PAPEL_TERMS):
        return FII_PAPEL_TARGET_YIELD
    return FII_TARGET_YIELD


def _is_asset_light(
    segment: str,
    roe: float | None,
    pvp: float | None,
) -> bool:
    seg_low = _normalize_class_text(segment)
    if any(term in seg_low for term in _ASSET_LIGHT_TERMS):
        return True
    return roe is not None and pvp is not None and roe >= 0.30 and pvp >= 3.5


def detect_value_trap_flags(
    kind: AssetKind,
    pvp: float | None = None,
    pl: float | None = None,
    dy_pct: float | None = None,
    payout: float | None = None,
    div_12m: float | None = None,
    div_avg_5y: float | None = None,
    drawdown_52w: float | None = None,
    debt_to_equity: float | None = None,
    profit_margin: float | None = None,
    is_financial: bool = False,
) -> list[str]:
    """Detecta sinais objetivos de armadilha de valor (value trap) por classe.

    Args:
        kind: Categoria normalizada (``"stock"``, ``"fii"`` ou ``"other"``).
        pvp: Preço / Valor Patrimonial.
        pl: Preço / Lucro.
        dy_pct: Dividend Yield 12m em percentual.
        payout: Payout decimal (ex.: ``1.15`` = 115%).
        div_12m: Proventos por ação/cota nos últimos 12 meses.
        div_avg_5y: Média anual de proventos até 5 anos.
        drawdown_52w: Queda desde a máxima de 52 semanas em % (negativo).
        debt_to_equity: Dívida / PL em percentual.
        profit_margin: Margem líquida decimal.
        is_financial: ``True`` para bancos/seguradoras/holdings (isenta D/PL).

    Returns:
        Lista de alertas curtos (vazia se o ativo não apresentar sinais).
    """
    flags: list[str] = []
    if (
        drawdown_52w is not None
        and math.isfinite(drawdown_52w)
        and drawdown_52w <= -30.0
    ):
        flags.append(f"Queda forte ({drawdown_52w:.0f}%)")

    if kind == "fii":
        if pvp is not None and math.isfinite(pvp) and pvp < 0.65:
            flags.append("Desconto extremo (revisar)")
        if dy_pct is not None and math.isfinite(dy_pct) and dy_pct > 18.0:
            flags.append("DY extremo (> 18%)")
        if (
            div_12m is not None
            and div_avg_5y is not None
            and math.isfinite(div_12m)
            and math.isfinite(div_avg_5y)
            and div_avg_5y > 0
            and div_12m < 0.85 * div_avg_5y
        ):
            flags.append("Queda de proventos (> 15% vs média 5a)")
        return flags

    if kind != "stock":
        return flags

    if (
        not is_financial
        and debt_to_equity is not None
        and math.isfinite(debt_to_equity)
        and debt_to_equity > 150.0
    ):
        flags.append("Alavancagem alta")
    if (
        profit_margin is not None
        and math.isfinite(profit_margin)
        and profit_margin < 0.05
    ):
        flags.append("Margem baixa")
    if (pl is not None and math.isfinite(pl) and 0 < pl < 3.0) or (
        dy_pct is not None and math.isfinite(dy_pct) and dy_pct > 18.0
    ):
        flags.append("Possível distorção")
    if payout is not None and math.isfinite(payout) and payout > 1.0:
        flags.append("Payout acima de 100%")
    return flags


def _lynch_metrics(
    lpa: float | None,
    pl: float | None,
    roe: float | None,
    payout: float | None,
    dy_pct: float | None = None,
) -> tuple[float | None, float | None, float | None, float | None]:
    """Calcula Growth sustentável, PEG, PEGY e preço justo Lynch (g_eff <= 20%)."""
    if roe is None or payout is None or roe <= 0 or payout < 0:
        return None, None, None, None
    if payout > 1.0:
        return 0.0, None, None, None
    growth_pct = max(0.0, roe * (1.0 - payout) * 100.0)
    dy_bonus = (
        min(dy_pct, LYNCH_MAX_DY_PCT) if dy_pct is not None and dy_pct > 0 else 0.0
    )
    g_eff = growth_pct + dy_bonus
    peg = (
        round(pl / growth_pct, 2)
        if pl is not None and pl > 0 and growth_pct > 0
        else None
    )
    pegy = round(pl / g_eff, 2) if pl is not None and pl > 0 and g_eff > 0 else None
    fair = (
        round(lpa * min(g_eff, LYNCH_MAX_GROWTH_PCT), 2)
        if lpa is not None and lpa > 0 and g_eff > 0
        else None
    )
    return round(growth_pct, 1), peg, pegy, fair


def _status_from_margin(
    margin: float | None,
    risk_flags: tuple[str, ...] = (),
) -> str:
    if margin is None:
        return "sem_dados"
    if margin < 0.0:
        return "caro"
    if len(risk_flags) >= 2:
        return "alerta"
    if margin >= 15.0:
        return "barato"
    return "justo"


def evaluate_asset(
    data: ValuationInput,
    bazin_yield: float = BAZIN_MIN_YIELD,
    fii_yield: float | None = None,
) -> ValuationResult:
    """Calcula todos os preços teto aplicáveis, consenso, margem e proventos.

    Args:
        data: Dados de mercado e fundamentos do ativo.
        bazin_yield: Yield mínimo anual para ações (padrão 6%).
        fii_yield: Yield alvo anual opcional para FIIs (quando omitido, define
            automaticamente 12,5% para Papel/CRI/Fiagro e 10% para Tijolo).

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
    drawdown_52w = _clean_float(data.drawdown_52w)
    debt_to_equity = _clean_float(data.debt_to_equity)
    profit_margin = _clean_float(data.profit_margin)

    if pl is None and lpa is not None and lpa > 0 and current_price > 0:
        pl = current_price / lpa
    if pvp is None and vpa is not None and vpa > 0 and current_price > 0:
        pvp = current_price / vpa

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

    kind = classify_asset_class(data.class_name, asset_type=data.asset_type)
    graham: float | None = None
    bazin: float | None = None
    lynch: float | None = None
    growth_pct: float | None = None
    peg: float | None = None
    pegy: float | None = None
    fii_pvp_fair: float | None = None
    fii_yield_ceiling: float | None = None
    fii_target_yield_pct: float | None = None
    bazin_div_brl, bazin_div_source = _conservative_dividend_with_source(
        div_12m, div_avg_5y
    )
    graham_excluded_reason: str | None = None
    methods_used_list: list[str] = []
    ceilings: list[float] = []

    if kind == "stock":
        graham = _graham_price(lpa, vpa)
        bazin = _bazin_price(div_12m, div_avg_5y, bazin_yield)
        growth_pct, peg, pegy, lynch = _lynch_metrics(lpa, pl, roe, payout, dy_pct)
        asset_light = _is_asset_light(data.segment, roe, pvp)
        if asset_light:
            graham_excluded_reason = "asset_light"
            stock_candidates: tuple[tuple[str, float | None], ...] = (
                ("bazin", bazin),
                ("lynch", lynch),
            )
        else:
            stock_candidates = (
                ("graham", graham),
                ("bazin", bazin),
                ("lynch", lynch),
            )
        for method_name, val_ceiling in stock_candidates:
            if val_ceiling is not None and val_ceiling > 0:
                ceilings.append(val_ceiling)
                methods_used_list.append(method_name)
    elif kind == "fii":
        if vpa is not None and vpa > 0:
            fii_pvp_fair = round(vpa, 2)
        elif pvp is not None and pvp > 0 and current_price > 0:
            fii_pvp_fair = round(current_price / pvp, 2)
        effective_fii_yield = (
            fii_yield
            if fii_yield is not None
            else fii_target_yield_for_segment(data.segment)
        )
        fii_target_yield_pct = round(effective_fii_yield * 100.0, 1)
        fii_yield_ceiling = _bazin_price(div_12m, div_avg_5y, effective_fii_yield)
        for method_name, val_ceiling in (
            ("fii_pvp", fii_pvp_fair),
            ("fii_yield", fii_yield_ceiling),
        ):
            if val_ceiling is not None and val_ceiling > 0:
                ceilings.append(val_ceiling)
                methods_used_list.append(method_name)
    else:
        bazin_div_brl = None
        bazin_div_source = None

    consensus = round(statistics.median(ceilings), 2) if ceilings else None
    using_manual = manual_ceiling is not None and manual_ceiling > 0
    effective = manual_ceiling if using_manual else consensus

    margin: float | None = None
    if effective is not None and current_price > 0:
        margin = round((effective / current_price - 1.0) * 100.0, 1)

    flags = tuple(
        detect_value_trap_flags(
            kind=kind,
            pvp=pvp,
            pl=pl,
            dy_pct=dy_pct,
            payout=payout,
            div_12m=div_12m,
            div_avg_5y=div_avg_5y,
            drawdown_52w=drawdown_52w,
            debt_to_equity=debt_to_equity,
            profit_margin=profit_margin,
            is_financial=is_financial_segment(data.segment),
        )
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
        fii_target_yield_pct=fii_target_yield_pct,
        growth_pct=growth_pct,
        peg=peg,
        pegy=pegy,
        pvp=round(pvp, 2) if pvp is not None else None,
        pl=round(pl, 2) if pl is not None else None,
        roe_pct=round(roe * 100.0, 1) if roe is not None else None,
        lpa=round(lpa, 4) if lpa is not None else None,
        vpa=round(vpa, 4) if vpa is not None else None,
        div_avg_5y=round(div_avg_5y, 4) if div_avg_5y is not None else None,
        payout=round(payout, 4) if payout is not None else None,
        consensus_ceiling=consensus,
        effective_ceiling=effective,
        using_manual_ceiling=using_manual,
        margin_of_safety_pct=margin,
        status=_status_from_margin(margin, flags),
        risk_flags=flags,
        dy_pct=dy_pct,
        yoc_pct=yoc_pct,
        div_12m=round(div_12m, 4) if div_12m is not None else None,
        est_monthly_income=round(est_annual / 12.0, 2),
        est_annual_income=est_annual,
        bazin_div_source=bazin_div_source,
        bazin_div_brl=round(bazin_div_brl, 4) if bazin_div_brl is not None else None,
        graham_excluded_reason=graham_excluded_reason,
        methods_used=tuple(methods_used_list),
    )
