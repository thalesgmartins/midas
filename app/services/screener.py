"""Screener de oportunidades B3, pontuação qualitativa e Watchlist."""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlmodel import Session, select

from app.database.models import Asset, WatchlistAsset
from app.services.b3_catalog import fetch_b3_liquid_universe, is_etf_item
from app.services.fundamentals import fetch_cvm_fii_vpa_map, fetch_many_snapshots
from app.services.valuation import (
    ValuationInput,
    ValuationResult,
    classify_asset_class,
    detect_value_trap_flags,
    evaluate_asset,
    fii_target_yield_for_segment,
    is_financial_segment,
)

logger = logging.getLogger(__name__)

# Universo inicial de ativos líquidos da B3 (Ações BESST/blue-chips + FIIs IFIX)
# Formato: (ticker, class_name, segment, is_perennial)
DEFAULT_UNIVERSE: list[tuple[str, str, str, bool]] = [
    # Bancos (BESST)
    ("BBAS3", "Ações", "Bancos", True),
    ("ITUB4", "Ações", "Bancos", True),
    ("ITSA4", "Ações", "Bancos", True),
    ("SANB11", "Ações", "Bancos", True),
    ("ABCB4", "Ações", "Bancos", True),
    # Energia (BESST)
    ("TAEE11", "Ações", "Energia", True),
    ("EGIE3", "Ações", "Energia", True),
    ("ISAE4", "Ações", "Energia", True),
    ("CPFE3", "Ações", "Energia", True),
    ("CMIG4", "Ações", "Energia", True),
    ("AURE3", "Ações", "Energia", True),
    # Saneamento (BESST)
    ("SAPR11", "Ações", "Saneamento", True),
    ("CSMG3", "Ações", "Saneamento", True),
    ("SBSP3", "Ações", "Saneamento", True),
    # Seguros (BESST)
    ("BBSE3", "Ações", "Seguros", True),
    ("CXSE3", "Ações", "Seguros", True),
    ("PSSA3", "Ações", "Seguros", True),
    ("WIZC3", "Ações", "Seguros", True),
    # Telecom (BESST)
    ("VIVT3", "Ações", "Telecom", True),
    ("TIMS3", "Ações", "Telecom", True),
    # Outros setores relevantes (Commodities / Indústria / Financeiro)
    ("VALE3", "Ações", "Mineração", False),
    ("PETR4", "Ações", "Petróleo", False),
    ("WEGE3", "Ações", "Indústria", False),
    ("KLBN11", "Ações", "Papel e Celulose", False),
    ("B3SA3", "Ações", "Serviços Financeiros", False),
    # FIIs Tijolo & Papel líquidos (IFIX)
    ("HGLG11", "FIIs", "Tijolo · Logística", False),
    ("BTLG11", "FIIs", "Tijolo · Logística", False),
    ("LVBI11", "FIIs", "Tijolo · Logística", False),
    ("XPML11", "FIIs", "Tijolo · Shopping", False),
    ("VISC11", "FIIs", "Tijolo · Shopping", False),
    ("HGRU11", "FIIs", "Tijolo · Renda Urbana", False),
    ("GARE11", "FIIs", "Tijolo · Híbrido", False),
    ("PVBI11", "FIIs", "Tijolo · Lajes", False),
    ("KNCR11", "FIIs", "Papel · High Grade", False),
    ("KNIP11", "FIIs", "Papel · IPCA", False),
    ("MXRF11", "FIIs", "Papel · Híbrido", False),
    ("CPTS11", "FIIs", "Papel", False),
]

BESST_SECTORS = ("Bancos", "Energia", "Saneamento", "Seguros", "Telecom")


@dataclass
class ScreenerItem:
    """Linha avaliada do Screener com valuation, risco e score qualitativo."""

    record: WatchlistAsset
    valuation: ValuationResult
    score: int
    in_portfolio: bool
    flags: list[str]
    sub_class: str = ""
    score_breakdown: list[str] = field(default_factory=list)


@dataclass
class ScreenerReport:
    """Visão filtrada do Screener com métricas de cobertura."""

    items: list[ScreenerItem]
    segments: list[str]
    opportunity_count: int
    watchlist_count: int
    covered_besst: list[str]
    missing_besst: list[str]
    last_updated_at: datetime | None


def ensure_default_universe(session: Session) -> int:
    """Popula o universo inicial de candidatos caso a tabela esteja vazia.

    Args:
        session: Sessão ativa do banco de dados.
    Returns:
        Resultado da operação.
    """
    existing = {w.ticker for w in session.exec(select(WatchlistAsset)).all()}
    if existing:
        return 0
    created = 0
    for ticker, class_name, segment, is_perennial in DEFAULT_UNIVERSE:
        session.add(
            WatchlistAsset(
                ticker=ticker,
                class_name=class_name,
                segment=segment,
                is_perennial=is_perennial,
            )
        )
        created += 1
    session.commit()
    return created


def _is_financial(segment: str) -> bool:
    return is_financial_segment(segment)


def risk_flags(record: WatchlistAsset, val: ValuationResult) -> list[str]:
    """Detecta sinais clássicos de armadilha de valor (value trap).

    Args:
        record: Dados brutos do ativo candidato.
        val: Resultado do valuation multi-método.

    Returns:
        Lista de alertas curtos (vazia se o ativo estiver saudável).
    """
    return detect_value_trap_flags(
        kind=classify_asset_class(record.class_name),
        pvp=val.pvp,
        pl=val.pl,
        dy_pct=val.dy_pct,
        payout=record.payout,
        div_12m=record.div_12m,
        div_avg_5y=record.div_avg_5y,
        drawdown_52w=record.drawdown_52w,
        debt_to_equity=record.debt_to_equity,
        profit_margin=record.profit_margin,
        is_financial=_is_financial(record.segment),
    )


def _resolve_sub_class(record: WatchlistAsset) -> str:
    kind = classify_asset_class(record.class_name)
    if kind == "fii":
        if fii_target_yield_for_segment(record.segment) > 0.11:
            return "FII Papel"
        return "FII Tijolo"
    if kind == "stock":
        seg = record.segment.lower()
        if "segur" in seg or "corretor" in seg:
            return "Seguradora"
        if "banco" in seg or "holding" in seg or "financeir" in seg:
            return "Banco"
        return "Ação"
    return record.class_name or "Outro"


def score_candidate_with_breakdown(
    record: WatchlistAsset,
    val: ValuationResult,
) -> tuple[int, list[str]]:
    """Calcula score (0–100) e decomposição auditável de cada critério.

    Args:
        record: Dados brutos do ativo candidato.
        val: Resultado do motor de valuation multi-método.

    Returns:
        Tupla ``(score_0_100, breakdown)`` com os pontos e regras aplicadas.
    """
    score = 0
    breakdown: list[str] = []

    margin = val.margin_of_safety_pct
    if margin is not None:
        if margin >= 25.0:
            score += 30
            breakdown.append("Margem >= 25% (+30)")
        elif margin >= 10.0:
            score += 22
            breakdown.append("Margem >= 10% (+22)")
        elif margin >= 0.0:
            score += 12
            breakdown.append("Margem >= 0% (+12)")
        elif margin >= -10.0:
            score += 4
            breakdown.append("Margem >= -10% (+4)")

    if record.drawdown_52w is not None:
        if record.drawdown_52w <= -45.0:
            score -= 25
            breakdown.append(f"Queda 52s {record.drawdown_52w:.0f}% (-25)")
        elif record.drawdown_52w <= -30.0:
            score -= 15
            breakdown.append(f"Queda 52s {record.drawdown_52w:.0f}% (-15)")

    kind = classify_asset_class(record.class_name)
    if kind == "fii":
        if val.pvp is not None and val.pvp > 0:
            if 0.70 <= val.pvp <= 0.95:
                score += 25
                breakdown.append(f"P/VP {val.pvp:.2f} ótimo (+25)")
            elif val.pvp <= 1.02:
                score += 15
                breakdown.append(f"P/VP {val.pvp:.2f} justo (+15)")
            elif val.pvp < 0.65:
                score -= 10
                breakdown.append(f"P/VP {val.pvp:.2f} extremo (-10)")
        if val.dy_pct is not None:
            target = val.fii_target_yield_pct or 10.0
            if val.dy_pct > 18.0:
                score -= 15
                breakdown.append(f"DY {val.dy_pct:.1f}% > 18% (-15)")
            elif (target - 1.5) <= val.dy_pct <= (target + 4.0):
                score += 25
                breakdown.append(f"DY na faixa alvo {target:.1f}% (+25)")
            elif (target - 3.0) <= val.dy_pct < (target - 1.5):
                score += 15
                breakdown.append(f"DY próximo do alvo {target:.1f}% (+15)")
        if record.div_avg_5y and record.div_avg_5y > 0:
            score += 15
            breakdown.append("Histórico proventos 5a (+15)")
        if (
            record.div_12m is not None
            and record.div_avg_5y is not None
            and record.div_avg_5y > 0
            and record.div_12m < 0.85 * record.div_avg_5y
        ):
            score -= 10
            breakdown.append("Corte de proventos > 15% (-10)")
    else:
        if val.roe_pct is not None:
            if val.roe_pct >= 15.0:
                score += 18
                breakdown.append(f"ROE {val.roe_pct:.1f}% >= 15% (+18)")
            elif val.roe_pct >= 10.0:
                score += 10
                breakdown.append(f"ROE {val.roe_pct:.1f}% >= 10% (+10)")
            elif val.roe_pct > 0:
                score += 4
                breakdown.append(f"ROE {val.roe_pct:.1f}% positivo (+4)")

        if record.profit_margin is not None:
            if record.profit_margin >= 0.12:
                score += 12
                breakdown.append("Margem líq. >= 12% (+12)")
            elif record.profit_margin >= 0.07:
                score += 6
                breakdown.append("Margem líq. >= 7% (+6)")
            elif record.profit_margin < 0.05:
                score -= 12
                breakdown.append("Margem líq. < 5% (-12)")

        if _is_financial(record.segment):
            if val.roe_pct is not None:
                if val.roe_pct >= 18.0:
                    score += 10
                    breakdown.append("Financeira ROE >= 18% (+10)")
                elif val.roe_pct >= 14.0:
                    score += 6
                    breakdown.append("Financeira ROE >= 14% (+6)")
        elif record.debt_to_equity is not None:
            if record.debt_to_equity <= 80.0:
                score += 10
                breakdown.append("Dívida/PL <= 80% (+10)")
            elif record.debt_to_equity > 150.0:
                score -= 15
                breakdown.append("Alavancagem D/PL > 150% (-15)")

        if val.pl is not None and val.pl > 0:
            if 3.0 <= val.pl <= 10.0:
                score += 12
                breakdown.append(f"P/L {val.pl:.1f} atrativo (+12)")
            elif 10.0 < val.pl <= 15.0:
                score += 6
                breakdown.append(f"P/L {val.pl:.1f} moderado (+6)")
            elif val.pl < 3.0:
                score -= 10
                breakdown.append(f"P/L {val.pl:.1f} distorcido (-10)")

        pegy_metric = val.pegy if val.pegy is not None else val.peg
        if pegy_metric is not None and pegy_metric > 0:
            label_p = "PEGY" if val.pegy is not None else "PEG"
            if pegy_metric <= 0.8:
                score += 10
                breakdown.append(f"{label_p} {pegy_metric:.2f} <= 0,8 (+10)")
            elif pegy_metric <= 1.2:
                score += 6
                breakdown.append(f"{label_p} {pegy_metric:.2f} <= 1,2 (+6)")
            elif pegy_metric > 2.5:
                score -= 4
                breakdown.append(f"{label_p} {pegy_metric:.2f} > 2,5 (-4)")

        if val.dy_pct is not None:
            if 6.0 <= val.dy_pct <= 16.0:
                score += 10
                breakdown.append(f"DY {val.dy_pct:.1f}% saudável (+10)")
            elif val.dy_pct > 18.0:
                score -= 10
                breakdown.append(f"DY {val.dy_pct:.1f}% > 18% (-10)")

        if record.payout is not None and record.payout > 1.0:
            score -= 10
            breakdown.append("Payout > 100% (-10)")

        if record.div_avg_5y and record.div_avg_5y > 0:
            score += 5
            breakdown.append("Histórico proventos 5a (+5)")
        if record.is_perennial:
            score += 5
            breakdown.append("Setor perene BESST (+5)")

    score = max(0, min(100, score))
    active_flags = val.risk_flags if val.risk_flags else tuple(risk_flags(record, val))
    if len(active_flags) >= 2 and score > 45:
        score = 45
        breakdown.append("Teto anti-value-trap (>= 2 alertas -> máx 45)")
    return score, breakdown


def score_candidate(record: WatchlistAsset, val: ValuationResult) -> int:
    """Calcula um score objetivo (0 a 100) com filtros anti-armadilha de valor.

    Args:
        record: Dados brutos do ativo candidato.
        val: Resultado do motor de valuation multi-método.

    Returns:
        Pontuação inteira de 0 a 100.
    """
    score, _ = score_candidate_with_breakdown(record, val)
    return score


def sync_b3_universe(session: Session) -> int:
    """Sincroniza novos ativos líquidos listados na B3 (via brapi.dev) no Screener.

    Mantém os segmentos curados dos ativos já existentes.

    Args:
        session: Sessão do banco.

    Returns:
        Quantidade de novos ativos adicionados.
    """
    ensure_default_universe(session)
    existing = {w.ticker.upper() for w in session.exec(select(WatchlistAsset)).all()}
    catalog = fetch_b3_liquid_universe()
    added = 0
    for ticker, class_name, segment, is_perennial in catalog:
        if ticker in existing:
            continue
        session.add(
            WatchlistAsset(
                ticker=ticker,
                class_name=class_name,
                segment=segment,
                is_perennial=is_perennial,
            )
        )
        existing.add(ticker)
        added += 1
    if added:
        session.commit()
    return added


def update_screener_data(
    session: Session,
    only_watchlist: bool = False,
    on_progress: Callable[[int, int], None] | None = None,
) -> tuple[int, list[str]]:
    """Atualiza cotações, fundamentos e dividendos dos ativos do Screener em paralelo.

    Args:
        session: Sessão do banco.
        only_watchlist: Se True, atualiza apenas os ativos favoritados na Watchlist.
        on_progress: Callback opcional ``(concluidos, total)``.

    Returns:
        Quantidade de ativos atualizados e lista de tickers que falharam.
    """
    ensure_default_universe(session)
    stmt = select(WatchlistAsset)
    if only_watchlist:
        stmt = stmt.where(WatchlistAsset.in_watchlist.is_(True))  # type: ignore[attr-defined]
    records = list(session.exec(stmt).all())
    if not records:
        return 0, []

    snapshots, failed = fetch_many_snapshots(
        [r.ticker for r in records], on_progress=on_progress
    )
    fii_missing_vpa = {
        rec.ticker.upper()
        for rec in records
        if classify_asset_class(rec.class_name) == "fii"
        and (
            (snap := snapshots.get(rec.ticker)) is not None
            and (snap.vpa is None or snap.vpa <= 0)
        )
    }
    cvm_vpa_map = fetch_cvm_fii_vpa_map() if fii_missing_vpa else {}
    portfolio_segments = {
        a.ticker.upper(): a.segment.strip()
        for a in session.exec(select(Asset)).all()
        if a.segment and a.segment.strip()
    }

    now = datetime.now(UTC)
    updated = 0

    for rec in records:
        tkr_upper = rec.ticker.upper()
        portfolio_seg = portfolio_segments.get(tkr_upper)
        seg_changed = False
        if portfolio_seg and rec.segment != portfolio_seg:
            rec.segment = portfolio_seg
            seg_changed = True
        snap = snapshots.get(rec.ticker)
        if snap is None:
            if seg_changed:
                session.add(rec)
            continue
        if snap.price is not None:
            rec.current_price = snap.price
        effective_vpa = snap.vpa
        effective_pvp = snap.pvp
        if (effective_vpa is None or effective_vpa <= 0) and tkr_upper in cvm_vpa_map:
            cvm_vpa = cvm_vpa_map[tkr_upper]
            if cvm_vpa > 0:
                effective_vpa = cvm_vpa
                if rec.current_price and rec.current_price > 0:
                    effective_pvp = round(rec.current_price / cvm_vpa, 4)

        rec.lpa = snap.lpa
        rec.vpa = effective_vpa
        rec.pl = snap.pl
        rec.pvp = effective_pvp
        rec.roe = snap.roe
        rec.payout = snap.payout
        rec.div_12m = snap.div_12m
        rec.div_avg_5y = snap.div_avg_5y
        rec.profit_margin = snap.profit_margin
        rec.debt_to_equity = snap.debt_to_equity
        rec.drawdown_52w = snap.drawdown_52w
        rec.updated_at = now
        session.add(rec)
        updated += 1

    session.commit()
    return updated, failed


def add_candidate(
    session: Session,
    ticker: str,
    class_name: str,
    segment: str = "",
    in_watchlist: bool = True,
) -> WatchlistAsset:
    """Adiciona ou atualiza um ticker personalizado no Screener/Watchlist.

    Args:
        session: Sessão ativa do banco de dados.
        ticker: Código de negociação do ativo na B3.
        class_name: Nome da classe do ativo.
        segment: Segmento ou setor do ativo.
        in_watchlist: Parâmetro ``in_watchlist``.
    Returns:
        Resultado da operação.
    """
    clean = ticker.strip().upper()
    existing = session.exec(
        select(WatchlistAsset).where(WatchlistAsset.ticker == clean)
    ).first()
    if existing is not None:
        existing.in_watchlist = existing.in_watchlist or in_watchlist
        if segment.strip():
            existing.segment = segment.strip()
        session.add(existing)
        session.commit()
        session.refresh(existing)
        return existing

    seg = segment.strip()
    is_perennial = any(b.lower() in seg.lower() for b in BESST_SECTORS)
    rec = WatchlistAsset(
        ticker=clean,
        class_name=class_name,
        segment=seg,
        is_perennial=is_perennial,
        in_watchlist=in_watchlist,
    )
    session.add(rec)
    session.commit()
    session.refresh(rec)
    return rec


def toggle_watchlist(session: Session, candidate_id: int) -> WatchlistAsset | None:
    """Alterna o destaque de um ativo na Watchlist pessoal.

    Args:
        session: Sessão ativa do banco de dados.
        candidate_id: Identificador único do candidato no screener.
    Returns:
        Resultado da operação.
    """
    rec = session.get(WatchlistAsset, candidate_id)
    if rec is None:
        return None
    rec.in_watchlist = not rec.in_watchlist
    session.add(rec)
    session.commit()
    session.refresh(rec)
    return rec


def screener_report(
    session: Session,
    class_filter: str = "todos",
    scope: str = "todos",
    segment_filter: str = "",
) -> ScreenerReport:
    """Gera o ranking filtrado do Screener com cobertura dos setores BESST.

    Args:
        session: Sessão ativa do banco de dados.
        class_filter: Filtro de classe de ativo.
        scope: Escopo de filtragem.
        segment_filter: Filtro de segmento.
    Returns:
        Resultado da operação.
    """
    ensure_default_universe(session)
    records = [
        rec
        for rec in session.exec(select(WatchlistAsset)).all()
        if not (
            classify_asset_class(rec.class_name) == "fii"
            and not rec.in_watchlist
            and is_etf_item(rec.ticker, rec.segment)
        )
    ]
    portfolio_assets = list(session.exec(select(Asset)).all())
    owned_tickers = {a.ticker.upper() for a in portfolio_assets}
    portfolio_segments = {
        a.ticker.upper(): a.segment.strip()
        for a in portfolio_assets
        if a.segment and a.segment.strip()
    }
    owned_segments = " ".join(a.segment.lower() for a in portfolio_assets)

    covered_besst = [s for s in BESST_SECTORS if s.lower() in owned_segments]
    missing_besst = [s for s in BESST_SECTORS if s not in covered_besst]

    all_items: list[ScreenerItem] = []
    synced_any = False
    for rec in records:
        portfolio_seg = portfolio_segments.get(rec.ticker.upper())
        if portfolio_seg and rec.segment != portfolio_seg:
            rec.segment = portfolio_seg
            session.add(rec)
            synced_any = True
        val = evaluate_asset(
            ValuationInput(
                ticker=rec.ticker,
                class_name=rec.class_name,
                current_price=rec.current_price or 0.0,
                lpa=rec.lpa,
                vpa=rec.vpa,
                pl=rec.pl,
                pvp=rec.pvp,
                roe=rec.roe,
                payout=rec.payout,
                div_12m=rec.div_12m,
                div_avg_5y=rec.div_avg_5y,
                segment=rec.segment,
                drawdown_52w=rec.drawdown_52w,
                debt_to_equity=rec.debt_to_equity,
                profit_margin=rec.profit_margin,
            )
        )
        score_val, breakdown = score_candidate_with_breakdown(rec, val)
        all_items.append(
            ScreenerItem(
                record=rec,
                valuation=val,
                score=score_val,
                in_portfolio=rec.ticker.upper() in owned_tickers,
                flags=list(val.risk_flags),
                sub_class=_resolve_sub_class(rec),
                score_breakdown=breakdown,
            )
        )
    if synced_any:
        session.commit()

    opportunities = [
        item
        for item in all_items
        if not item.in_portfolio
        and not item.flags
        and (item.valuation.margin_of_safety_pct or -1) >= 0
    ]
    watchlist_count = sum(1 for item in all_items if item.record.in_watchlist)
    segments = sorted(
        {item.record.segment for item in all_items if item.record.segment}
    )
    timestamps = [r.updated_at for r in records if r.updated_at is not None]

    filtered = all_items
    if class_filter in ("Ações", "FIIs"):
        filtered = [i for i in filtered if i.record.class_name == class_filter]
    if scope == "qualidade":
        filtered = [i for i in filtered if not i.flags]
    elif scope == "watchlist":
        filtered = [i for i in filtered if i.record.in_watchlist]
    elif scope == "fora":
        filtered = [i for i in filtered if not i.in_portfolio]
    elif scope == "besst":
        filtered = [i for i in filtered if i.record.is_perennial]
    if segment_filter:
        filtered = [i for i in filtered if i.record.segment == segment_filter]

    filtered.sort(
        key=lambda i: (
            -i.score,
            -(i.valuation.margin_of_safety_pct or -9999.0),
            i.record.ticker,
        )
    )
    return ScreenerReport(
        items=filtered,
        segments=segments,
        opportunity_count=len(opportunities),
        watchlist_count=watchlist_count,
        covered_besst=covered_besst,
        missing_besst=missing_besst,
        last_updated_at=max(timestamps) if timestamps else None,
    )
