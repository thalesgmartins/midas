"""Geração determinística de contexto e briefing diário da carteira via IA."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import orjson
from sqlmodel import Session, col, select

from app.core import config
from app.database.models import DailyBriefing, MarketEvent
from app.services import ai_provider, analytics, ledger, metrics, portfolio

logger = logging.getLogger(__name__)
_BRT = ZoneInfo("America/Sao_Paulo")


def build_briefing_context(
    session: Session,
    *,
    ref_date: date | None = None,
) -> dict[str, object]:
    """Monta contexto 100% determinístico da carteira para alimentar o briefing IA.

    Args:
        session: Sessão ativa do banco de dados.
        ref_date: Data de referência do briefing (padrão: hoje em BRT).

    Returns:
        Dicionário serializável com snapshot, bandas, risco/Sharpe,
        oportunidades, posições encerradas e eventos recentes da CVM/FNet.
    """
    target_date = ref_date or datetime.now(_BRT).date()
    bundle = portfolio.dashboard_bundle(session)
    summary = bundle.summary
    val_summary = bundle.valuation

    classes_out = [
        {
            "name": g.asset_class.name,
            "pct": round(g.pct, 2),
            "target_pct": round(g.asset_class.target_pct, 2),
            "band_low": round(g.band_low, 2),
            "band_high": round(g.band_high, 2),
            "diff_pp": round(g.diff, 2),
            "state": g.state,
        }
        for g in summary.groups
        if g.state != "ok"
    ]

    all_val_rows = val_summary.stocks + val_summary.fiis + val_summary.others
    opps = [
        {
            "ticker": row.ticker,
            "current_price_brl": round(row.current_price, 2),
            "effective_ceiling_brl": round(row.effective_ceiling or 0.0, 2),
            "margin_of_safety_pct": round(row.margin_of_safety_pct or 0.0, 2),
            "dy_pct": round(row.dy_pct or 0.0, 2),
        }
        for row in all_val_rows
        if row.status == "barato"
    ][:6]

    risk_report = analytics.build_risk_report(session)
    port_rets, rf_series = analytics.compute_portfolio_daily_series(session)
    use_cdi = len(rf_series) == len(port_rets) and len(rf_series) >= 2
    sharpe_val = metrics.calculate_sharpe_ratio(
        port_rets,
        rf_daily_series=rf_series if use_cdi else None,
    ).value
    sortino_val = metrics.calculate_sortino_ratio(
        port_rets,
        rf_daily_series=rf_series if use_cdi else None,
    ).value
    detractors = [
        {
            "ticker": item.ticker,
            "weight_pct": item.weight_pct,
            "excess_return_12m_pct": item.excess_return_12m_pct,
            "rc_pct": item.rc_pct,
        }
        for item in risk_report.sharpe_attribution
        if item.role == "detrator"
    ][:5]
    buffers = [
        {
            "ticker": item.ticker,
            "weight_pct": item.weight_pct,
            "sharpe_i": item.sharpe_i,
            "corr_with_portfolio": item.corr_with_portfolio,
        }
        for item in risk_report.sharpe_attribution
        if item.role == "amortecedor"
    ][:5]

    closed_report = ledger.build_closed_positions_report(session)
    recent_closed = [
        {
            "ticker": item.ticker,
            "closed_at": item.closed_at.isoformat(),
            "total_return_brl": item.total_return_brl,
            "total_return_pct": item.total_return_pct,
        }
        for item in closed_report.items[:3]
    ]

    today_events = list(
        session.exec(
            select(MarketEvent)
            .where(col(MarketEvent.published_at) == target_date)
            .order_by(col(MarketEvent.id).desc())
            .limit(10)
        ).all()
    )
    if not today_events:
        cutoff = target_date - timedelta(days=2)
        today_events = list(
            session.exec(
                select(MarketEvent)
                .where(col(MarketEvent.published_at) >= cutoff)
                .order_by(
                    col(MarketEvent.published_at).desc(), col(MarketEvent.id).desc()
                )
                .limit(10)
            ).all()
        )

    events_ctx = [
        {
            "ticker": ev.ticker,
            "category": ev.category,
            "published_at": ev.published_at.isoformat(),
            "subject": ev.subject,
            "sentiment": ev.sentiment,
            "ai_summary": ev.ai_summary,
        }
        for ev in today_events
    ]

    return {
        "ref_date": target_date.isoformat(),
        "snapshot": {
            "total_brl": round(summary.total, 2),
            "adherence_pct": round(summary.adherence_pct, 2),
            "review_count": summary.review_count,
            "classes_out_of_band": classes_out,
        },
        "valuation": {
            "est_monthly_income_brl": round(val_summary.est_monthly_income, 2),
            "weighted_dy_pct": round(val_summary.weighted_dy_pct, 2),
            "opportunity_count": val_summary.opportunity_count,
            "top_opportunities": opps,
        },
        "risk": {
            "has_history": risk_report.has_history,
            "portfolio_vol_pct": risk_report.portfolio_vol_pct,
            "portfolio_beta": risk_report.portfolio_beta,
            "sharpe": sharpe_val,
            "sortino": sortino_val,
            "var_95_30d_pct": risk_report.var_95_30d_pct,
            "detractors": detractors,
            "buffers": buffers,
            "concentration_alerts_count": len(bundle.concentration_alerts),
            "pulverization_alerts_count": len(risk_report.pulverization_alerts),
        },
        "closed_positions": {
            "assets_count": closed_report.summary.assets_count,
            "total_return_brl": closed_report.summary.total_return_brl,
            "total_return_pct": closed_report.summary.total_return_pct,
            "recent": recent_closed,
        },
        "recent_events": events_ctx,
    }


def _send_briefing_telegram(briefing: DailyBriefing) -> bool:
    token = config.TELEGRAM_BOT_TOKEN.strip()
    chat_id = config.TELEGRAM_CHAT_ID.strip()
    if not token or not chat_id:
        return False

    highlights = parse_highlights(briefing)
    lines = [
        f"Midas — Briefing Diário ({briefing.ref_date.strftime('%d/%m/%Y')})",
        briefing.summary_md.strip(),
    ]
    if highlights:
        lines.append("")
        for item in highlights[:5]:
            lines.append(f"- {item}")
    lines.append(f"\nFonte IA: {briefing.provider} ({briefing.model})")
    text = "\n".join(lines)[:3900]

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(url, json={"chat_id": chat_id, "text": text})
            return resp.status_code == 200
    except httpx.HTTPError as exc:
        logger.warning("Falha ao enviar briefing diário ao Telegram: %s", exc)
        return False


def parse_highlights(briefing: DailyBriefing | None) -> list[str]:
    """Decodifica ``highlights_json`` persistido no ``DailyBriefing``.

    Args:
        briefing: Registro de briefing ou ``None``.

    Returns:
        Lista de destaques em texto limpo.
    """
    if briefing is None or not briefing.highlights_json:
        return []
    try:
        parsed = orjson.loads(briefing.highlights_json)
    except orjson.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item).strip() for item in parsed if str(item).strip()]


def get_latest_briefing(session: Session) -> DailyBriefing | None:
    """Retorna o briefing diário mais recente persistido no banco.

    Args:
        session: Sessão ativa do banco de dados.

    Returns:
        Registro ``DailyBriefing`` mais recente, ou ``None`` se vazio.
    """
    return session.exec(
        select(DailyBriefing)
        .order_by(col(DailyBriefing.ref_date).desc(), col(DailyBriefing.id).desc())
        .limit(1)
    ).first()


def generate_daily_briefing(
    session: Session,
    *,
    send_telegram: bool = True,
    ref_date: date | None = None,
    ai_session: ai_provider.ColabSession | None = None,
) -> DailyBriefing | None:
    """Gera, persiste e opcionalmente envia ao Telegram o briefing diário da carteira.

    Args:
        session: Sessão ativa do banco de dados.
        send_telegram: Quando ``True``, envia resumo conciso ao Telegram.
        ref_date: Data de referência do briefing (padrão: hoje em BRT).
        ai_session: Sessão ``ColabSession`` opcional para reuso em lote.

    Returns:
        Instância persistida de ``DailyBriefing`` ou ``None`` se IA indisponível.
    """
    if ai_session is None and not ai_provider.is_ai_enabled():
        return None

    target_date = ref_date or datetime.now(_BRT).date()
    ctx = build_briefing_context(session, ref_date=target_date)
    context_json = orjson.dumps(ctx, option=orjson.OPT_INDENT_2).decode("utf-8")

    system_prompt = (
        "Você é o analista quantitativo do cofre Midas. Redija um briefing diário "
        "objetivo em português com base ESTRITA nos dados determinísticos em JSON "
        "abaixo. NUNCA invente tickers, valores ou percentuais ausentes no JSON. "
        'Responda APENAS em JSON válido com as chaves "summary_md" (parágrafo '
        "conciso de 3 a 5 frases com diagnóstico de aderência, risco e eventos) e "
        '"highlights" (lista com 3 a 5 pontos curtos e acionáveis).'
    )
    user_prompt = f"Dados determinísticos da carteira:\n{context_json}"

    res = ai_provider.generate_json_with_meta(
        system_prompt,
        user_prompt,
        active_session=ai_session,
        temperature=0.2,
        max_tokens=1400,
    )
    if res is None:
        return None

    summary_md = str(
        res.data.get("summary_md") or res.data.get("summary") or ""
    ).strip()
    if not summary_md:
        return None

    raw_highlights = res.data.get("highlights")
    highlights: list[str] = []
    if isinstance(raw_highlights, list):
        highlights = [str(item).strip() for item in raw_highlights if str(item).strip()]
    highlights_json = orjson.dumps(highlights).decode("utf-8")

    existing = session.exec(
        select(DailyBriefing).where(DailyBriefing.ref_date == target_date)
    ).first()
    now = datetime.now(UTC)
    if existing is not None:
        existing.summary_md = summary_md
        existing.highlights_json = highlights_json
        existing.provider = res.provider
        existing.model = res.model
        existing.created_at = now
        briefing_row = existing
    else:
        briefing_row = DailyBriefing(
            ref_date=target_date,
            summary_md=summary_md,
            highlights_json=highlights_json,
            provider=res.provider,
            model=res.model,
            sent_telegram=False,
            created_at=now,
        )

    if send_telegram and _send_briefing_telegram(briefing_row):
        briefing_row.sent_telegram = True

    session.add(briefing_row)
    session.commit()
    session.refresh(briefing_row)
    return briefing_row
