"""API JSON v1 (somente leitura) para integração com o servidor MCP e o copiloto."""

from __future__ import annotations

import math
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from typing import Annotated

import orjson
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel
from sqlmodel import Session, col, select

from app.core import config
from app.database.models import (
    Asset,
    AssetClass,
    AssetFundamentals,
    MarketEvent,
    Transaction,
    WatchlistAsset,
)
from app.database.session import get_session
from app.services import (
    analytics,
    jobs,
    metrics,
    performance,
    pluggy,
    portfolio,
    rebalance,
    screener,
)
from app.services.valuation import ValuationInput, ValuationResult, evaluate_asset

router = APIRouter(prefix="/api/v1", tags=["api-v1"])

SessionDep = Annotated[Session, Depends(get_session)]
DEFAULT_RF_ANNUAL = 0.105


class ContributionSimulateRequest(BaseModel):
    """Corpo JSON para simulação de aporte."""

    amount: float


def _iso(dt: datetime | date | None) -> str | None:
    if dt is None:
        return None
    if isinstance(dt, datetime) and dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.isoformat()


def _json_response(payload: dict[str, object], status_code: int = 200) -> Response:
    return Response(
        content=orjson.dumps(payload),
        media_type="application/json",
        status_code=status_code,
    )


def _valuation_to_dict(val: ValuationResult) -> dict[str, object]:
    data = asdict(val)
    data["risk_flags"] = list(val.risk_flags)
    return data


def _base_metadata(extra: dict[str, object] | None = None) -> dict[str, object]:
    meta: dict[str, object] = {
        "source": "midas-api-v1",
        "version": config.APP_VERSION,
        "generated_at_utc": datetime.now(UTC).isoformat(),
    }
    if extra:
        meta.update(extra)
    return meta


@router.get("/health")
def api_health(session: SessionDep) -> Response:
    """Retorna estado operacional do Midas e carimbos de atualização.

    Args:
        session: Sessão ativa do banco de dados.

    Returns:
        Resposta JSON com status, versão e metadados da carteira.
    """
    summary = portfolio.summary(session)
    val_report = portfolio.valuation_report(session)
    payload: dict[str, object] = {
        "metadata": _base_metadata(),
        "status": "ok",
        "version": config.APP_VERSION,
        "asset_count": summary.asset_count,
        "total_value_brl": round(summary.total, 2),
        "last_quote_at": _iso(summary.last_quote_at),
        "fundamentals_updated_at": _iso(val_report.last_updated_at),
        "jobs": jobs.list_states(),
    }
    return _json_response(payload)


@router.get("/portfolio/snapshot")
def api_portfolio_snapshot(session: SessionDep) -> Response:
    """Retorna radiografia consolidada da carteira, metas, posições e valuation.

    Args:
        session: Sessão ativa do banco de dados.

    Returns:
        Resposta JSON estruturada com memória de cálculo das posições.
    """
    summary = portfolio.summary(session)
    val_report = portfolio.valuation_report(session)
    val_map = {
        item.ticker: _valuation_to_dict(item)
        for item in (val_report.stocks + val_report.fiis + val_report.others)
    }

    classes_data: list[dict[str, object]] = []
    for grp in summary.groups:
        positions = [
            {
                "ticker": row.asset.ticker,
                "segment": row.asset.segment,
                "status": row.asset.status.value,
                "divisible": row.asset.divisible,
                "quantity": row.asset.quantity,
                "avg_price": round(row.asset.avg_price, 4),
                "current_price": round(row.asset.current_price, 4),
                "value": round(row.asset.value, 2),
                "cost": round(row.asset.cost, 2),
                "variation_pct": (
                    round(row.asset.variation_pct, 2)
                    if row.asset.variation_pct is not None
                    else None
                ),
                "weight": row.asset.weight,
                "pct_portfolio": round(row.pct, 2),
                "ideal_pct_portfolio": round(row.ideal, 2),
                "manual_ceiling": row.asset.price_ceiling,
                "notes": row.asset.notes,
                "price_updated_at": _iso(row.asset.price_updated_at),
                "valuation": val_map.get(row.asset.ticker),
            }
            for row in grp.rows
        ]
        classes_data.append(
            {
                "name": grp.asset_class.name,
                "value": round(grp.value, 2),
                "current_pct": round(grp.pct, 2),
                "target_pct": grp.asset_class.target_pct,
                "diff_pp": round(grp.diff, 2),
                "band_mode": grp.asset_class.band_mode.value,
                "band_pp": grp.asset_class.band_pp,
                "band_down_pp": grp.asset_class.band_down_pp,
                "band_up_pp": grp.asset_class.band_up_pp,
                "band_low": round(grp.band_low, 2),
                "band_high": round(grp.band_high, 2),
                "state": grp.state,
                "positions": positions,
            }
        )

    payload: dict[str, object] = {
        "metadata": _base_metadata(
            {
                "last_quote_at": _iso(summary.last_quote_at),
                "fundamentals_updated_at": _iso(val_report.last_updated_at),
            }
        ),
        "summary": {
            "total_value_brl": round(summary.total, 2),
            "variable_cost_brl": round(summary.variable_cost, 2),
            "variable_value_brl": round(summary.variable_value, 2),
            "adherence_pct": round(summary.adherence_pct, 2),
            "asset_count": summary.asset_count,
            "review_count": summary.review_count,
            "est_monthly_income_brl": val_report.est_monthly_income,
            "est_annual_income_brl": val_report.est_annual_income,
            "weighted_dy_pct": val_report.weighted_dy_pct,
            "weighted_yoc_pct": val_report.weighted_yoc_pct,
            "opportunity_count": val_report.opportunity_count,
            "evaluated_count": val_report.evaluated_count,
        },
        "classes": classes_data,
        "segments": {
            cls_name: [
                {
                    "segment": seg,
                    "value_brl": round(val, 2),
                    "pct_in_class": round(pct, 2),
                }
                for seg, val, pct in seg_rows
            ]
            for cls_name, seg_rows in summary.segments.items()
        },
    }
    return _json_response(payload)


@router.post("/contributions/simulate")
def api_simulate_contribution(
    body: ContributionSimulateRequest,
    session: SessionDep,
) -> Response:
    """Simula um plano determinístico de aporte sem alterar o banco de dados.

    Args:
        body: Valor de aporte em reais (estritamente positivo e finito).
        session: Sessão ativa do banco de dados.

    Returns:
        Resposta JSON com compras recomendadas, justificativas e excluídos.

    Raises:
        HTTPException: 422 se o valor de aporte for inválido.
    """
    if not math.isfinite(body.amount) or body.amount <= 0:
        raise HTTPException(
            status_code=422,
            detail="O valor do aporte deve ser finito e maior que zero.",
        )

    summary = portfolio.summary(session)
    val_report = portfolio.valuation_report(session)
    classes_in, assets_in = portfolio.to_engine_inputs(session)
    try:
        plan = rebalance.plan_contribution(body.amount, classes_in, assets_in)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    val_map = {
        item.ticker: _valuation_to_dict(item)
        for item in (val_report.stocks + val_report.fiis + val_report.others)
    }
    payload: dict[str, object] = {
        "metadata": _base_metadata(
            {
                "last_quote_at": _iso(summary.last_quote_at),
                "fundamentals_updated_at": _iso(val_report.last_updated_at),
                "engine_rules": (
                    "1) Exclui em_revisao, peso 0 e acima do preço teto efetivo; "
                    "2) Prioriza classes abaixo da banda (ou abaixo da meta); "
                    "3) Minimiza erro quadrático cota a cota; "
                    "4) Sobra vai para ativo divisível elegível."
                ),
            }
        ),
        "plan": {
            "amount_brl": round(plan.amount, 2),
            "total_before_brl": round(plan.total_before, 2),
            "total_after_brl": round(plan.total_after, 2),
            "leftover_brl": round(plan.leftover, 2),
            "classes": [asdict(c) for c in plan.classes],
            "buys": [
                {
                    **asdict(buy),
                    "progress_after_pct": round(buy.progress_after_pct, 1),
                    "remaining_to_target_brl": round(buy.remaining_to_target, 2),
                    "valuation": val_map.get(buy.ticker),
                }
                for buy in plan.buys
            ],
            "excluded": [asdict(ex) for ex in plan.excluded],
        },
    }
    return _json_response(payload)


def _serialize_asset_position(
    session: Session,
    asset: Asset,
    watchlist: WatchlistAsset | None = None,
) -> tuple[dict[str, object], dict[str, object] | None, dict[str, object] | None]:
    cls_obj = session.get(AssetClass, asset.asset_class_id)
    cls_name = cls_obj.name if cls_obj is not None else ""
    fund = (
        session.exec(
            select(AssetFundamentals).where(AssetFundamentals.asset_id == asset.id)
        ).first()
        if asset.id is not None
        else None
    )
    position_data: dict[str, object] = {
        "ticker": asset.ticker,
        "class_name": cls_name,
        "segment": asset.segment,
        "status": asset.status.value,
        "divisible": asset.divisible,
        "quantity": asset.quantity,
        "avg_price": asset.avg_price,
        "current_price": asset.current_price,
        "value_brl": round(asset.value, 2),
        "cost_brl": round(asset.cost, 2),
        "variation_pct": (
            round(asset.variation_pct, 2) if asset.variation_pct is not None else None
        ),
        "weight": asset.weight,
        "manual_ceiling": asset.price_ceiling,
        "notes": asset.notes,
        "price_updated_at": _iso(asset.price_updated_at),
    }
    fundamentals_data: dict[str, object] | None = None
    if fund is not None:
        fundamentals_data = {
            "lpa": fund.lpa,
            "vpa": fund.vpa,
            "pl": fund.pl,
            "pvp": fund.pvp,
            "roe": fund.roe,
            "payout": fund.payout,
            "div_12m": fund.div_12m,
            "div_avg_5y": fund.div_avg_5y,
            "updated_at": _iso(fund.updated_at),
        }
    valuation_data: dict[str, object] | None = None
    if not asset.divisible:
        val = evaluate_asset(
            ValuationInput(
                ticker=asset.ticker,
                class_name=cls_name,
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
                drawdown_52w=watchlist.drawdown_52w if watchlist else None,
                debt_to_equity=watchlist.debt_to_equity if watchlist else None,
                profit_margin=watchlist.profit_margin if watchlist else None,
            )
        )
        valuation_data = _valuation_to_dict(val)
    return position_data, fundamentals_data, valuation_data


@router.get("/assets/{ticker}")
def api_asset_dossier(ticker: str, session: SessionDep) -> Response:
    """Retorna dossiê completo de um ativo (posição, valuation, watchlist e eventos).

    Args:
        ticker: Código de negociação ou identificador do ativo.
        session: Sessão ativa do banco de dados.

    Returns:
        Resposta JSON com dados consolidados do ativo.

    Raises:
        HTTPException: 422 se o ticker informado for vazio.
    """
    raw_ticker = ticker.strip()
    if not raw_ticker:
        raise HTTPException(status_code=422, detail="Informe um ticker válido.")
    upper_ticker = raw_ticker.upper()

    asset = session.exec(select(Asset).where(Asset.ticker == upper_ticker)).first()
    if asset is None and raw_ticker != upper_ticker:
        asset = session.exec(select(Asset).where(Asset.ticker == raw_ticker)).first()
    canonical = asset.ticker if asset is not None else upper_ticker

    watchlist = session.exec(
        select(WatchlistAsset).where(WatchlistAsset.ticker == upper_ticker)
    ).first()
    events = list(
        session.exec(
            select(MarketEvent)
            .where(MarketEvent.ticker == canonical)
            .order_by(col(MarketEvent.published_at).desc())
            .limit(15)
        ).all()
    )

    position_data: dict[str, object] | None = None
    fundamentals_data: dict[str, object] | None = None
    valuation_data: dict[str, object] | None = None
    if asset is not None:
        position_data, fundamentals_data, valuation_data = _serialize_asset_position(
            session, asset, watchlist=watchlist
        )

    watchlist_data: dict[str, object] | None = None
    if watchlist is not None:
        watchlist_data = {
            "ticker": watchlist.ticker,
            "class_name": watchlist.class_name,
            "segment": watchlist.segment,
            "is_perennial": watchlist.is_perennial,
            "in_watchlist": watchlist.in_watchlist,
            "current_price": watchlist.current_price,
            "pl": watchlist.pl,
            "pvp": watchlist.pvp,
            "roe": watchlist.roe,
            "payout": watchlist.payout,
            "div_12m": watchlist.div_12m,
            "div_avg_5y": watchlist.div_avg_5y,
            "profit_margin": watchlist.profit_margin,
            "debt_to_equity": watchlist.debt_to_equity,
            "drawdown_52w": watchlist.drawdown_52w,
            "updated_at": _iso(watchlist.updated_at),
        }

    payload: dict[str, object] = {
        "metadata": _base_metadata({"ticker": canonical}),
        "in_portfolio": asset is not None,
        "position": position_data,
        "fundamentals": fundamentals_data,
        "valuation": valuation_data,
        "watchlist_screener": watchlist_data,
        "recent_events": [
            {
                "published_at": _iso(ev.published_at),
                "category": ev.category,
                "subject": ev.subject,
                "company_name": ev.company_name,
                "is_read": ev.is_read,
                "sentiment": ev.sentiment,
                "ai_summary": ev.ai_summary,
                "document_url": ev.document_url,
            }
            for ev in events
        ],
    }
    return _json_response(payload)


@router.get("/portfolio/risk")
def api_portfolio_risk(
    session: SessionDep,
    rf: Annotated[float | None, Query()] = None,
) -> Response:
    """Retorna relatório de risco enriquecido com Sharpe, Sortino e TWR auditáveis.

    Quando ``rf`` é omitido, utiliza a série diária real do CDI (``^CDI`` / BCB
    SGS 12) se disponível no banco, com fallback para ``DEFAULT_RF_ANNUAL``.
    Quando ``rf`` é informado explicitamente na query, respeita o valor escalar.

    Args:
        session: Sessão ativa do banco de dados.
        rf: Taxa livre de risco anual decimal opcional (ex.: 0.105 = 10,5% a.a.).

    Returns:
        Resposta JSON com ``risk_report``, ``ward_style_audits``, ``benchmarks``
        e ``risk_free_source``.

    Raises:
        HTTPException: 422 se ``rf`` não for finito ou estiver fora de faixa válida.
    """
    if rf is not None and (not math.isfinite(rf) or rf < 0 or rf > 1.0):
        raise HTTPException(
            status_code=422,
            detail="A taxa livre de risco (rf) deve estar entre 0 e 1 (decimal).",
        )

    report = analytics.build_risk_report(session)
    port_returns, rf_daily_series = analytics.compute_portfolio_daily_series(session)
    if len(port_returns) < 2:
        port_returns = analytics.compute_rv_daily_returns(session)
        rf_daily_series = []

    use_real_cdi = (
        rf is None
        and len(rf_daily_series) == len(port_returns)
        and len(rf_daily_series) >= 2
    )
    effective_rf = rf if rf is not None else DEFAULT_RF_ANNUAL
    if rf is not None:
        risk_free_source = "manual_scalar"
    elif use_real_cdi:
        risk_free_source = "bcb_sgs_12_cdi"
    else:
        risk_free_source = "default_fallback_10.5pct"

    sharpe = metrics.calculate_sharpe_ratio(
        port_returns,
        risk_free_annual=effective_rf,
        rf_daily_series=rf_daily_series if use_real_cdi else None,
    )
    sortino = metrics.calculate_sortino_ratio(
        port_returns,
        risk_free_annual=effective_rf,
        rf_daily_series=rf_daily_series if use_real_cdi else None,
    )
    twr_proxy = metrics.calculate_twr(port_returns)
    quota_curve = [1.0]
    for ret in port_returns:
        quota_curve.append(quota_curve[-1] * (1.0 + ret))
    dd_audit = metrics.calculate_max_drawdown(quota_curve)
    bench_report = analytics.compute_benchmarks_report(session)

    payload: dict[str, object] = {
        "metadata": _base_metadata(
            {
                "risk_free_annual_pct": (
                    sharpe.inputs.get("risk_free_annual_pct")
                    if use_real_cdi
                    else round(effective_rf * 100.0, 2)
                ),
                "risk_free_source": risk_free_source,
                "note": (
                    "Sharpe, Sortino e TWR calculados sobre retornos diários da "
                    "carteira (PortfolioSnapshot quando >= 20 pontos ou proxy "
                    "ponderado RV+RF) com CDI real do BCB SGS 12 quando disponível."
                ),
            }
        ),
        "risk_free_source": risk_free_source,
        "benchmarks": bench_report,
        "risk_report": asdict(report),
        "ward_style_audits": {
            "sharpe": sharpe.to_dict(),
            "sortino": sortino.to_dict(),
            "twr_rv_proxy": twr_proxy.to_dict(),
            "max_drawdown_rv_proxy": dd_audit.to_dict(),
        },
    }
    return _json_response(payload)


@router.get("/events")
def api_market_events(
    session: SessionDep,
    days: Annotated[int, Query(ge=1, le=3650)] = 30,
    unread_only: Annotated[bool, Query()] = False,
    ticker: Annotated[str | None, Query()] = None,
) -> Response:
    """Lista eventos oficiais CVM (IPE) e B3 Fundos.NET persistidos no banco.

    Args:
        session: Sessão ativa do banco de dados.
        days: Janela de dias para trás a partir de hoje (1 a 3650).
        unread_only: Se ``True``, retorna apenas eventos não lidos.
        ticker: Filtro opcional por código do ativo.

    Returns:
        Resposta JSON com lista de eventos ordenados do mais recente ao mais antigo.
    """
    cutoff = date.today() - timedelta(days=days)
    stmt = select(MarketEvent).where(MarketEvent.published_at >= cutoff)
    if unread_only:
        stmt = stmt.where(col(MarketEvent.is_read).is_(False))
    norm_ticker = ticker.strip().upper() if ticker else None
    if norm_ticker:
        stmt = stmt.where(MarketEvent.ticker == norm_ticker)
    stmt = stmt.order_by(col(MarketEvent.published_at).desc()).limit(100)
    rows = list(session.exec(stmt).all())

    payload: dict[str, object] = {
        "metadata": _base_metadata(
            {
                "days": days,
                "unread_only": unread_only,
                "ticker_filter": norm_ticker,
                "count": len(rows),
            }
        ),
        "events": [
            {
                "id": ev.id,
                "published_at": _iso(ev.published_at),
                "ticker": ev.ticker,
                "company_name": ev.company_name,
                "category": ev.category,
                "subject": ev.subject,
                "is_read": ev.is_read,
                "sentiment": ev.sentiment,
                "ai_summary": ev.ai_summary,
                "document_url": ev.document_url,
            }
            for ev in rows
        ],
    }
    return _json_response(payload)


@router.get("/screener")
def api_screener(
    session: SessionDep,
    classe: Annotated[str, Query()] = "todos",
    escopo: Annotated[str, Query()] = "todos",
    segmento: Annotated[str, Query()] = "",
) -> Response:
    """Retorna candidatos avaliados no Screener B3, Watchlist e cobertura BESST.

    Args:
        session: Sessão ativa do banco de dados.
        classe: Filtro de classe (``todos``, ``Ações``, ``FIIs``).
        escopo: Escopo (``todos``, ``qualidade``, ``fora``, ``watchlist``, ``besst``).
        segmento: Filtro opcional por segmento.

    Returns:
        Resposta JSON com itens pontuados, valuation e flags de qualidade.
    """
    report = screener.screener_report(
        session,
        class_filter=classe,
        scope=escopo,
        segment_filter=segmento,
    )
    items_data = [
        {
            "ticker": item.record.ticker,
            "class_name": item.record.class_name,
            "segment": item.record.segment,
            "is_perennial": item.record.is_perennial,
            "in_watchlist": item.record.in_watchlist,
            "in_portfolio": item.in_portfolio,
            "score": item.score,
            "sub_class": item.sub_class,
            "score_breakdown": item.score_breakdown,
            "flags": item.flags,
            "current_price": item.record.current_price,
            "pl": item.record.pl,
            "pvp": item.record.pvp,
            "roe": item.record.roe,
            "payout": item.record.payout,
            "div_12m": item.record.div_12m,
            "div_avg_5y": item.record.div_avg_5y,
            "profit_margin": item.record.profit_margin,
            "debt_to_equity": item.record.debt_to_equity,
            "drawdown_52w": item.record.drawdown_52w,
            "updated_at": _iso(item.record.updated_at),
            "valuation": _valuation_to_dict(item.valuation),
        }
        for item in report.items
    ]
    payload: dict[str, object] = {
        "metadata": _base_metadata(
            {
                "classe": classe,
                "escopo": escopo,
                "segmento": segmento,
                "last_updated_at": _iso(report.last_updated_at),
                "count": len(items_data),
            }
        ),
        "summary": {
            "opportunity_count": report.opportunity_count,
            "watchlist_count": report.watchlist_count,
            "covered_besst": report.covered_besst,
            "missing_besst": report.missing_besst,
            "segments": report.segments,
        },
        "items": items_data,
    }
    return _json_response(payload)


@router.get("/pluggy/status")
def api_pluggy_status() -> Response:
    """Retorna o status da integração Open Finance (Pluggy) e último webhook.

    Returns:
        Resposta JSON com estado de configuração, ``active_item_id`` e último evento.
    """
    payload: dict[str, object] = {
        "metadata": _base_metadata(),
        "pluggy": pluggy.get_webhook_status(),
    }
    return _json_response(payload)


@router.get("/pluggy/item")
def api_pluggy_item(item_id: Annotated[str | None, Query()] = None) -> Response:
    """Retorna o diagnóstico ao vivo de uma conexão Pluggy (``GET /items/{id}``).

    Útil para verificar ``status``, ``executionStatus``, ``connector.products`` e
    ``statusDetail.investments`` quando a lista de investimentos vier vazia.

    Args:
        item_id: UUID opcional da conexão Pluggy.

    Returns:
        Resposta JSON com o objeto de status do item na Pluggy.

    Raises:
        HTTPException: 422 sem ``item_id``, 503 se Pluggy inativa ou 502 em erro HTTP.
    """
    if not config.is_pluggy_enabled():
        raise HTTPException(
            status_code=503,
            detail="Configure PLUGGY_CLIENT_ID e PLUGGY_CLIENT_SECRET no .env.",
        )
    resolved_item = pluggy.resolve_item_id(item_id)
    if resolved_item is None:
        raise HTTPException(
            status_code=422,
            detail=(
                "Nenhum itemId Pluggy configurado. Conecte sua conta em /importar "
                "ou defina PLUGGY_ITEM_ID no .env."
            ),
        )
    try:
        item_data = pluggy.fetch_item(resolved_item)
    except pluggy.PluggyError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    payload: dict[str, object] = {
        "metadata": _base_metadata({"item_id": resolved_item}),
        "item": item_data,
    }
    return _json_response(payload)


@router.get("/pluggy/investments")
def api_pluggy_investments(
    item_id: Annotated[str | None, Query()] = None,
    include_transactions: Annotated[bool, Query()] = False,
    active_only: Annotated[bool, Query()] = True,
) -> Response:
    """Consulta investimentos ao vivo na Pluggy (Meu Pluggy / Open Finance).

    Args:
        item_id: UUID opcional da conexão (usa ``PLUGGY_ITEM_ID`` ou último
            ``itemId`` recebido via webhook/widget quando omitido).
        include_transactions: Se ``True``, inclui o histórico de transações de
            cada investimento retornado pela Pluggy.
        active_only: Se ``True`` (padrão), retorna apenas posições ativas.

    Returns:
        Resposta JSON com os investimentos retornados pela Pluggy.

    Raises:
        HTTPException: 422 se nenhum ``item_id`` estiver disponível, 503 se a
            Pluggy não estiver configurada, ou 502 em erro da API externa.
    """
    if not config.is_pluggy_enabled():
        raise HTTPException(
            status_code=503,
            detail="Configure PLUGGY_CLIENT_ID e PLUGGY_CLIENT_SECRET no .env.",
        )

    resolved_item = pluggy.resolve_item_id(item_id)
    if resolved_item is None:
        raise HTTPException(
            status_code=422,
            detail=(
                "Nenhum itemId Pluggy configurado. Conecte sua conta em /importar "
                "ou defina PLUGGY_ITEM_ID no .env."
            ),
        )

    try:
        items = pluggy.fetch_investments(
            resolved_item,
            include_transactions=include_transactions,
            active_only=active_only,
        )
    except pluggy.PluggyError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    payload: dict[str, object] = {
        "metadata": _base_metadata(
            {
                "item_id": resolved_item,
                "include_transactions": include_transactions,
                "active_only": active_only,
                "count": len(items),
            }
        ),
        "investments": items,
    }
    return _json_response(payload)


@router.get("/portfolio/performance")
def api_portfolio_performance(session: SessionDep) -> Response:
    """Retorna performance estilo Ward (XIRR real, TWR cotas e proventos).

    Args:
        session: Sessão ativa do banco de dados.

    Returns:
        Resposta JSON com auditorias XIRR/TWR/Drawdown, curva de cotas e renda.
    """
    report = performance.build_performance_report(session)
    payload: dict[str, object] = {
        "metadata": _base_metadata(),
        **report,
    }
    return _json_response(payload)


@router.get("/ledger/transactions")
def api_ledger_transactions(
    session: SessionDep,
    ticker: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> Response:
    """Lista movimentações persistidas no ledger ordenadas da mais recente à antiga.

    Args:
        session: Sessão ativa do banco de dados.
        ticker: Filtro opcional por código de ativo.
        limit: Quantidade máxima de registros retornados (1 a 500).

    Returns:
        Resposta JSON com transações auditáveis do ledger.
    """
    stmt = select(Transaction)
    norm_ticker = ticker.strip() if ticker else None
    if norm_ticker:
        stmt = stmt.where(
            col(Transaction.ticker).in_([norm_ticker, norm_ticker.upper()])
        )
    stmt = stmt.order_by(
        col(Transaction.trade_date).desc(), col(Transaction.id).desc()
    ).limit(limit)
    rows = list(session.exec(stmt).all())

    payload: dict[str, object] = {
        "metadata": _base_metadata(
            {
                "ticker_filter": norm_ticker,
                "limit": limit,
                "count": len(rows),
            }
        ),
        "transactions": [
            {
                "id": tx.id,
                "external_id": tx.external_id,
                "trade_date": _iso(tx.trade_date),
                "ticker": tx.ticker,
                "asset_class": tx.asset_class,
                "tx_type": tx.tx_type.value,
                "quantity": tx.quantity,
                "unit_price": tx.unit_price,
                "total_amount_brl": round(tx.total_amount, 2),
                "fees_brl": round(tx.fees, 4),
                "source": tx.source,
                "notes": tx.notes,
            }
            for tx in rows
        ],
    }
    return _json_response(payload)


@router.get("/ledger/income")
def api_ledger_income(
    session: SessionDep,
    months: Annotated[int, Query(ge=0, le=120)] = 12,
    ticker: Annotated[str | None, Query()] = None,
) -> Response:
    """Lista e agrega proventos líquidos recebidos no ledger.

    Args:
        session: Sessão ativa do banco de dados.
        months: Janela em meses (0 retorna todo o histórico disponível).
        ticker: Filtro opcional por código de ativo.

    Returns:
        Resposta JSON com totais, série mensal, ranking por ativo e eventos.
    """
    report = performance.build_income_report(session, months=months, ticker=ticker)
    payload: dict[str, object] = {
        "metadata": _base_metadata(
            {
                "months": months,
                "ticker_filter": ticker.strip().upper() if ticker else None,
            }
        ),
        **report,
    }
    return _json_response(payload)
