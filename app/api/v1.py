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
    TransactionType,
    WatchlistAsset,
)
from app.database.session import get_session
from app.services import (
    analytics,
    benchmarks,
    briefing,
    jobs,
    ledger,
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
    data["methods_used"] = list(val.methods_used)
    data["audit"] = val.audit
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
    recon = ledger.build_reconciliation_report(session)
    recon_raw_items = recon.get("items")
    recon_by_ticker: dict[str, dict[str, object]] = {
        str(item["ticker"]): item
        for item in (recon_raw_items if isinstance(recon_raw_items, list) else [])
        if isinstance(item, dict) and "ticker" in item
    }
    conc_alerts = analytics.compute_concentration_alerts(session)

    def _build_position_payload(
        row: portfolio.PositionRow, parent_class_name: str | None
    ) -> dict[str, object]:
        asset = row.asset
        rec_item = recon_by_ticker.get(asset.ticker, {})
        tx_count = int(str(rec_item.get("transactions_count") or 0))
        rec_status = str(rec_item.get("status") or "no_ledger")
        realized_pnl_raw = rec_item.get("realized_pnl_brl")
        realized_pnl = (
            float(realized_pnl_raw)
            if isinstance(realized_pnl_raw, (int, float))
            else 0.0
        )

        rf_audit_data: dict[str, object] | None = None
        if asset.divisible:
            rf_audit_data = benchmarks.audit_fixed_income_position(
                gross_balance=asset.balance,
                principal_cost=asset.principal_cost,
                ticker=asset.ticker,
                segment=asset.segment,
                start_date=asset.rf_start_date,
            ).to_dict()
            pm_source = (
                "principal_cost"
                if asset.principal_cost is not None
                else "balance_fallback"
            )
            indexer_upper = (asset.rf_indexer or "").strip().upper()
            price_source = (
                "cetip_bcb"
                if indexer_upper in ("CDI", "IPCA", "PRE")
                and asset.price_updated_at is not None
                else "manual_or_sync"
            )
        else:
            pm_source = (
                "ledger"
                if tx_count > 0 and rec_status == "matched"
                else "manual_or_imported"
            )
            price_source = (
                "market_quote"
                if asset.price_updated_at is not None
                else "manual_or_imported"
            )

        provenance: dict[str, object] = {
            "pm_source": pm_source,
            "price_source": price_source,
            "price_updated_at": _iso(asset.price_updated_at),
            "ledger_reconciled": rec_status == "matched" and tx_count > 0,
            "realized_pnl_brl": round(realized_pnl, 2),
        }

        return {
            "ticker": asset.ticker,
            "asset_type": asset.asset_type.value if asset.asset_type else "acao",
            "parent_class_name": parent_class_name,
            "segment": asset.segment,
            "status": asset.status.value,
            "divisible": asset.divisible,
            "quantity": asset.quantity,
            "avg_price": round(asset.avg_price, 4),
            "current_price": round(asset.current_price, 4),
            "value": round(asset.value, 2),
            "cost": round(asset.cost, 2),
            "variation_pct": (
                round(asset.variation_pct, 2)
                if asset.variation_pct is not None
                else None
            ),
            "weight": asset.weight,
            "pct_portfolio": round(row.pct, 2),
            "ideal_pct_portfolio": round(row.ideal, 2),
            "manual_ceiling": asset.price_ceiling,
            "notes": asset.notes,
            "price_updated_at": _iso(asset.price_updated_at),
            "principal_cost": asset.principal_cost,
            "rf_indexer": asset.rf_indexer,
            "rf_rate_pct": asset.rf_rate_pct,
            "rf_start_date": _iso(asset.rf_start_date),
            "rf_audit": rf_audit_data,
            "provenance": provenance,
            "valuation": val_map.get(asset.ticker),
        }

    classes_data: list[dict[str, object]] = []
    for grp in summary.groups:
        positions = [_build_position_payload(row, grp.parent_name) for row in grp.rows]
        classes_data.append(
            {
                "name": grp.asset_class.name,
                "parent_class_name": grp.parent_name,
                "effective_target_pct": round(grp.effective_target_pct, 2),
                "hierarchy_path": grp.hierarchy_path,
                "is_leaf": grp.is_leaf,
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
        "concentration_alerts": [asdict(a) for a in conc_alerts],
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
        "asset_type": asset.asset_type.value if asset.asset_type else "acao",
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
                asset_type=asset.asset_type.value if asset.asset_type else None,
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

    var_audit = metrics.MetricAudit(
        name="VaR_95_30d",
        value=report.var_95_30d_pct if report.has_history else None,
        unit="%",
        formula="percentile(prod(1 + r_sample, 21d) - 1, 5)",
        inputs={
            "horizon_trading_days": report.var_horizon_trading_days,
            "simulations": report.bootstrap_simulations,
            "seed": report.bootstrap_seed,
            "var_brl": report.var_95_30d_brl,
            "days_analyzed": report.days_analyzed,
        },
        notes="Value at Risk histórico por bootstrap (95% confiança, 21 pregões).",
    )
    vol_audit = metrics.MetricAudit(
        name="PortfolioVolatility",
        value=report.portfolio_vol_pct if report.has_history else None,
        unit="% a.a.",
        formula="std(r_port, ddof=1) * sqrt(252)",
        inputs={
            "days_analyzed": report.days_analyzed,
            "weighted_avg_vol_pct": report.weighted_avg_vol_pct,
            "diversification_benefit_pct": report.diversification_benefit_pct,
            "rf_source": report.rf_source,
        },
        notes="Volatilidade anualizada da carteira alinhada.",
    )
    beta_audit = metrics.MetricAudit(
        name="PortfolioBeta",
        value=report.portfolio_beta,
        unit="beta",
        formula="cov(r_port, r_ibov, ddof=1) / var(r_ibov, ddof=1)",
        inputs={
            "benchmark": analytics.BENCHMARK_TICKER,
            "days_analyzed": report.days_analyzed,
        },
        notes="Sensibilidade da carteira frente ao Ibovespa (^BVSP).",
    )
    top_rc = (
        max(report.asset_risks, key=lambda ar: ar.risk_contribution_pct)
        if report.asset_risks
        else None
    )
    rc_audit = metrics.MetricAudit(
        name="RiskParity_RC",
        value=(
            round(sum(ar.risk_contribution_pct for ar in report.asset_risks), 1)
            if report.has_history and report.asset_risks
            else None
        ),
        unit="%",
        formula="RC_i = w_i * (Sigma @ w)_i / sigma_p; %RC_i = RC_i / sigma_p * 100",
        inputs={
            "assets_count": len(report.asset_risks),
            "shrinkage_applied": str(report.shrinkage_applied).lower(),
            "top_contributor": top_rc.ticker if top_rc is not None else None,
            "top_rc_pct": top_rc.risk_contribution_pct if top_rc is not None else None,
        },
        notes="Decomposição de Euler da volatilidade anualizada por ativo e classe.",
    )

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
        "provenance": {
            "risk_free_source": risk_free_source,
            "report_rf_source": report.rf_source,
            "window_start": report.window_start,
            "window_end": report.window_end,
            "days_analyzed": report.days_analyzed,
            "excluded_tickers": list(report.excluded_tickers),
            "shrinkage_applied": report.shrinkage_applied,
            "var_horizon_trading_days": report.var_horizon_trading_days,
            "bootstrap_simulations": report.bootstrap_simulations,
            "bootstrap_seed": report.bootstrap_seed,
        },
        "benchmarks": bench_report,
        "pulverization_alerts": [asdict(a) for a in report.pulverization_alerts],
        "sharpe_attribution": [asdict(it) for it in report.sharpe_attribution],
        "sharpe_regularization_scenarios": [
            asdict(sc) for sc in report.sharpe_regularization_scenarios
        ],
        "risk_report": asdict(report),
        "ward_style_audits": {
            "sharpe": sharpe.to_dict(),
            "sortino": sortino.to_dict(),
            "twr_rv_proxy": twr_proxy.to_dict(),
            "max_drawdown_rv_proxy": dd_audit.to_dict(),
            "var_95_30d": var_audit.to_dict(),
            "portfolio_vol": vol_audit.to_dict(),
            "portfolio_beta": beta_audit.to_dict(),
            "risk_parity_rc": rc_audit.to_dict(),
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
    """Retorna performance estilo Ward (XIRR real, TWR cotas, proventos e encerradas).

    Args:
        session: Sessão ativa do banco de dados.

    Returns:
        Resposta JSON com auditorias XIRR/TWR/Drawdown, curva de cotas, renda e
        posições encerradas.
    """
    report = performance.build_performance_report(session)
    closed_report = ledger.build_closed_positions_report(session)
    payload: dict[str, object] = {
        "metadata": _base_metadata(),
        **report,
        "closed_positions": closed_report.to_dict(),
    }
    return _json_response(payload)


@router.get("/ledger/transactions")
def api_ledger_transactions(
    session: SessionDep,
    ticker: Annotated[str | None, Query()] = None,
    tx_type: Annotated[TransactionType | None, Query()] = None,
    source: Annotated[str | None, Query()] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> Response:
    """Lista movimentações persistidas no ledger ordenadas da mais recente à antiga.

    Args:
        session: Sessão ativa do banco de dados.
        ticker: Filtro opcional por código de ativo.
        tx_type: Filtro opcional por tipo de transação (``buy``, ``sell``, etc.).
        source: Filtro opcional por origem (``pluggy``, ``b3_extrato``, ``aporte``).
        offset: Deslocamento inicial para paginação.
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
    if tx_type is not None:
        stmt = stmt.where(Transaction.tx_type == tx_type)
    norm_source = source.strip() if source and source.strip() else None
    if norm_source:
        stmt = stmt.where(Transaction.source == norm_source)
    stmt = (
        stmt.order_by(col(Transaction.trade_date).desc(), col(Transaction.id).desc())
        .offset(offset)
        .limit(limit)
    )
    rows = list(session.exec(stmt).all())

    payload: dict[str, object] = {
        "metadata": _base_metadata(
            {
                "ticker_filter": norm_ticker,
                "tx_type_filter": tx_type.value if tx_type is not None else None,
                "source_filter": norm_source,
                "offset": offset,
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


@router.get("/ledger/reconciliation")
def api_ledger_reconciliation(session: SessionDep) -> Response:
    """Compara custódia atual (``Asset``) com posição e PM fiscal do ledger.

    Args:
        session: Sessão ativa do banco de dados.

    Returns:
        Resposta JSON com ``summary`` e ``items[]`` de reconciliação auditável.
    """
    report = ledger.build_reconciliation_report(session)
    payload: dict[str, object] = {
        "metadata": _base_metadata(),
        **report,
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


@router.get("/portfolio/briefing")
def api_portfolio_briefing(session: SessionDep) -> Response:
    """Retorna o briefing diário mais recente gerado por IA para a carteira.

    Args:
        session: Sessão ativa do banco de dados.

    Returns:
        Resposta JSON com ``has_briefing`` e o objeto ``briefing`` auditável.
    """
    latest = briefing.get_latest_briefing(session)
    briefing_payload: dict[str, object] | None = None
    if latest is not None:
        briefing_payload = {
            "ref_date": _iso(latest.ref_date),
            "summary_md": latest.summary_md,
            "highlights": briefing.parse_highlights(latest),
            "provider": latest.provider,
            "model": latest.model,
            "sent_telegram": latest.sent_telegram,
            "created_at_utc": _iso(latest.created_at),
        }
    payload: dict[str, object] = {
        "metadata": _base_metadata(),
        "has_briefing": latest is not None,
        "briefing": briefing_payload,
    }
    return _json_response(payload)
