"""Rotas web (páginas HTML e fragmentos HTMX)."""

import html
import json
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Annotated

import httpx
import orjson
from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlmodel import Session, col, delete, select
from starlette.datastructures import FormData

from app.core import config
from app.core.config import BASE_DIR
from app.database.models import (
    Asset,
    AssetClass,
    AssetStatus,
    AssetType,
    BandMode,
    IncomeEvent,
    IncomeType,
    MarketEvent,
    PortfolioSnapshot,
    PricePoint,
    Transaction,
    TransactionType,
)
from app.database.session import get_session
from app.services import (
    ai_provider,
    analytics,
    benchmarks,
    briefing,
    charts,
    events,
    jobs,
    ledger,
    metrics,
    performance,
    pluggy,
    portfolio,
    scheduler,
    screener,
)
from app.services.importer import (
    ensure_classes,
    import_b3_ledger_file,
    import_portfolio_file,
    parse_brl,
)
from app.services.rebalance import (
    Buy,
    Plan,
    band_bounds,
    format_brl,
    format_pct,
    plan_contribution,
)

logger = logging.getLogger(__name__)


def _format_brt(dt: datetime | None) -> str:
    if dt is None:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(scheduler.BRT).strftime("%d/%m %H:%M")


ASSET_VERSION = "11"


def asset_url(path: str) -> str:
    """Retorna URL versionada de ativo estático com ``ASSET_VERSION`` único.

    Args:
        path: Caminho do ativo sob ``/static/`` (com ou sem barra inicial).

    Returns:
        Caminho prefixado por ``/`` com sufixo ``?v=<ASSET_VERSION>``.
    """
    clean = path if path.startswith("/") else f"/{path}"
    sep = "&" if "?" in clean else "?"
    return f"{clean}{sep}v={ASSET_VERSION}"


router = APIRouter()
templates = Jinja2Templates(directory=BASE_DIR / "app" / "web" / "templates")
templates.env.globals["asset_url"] = asset_url
templates.env.filters["brl"] = lambda v: "—" if v is None else format_brl(v)
templates.env.filters["pct"] = lambda v, d=1: (
    "—" if v is None else f"{format_pct(v, d)}%"
)
templates.env.filters["brt"] = _format_brt

SessionDep = Annotated[Session, Depends(get_session)]
DEFAULT_CONTRIBUTION = 400.0


def _parse_number(raw: str) -> float:
    """Converte entrada numérica pt-BR ou en-US, rejeitando vazios."""
    if not raw or not raw.strip():
        raise ValueError("Informe um valor numérico válido.")
    return parse_brl(raw)


def _html_error(message: str, status_code: int = 422) -> HTMLResponse:
    """Devolve mensagem de erro formatada em HTML para respostas HTMX."""
    safe_msg = html.escape(message)
    return HTMLResponse(
        f'<div class="rounded-xl border border-amber-400/40 bg-amber-400/10 '
        f'px-4 py-3 text-xs text-amber-300">{safe_msg}</div>',
        status_code=status_code,
    )


def _serialize_plan_snapshot(plan: Plan) -> str:
    """Serializa as compras de um plano simulado para confirmação exata."""
    payload = [
        {
            "ticker": b.ticker,
            "class_name": b.class_name,
            "units": b.units,
            "price": b.price,
            "amount": b.amount,
            "is_leftover": b.is_leftover,
        }
        for b in plan.buys
    ]
    return orjson.dumps(payload).decode("utf-8")


def _deserialize_plan_snapshot(raw_snapshot: str, amount: float) -> Plan:
    """Reconstrói um ``Plan`` a partir do snapshot JSON confirmado."""
    try:
        items = orjson.loads(raw_snapshot)
    except (orjson.JSONDecodeError, TypeError) as exc:
        raise ValueError("Snapshot de aporte inválido.") from exc
    if not isinstance(items, list) or not items:
        raise ValueError("Snapshot de aporte vazio ou inválido.")
    buys: list[Buy] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Item de snapshot inválido.")
        ticker = str(item.get("ticker", "")).strip()
        class_name = str(item.get("class_name", "")).strip()
        units = int(item.get("units", 0))
        price = float(item.get("price", 0.0))
        item_amount = float(item.get("amount", 0.0))
        is_leftover = bool(item.get("is_leftover", False))
        if not ticker or item_amount < 0 or price < 0 or units < 0:
            raise ValueError("Valores inválidos no snapshot de aporte.")
        buys.append(
            Buy(
                ticker=ticker,
                class_name=class_name,
                units=units,
                price=price,
                amount=item_amount,
                share_pct=0.0,
                is_leftover=is_leftover,
            )
        )
    return Plan(
        amount=amount,
        total_before=0.0,
        total_after=amount,
        buys=buys,
        classes=[],
        excluded=[],
        leftover=0.0,
    )


def _recent_job_states() -> dict[str, jobs.JobState]:
    """Retorna jobs concluídos nos últimos 30s para preservar feedback pós-refresh."""
    recent: dict[str, jobs.JobState] = {}
    now = datetime.now(UTC)
    for name in (
        "quotes",
        "rf_cdi",
        "fundamentals",
        "screener",
        "risk",
        "events",
        "pluggy_sync",
    ):
        st = jobs.get_state(name)
        if (
            st.status in ("done", "error")
            and st.finished_at is not None
            and (now - st.finished_at).total_seconds() <= 30
        ):
            recent[name] = st
    return recent


def _risk_free_audit_context(session: Session) -> dict[str, object]:
    """Monta auditoria Sharpe/Sortino e fonte de taxa livre de risco (CDI/fallback)."""
    port_rets, rf_daily = analytics.compute_portfolio_daily_series(session)
    if len(port_rets) < 2:
        port_rets = analytics.compute_rv_daily_returns(session)
        rf_daily = []
    use_real_cdi = len(rf_daily) == len(port_rets) and len(rf_daily) >= 2
    risk_free_source = "bcb_sgs_12_cdi" if use_real_cdi else "default_fallback_10.5pct"
    sharpe = metrics.calculate_sharpe_ratio(
        port_rets,
        risk_free_annual=0.105,
        rf_daily_series=rf_daily if use_real_cdi else None,
    )
    sortino = metrics.calculate_sortino_ratio(
        port_rets,
        risk_free_annual=0.105,
        rf_daily_series=rf_daily if use_real_cdi else None,
    )
    return {
        "risk_free_source": risk_free_source,
        "sharpe": sharpe.to_dict(),
        "sortino": sortino.to_dict(),
    }


def _base_context(
    request: Request,
    session: Session,
    active_nav: str,
    summary: portfolio.Summary | None = None,
) -> dict[str, object]:
    """Contexto compartilhado entre todas as telas (sidebar, eventos, usuário)."""
    last_quote_at = (
        summary.last_quote_at
        if summary is not None
        else session.exec(select(func.max(col(Asset.price_updated_at)))).one()
    )
    unread_events = events.count_unread(session)
    user = getattr(request.state, "user", None)
    recent_jobs = _recent_job_states()
    return {
        "active_nav": active_nav,
        "last_quote_at": last_quote_at,
        "unread_events": unread_events,
        "auth_enabled": config.is_auth_enabled(),
        "current_user": user,
        "recent_jobs": recent_jobs,
        "recent_quotes_job": recent_jobs.get("quotes"),
    }


def _build_bands_bullet_chart(
    summary: portfolio.Summary,
) -> charts.ChartSvg | None:
    has_hierarchy = any(grp.parent_name is not None for grp in summary.groups)
    items: list[charts.BandBulletItem] = []
    for grp in summary.groups:
        if has_hierarchy and grp.parent_name is not None:
            continue
        cls = grp.asset_class
        target_ref = grp.effective_target_pct if has_hierarchy else cls.target_pct
        low, high = band_bounds(
            target_ref,
            cls.band_pp,
            cls.band_mode.value,
            cls.band_down_pp,
            cls.band_up_pp,
        )
        items.append(
            charts.BandBulletItem(
                name=cls.name,
                current_pct=grp.pct,
                target_pct=target_ref,
                band_low=low,
                band_high=high,
            )
        )
    return charts.render_bands_bullet_chart(items)


def _build_sub_bands_bullet_chart(
    summary: portfolio.Summary,
) -> charts.ChartSvg | None:
    if not any(grp.parent_name is not None for grp in summary.groups):
        return None
    items: list[charts.BandBulletItem] = []
    for grp in summary.groups:
        if not grp.is_leaf:
            continue
        items.append(
            charts.BandBulletItem(
                name=grp.hierarchy_path,
                current_pct=grp.pct,
                target_pct=grp.effective_target_pct,
                band_low=grp.band_low,
                band_high=grp.band_high,
            )
        )
    return charts.render_bands_bullet_chart(items)


def _pulverization_for_summary(
    summary: portfolio.Summary,
) -> tuple[list[analytics.PulverizationAlert], set[str], int]:
    inputs: list[analytics.PulverizationInput] = []
    acao_count = 0
    for grp in summary.groups:
        cname = grp.asset_class.name
        for row in grp.rows:
            a = row.asset
            if a.value <= 0:
                continue
            atype = a.asset_type.value if a.asset_type else AssetType.ACAO.value
            is_active = a.status == AssetStatus.ATIVO
            if is_active and not a.divisible and atype == AssetType.ACAO.value:
                acao_count += 1
            inputs.append(
                analytics.PulverizationInput(
                    ticker=a.ticker,
                    class_name=cname,
                    asset_type=atype,
                    value=a.value,
                    divisible=a.divisible,
                    is_active=is_active,
                )
            )
    alerts = analytics.evaluate_pulverization_guardrails(inputs)
    tail_tickers = {al.ticker for al in alerts if al.scope == "cauda" and al.ticker}
    return alerts, tail_tickers, acao_count


def _build_valuation_lollipop_chart(
    val_summary: portfolio.ValuationSummary,
) -> charts.ChartSvg | None:
    items = [
        charts.LollipopMarginItem(
            ticker=r.ticker,
            margin_pct=r.margin_of_safety_pct,
            status=r.status,
            risk_flags_count=len(r.risk_flags),
        )
        for r in (*val_summary.stocks, *val_summary.fiis)
        if r.margin_of_safety_pct is not None
    ]
    return charts.render_valuation_lollipop_chart(items)


def _build_base100_chart(
    session: Session,
    quota_list: list[dict[str, object]],
) -> charts.ChartSvg | None:
    port_pts: list[tuple[date, float]] = []
    for row in quota_list:
        raw_d = str(row.get("date", ""))[:10]
        raw_q = row.get("quota")
        if not raw_d or not isinstance(raw_q, (int, float)):
            continue
        try:
            port_pts.append((date.fromisoformat(raw_d), float(raw_q)))
        except ValueError:
            continue
    if len(port_pts) < 2:
        return None

    bm_specs = (
        ("CDI", benchmarks.CDI_TICKER, charts.ACCENT, False),
        ("IBOV", analytics.BENCHMARK_TICKER, charts.WARN, False),
        ("IFIX", benchmarks.IFIX_TICKER, charts.TEXT_META, True),
    )
    tickers = [spec[1] for spec in bm_specs]
    pp_rows = session.exec(
        select(PricePoint)
        .where(PricePoint.ticker.in_(tickers))  # type: ignore[attr-defined]
        .order_by(col(PricePoint.ref_date))
    ).all()
    grouped: dict[str, list[tuple[date, float]]] = {}
    for pp in pp_rows:
        grouped.setdefault(pp.ticker, []).append((pp.ref_date, float(pp.close)))

    series = [
        charts.BenchmarkSeries(
            name=name,
            color=color,
            points=tuple(grouped.get(ticker, ())),
            dashed=dashed,
        )
        for name, ticker, color, dashed in bm_specs
        if len(grouped.get(ticker, ())) >= 2
    ]
    return charts.render_base100_comparison_chart(port_pts, series)


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, session: SessionDep) -> HTMLResponse:
    """Central de decisão: sinais do dia, simulador de aporte e pulso da carteira.

    Args:
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
    Returns:
        Resultado da operação.
    """
    ensure_classes(session)
    bundle = portfolio.dashboard_bundle(session)
    summary = bundle.summary
    val_summary = bundle.valuation
    plan = (
        plan_contribution(
            DEFAULT_CONTRIBUTION, bundle.engine_classes, bundle.engine_assets
        )
        if summary.total > 0
        else None
    )
    pulv_alerts, _, _ = _pulverization_for_summary(summary)
    latest_briefing = briefing.get_latest_briefing(session)
    ctx = _base_context(request, session, "dashboard", summary=summary)
    ctx.update(
        {
            "s": summary,
            "v": val_summary,
            "plan": plan,
            "default_amount": int(DEFAULT_CONTRIBUTION),
            "concentration_alerts": bundle.concentration_alerts,
            "pulverization_alerts": pulv_alerts,
            "bands_chart": _build_bands_bullet_chart(summary),
            "sub_bands_chart": _build_sub_bands_bullet_chart(summary),
            "daily_briefing": latest_briefing,
            "daily_briefing_highlights": briefing.parse_highlights(latest_briefing),
        }
    )
    return templates.TemplateResponse(request, "dashboard.html", ctx)


@router.get("/aporte/lacunas", response_class=HTMLResponse)
def aporte_lacunas(request: Request, session: SessionDep) -> HTMLResponse:
    """Retorna lacunas fora da carteira sugeridas pelo Screener B3 para #plan."""
    report = screener.screener_report(session, scope="fora")
    return templates.TemplateResponse(
        request,
        "partials/plan_gaps.html",
        {"gaps": report.items[:8]},
    )


@router.get("/estatisticas", response_class=HTMLResponse)
def estatisticas_page(
    request: Request, session: SessionDep, q: str = ""
) -> HTMLResponse:
    """Visão analítica: KPIs, mapa de alocação, segmentos e tabela completa.

    Args:
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
        q: Termo opcional de busca por ticker ou segmento.
    Returns:
        Resultado da operação.
    """
    ensure_classes(session)
    summary = portfolio.summary(session)
    recon_summary = ledger.build_reconciliation_report(session)["summary"]
    rf_audits = {
        row.asset.id: benchmarks.audit_fixed_income_position(
            gross_balance=row.asset.value,
            principal_cost=row.asset.principal_cost,
            ticker=row.asset.ticker,
            segment=row.asset.segment,
            start_date=row.asset.rf_start_date,
        )
        for grp in summary.groups
        for row in grp.rows
        if row.asset.divisible and row.asset.id is not None
    }
    pulv_alerts, tail_tickers, acao_count = _pulverization_for_summary(summary)
    closed_positions = ledger.build_closed_positions_report(session)
    ctx = _base_context(request, session, "estatisticas", summary=summary)
    ctx.update(
        {
            "s": summary,
            "statuses": list(AssetStatus),
            "query": q.strip(),
            "bands_chart": _build_bands_bullet_chart(summary),
            "recon_summary": recon_summary,
            "rf_audits": rf_audits,
            "pulverization_alerts": pulv_alerts,
            "tail_tickers": tail_tickers,
            "acao_count": acao_count,
            "closed_positions": closed_positions,
        }
    )
    return templates.TemplateResponse(request, "estatisticas.html", ctx)


def _format_month_br(ym: str) -> str:
    months = (
        "Jan",
        "Fev",
        "Mar",
        "Abr",
        "Mai",
        "Jun",
        "Jul",
        "Ago",
        "Set",
        "Out",
        "Nov",
        "Dez",
    )
    parts = ym.split("-")
    if len(parts) != 2:
        return ym
    try:
        idx = int(parts[1]) - 1
        return f"{months[idx]}/{parts[0][2:]}"
    except (ValueError, IndexError):
        return ym


def _build_svg_line(
    values: list[float],
    width: int = 560,
    height: int = 140,
    pad: int = 12,
) -> dict[str, object]:
    """Gera pontos SVG (polyline + área) para gráficos leves sem JS externo."""
    if not values:
        return {"points": "", "area": "", "min_val": 0.0, "max_val": 0.0, "dots": []}
    lo = min(values)
    hi = max(values)
    span = hi - lo if hi > lo else 1.0
    n = len(values)
    inner_w = width - 2 * pad
    inner_h = height - 2 * pad
    coords: list[tuple[float, float]] = []
    for i, val in enumerate(values):
        x = pad + (inner_w * i / (n - 1)) if n > 1 else width / 2.0
        y = height - pad - ((val - lo) / span) * inner_h
        coords.append((round(x, 1), round(y, 1)))
    pts = " ".join(f"{x},{y}" for x, y in coords)
    first_x = coords[0][0]
    last_x = coords[-1][0]
    area = f"{first_x},{height - pad} {pts} {last_x},{height - pad}"
    return {
        "points": pts,
        "area": area,
        "min_val": round(lo, 2),
        "max_val": round(hi, 2),
        "dots": coords,
    }


@router.get("/evolucao", response_class=HTMLResponse)
def evolucao_page(
    request: Request,
    session: SessionDep,
    ticker: str = "",
    aba: str = "proventos",
) -> HTMLResponse:
    """Painel de evolução patrimonial, proventos recebidos e extrato do ledger.

    Args:
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
        ticker: Filtro opcional por código de ativo.
        aba: Aba ativa do extrato (``proventos`` ou ``transacoes``).

    Returns:
        Página HTML com gráficos SVG, memória de cálculo Ward e extrato.
    """
    ensure_classes(session)
    norm_ticker = ticker.strip().upper()
    active_tab = aba if aba in ("proventos", "transacoes") else "proventos"

    perf = performance.build_performance_report(session)
    income_all = performance.build_income_report(
        session, months=0, ticker=norm_ticker or None
    )

    tx_stmt = select(Transaction)
    if norm_ticker:
        tx_stmt = tx_stmt.where(
            col(Transaction.ticker).in_([norm_ticker, ticker.strip()])
        )
    tx_rows = list(
        session.exec(
            tx_stmt.order_by(
                col(Transaction.trade_date).desc(), col(Transaction.id).desc()
            ).limit(150)
        ).all()
    )

    all_tickers = sorted(
        {t for t in session.exec(select(Transaction.ticker).distinct()).all() if t}
    )

    raw_monthly_inc = income_all.get("monthly")
    monthly_inc_list = raw_monthly_inc if isinstance(raw_monthly_inc, list) else []
    max_inc = max(
        (
            float(m["net_amount_brl"])
            for m in monthly_inc_list
            if isinstance(m, dict) and isinstance(m.get("net_amount_brl"), (int, float))
        ),
        default=1.0,
    )
    monthly_income_bars = [
        {
            "month": str(m["month"]),
            "label": _format_month_br(str(m["month"])),
            "value": float(m["net_amount_brl"]),
            "pct_height": round(
                max(4.0, (float(m["net_amount_brl"]) / max_inc) * 100.0), 1
            )
            if max_inc > 0
            else 0.0,
        }
        for m in monthly_inc_list[-12:]
        if isinstance(m, dict)
    ]

    raw_flows = perf.get("monthly_flows")
    flows_list = raw_flows if isinstance(raw_flows, list) else []
    recent_flows = [f for f in flows_list[-12:] if isinstance(f, dict)]
    cum_values = [float(f["cumulative_net_brl"]) for f in recent_flows]
    flow_chart = _build_svg_line(cum_values)
    flow_labels = [_format_month_br(str(f["month"])) for f in recent_flows]

    raw_quotas = perf.get("quota_curve")
    quota_list = (
        [q for q in raw_quotas if isinstance(q, dict)]
        if isinstance(raw_quotas, list)
        else []
    )
    quota_chart = _build_svg_line([float(q["quota"]) for q in quota_list])

    raw_by_ticker = income_all.get("by_ticker")
    by_ticker_list = raw_by_ticker if isinstance(raw_by_ticker, list) else []
    raw_total_inc = income_all.get("total_net_brl")
    total_inc_val = (
        float(raw_total_inc) if isinstance(raw_total_inc, (int, float)) else 0.0
    )
    ticker_bars = [
        {
            "ticker": str(row["ticker"]),
            "value": float(row["net_amount_brl"]),
            "share_pct": round(
                (float(row["net_amount_brl"]) / total_inc_val) * 100.0, 1
            )
            if total_inc_val > 0
            else 0.0,
        }
        for row in by_ticker_list
        if isinstance(row, dict)
    ]

    ctx = _base_context(request, session, "evolucao")
    ctx.update(
        {
            "perf": perf,
            "income": income_all,
            "monthly_income_bars": monthly_income_bars,
            "ticker_bars": ticker_bars,
            "recent_flows": recent_flows,
            "flow_chart": flow_chart,
            "flow_labels": flow_labels,
            "quota_list": quota_list,
            "quota_chart": quota_chart,
            "transactions": tx_rows,
            "all_tickers": all_tickers,
            "ticker_filter": norm_ticker,
            "active_tab": active_tab,
            "pluggy": pluggy.get_webhook_status(),
            "benchmarks": perf.get("benchmarks", {}),
            "rf_audit": _risk_free_audit_context(session),
            "base100_chart": _build_base100_chart(session, quota_list),
        }
    )
    return templates.TemplateResponse(request, "evolucao.html", ctx)


@dataclass
class _LedgerTxForm:
    """Payload de formulário HTMX para criar ou editar ``Transaction``."""

    tx_type: str
    ticker: str
    asset_class: str
    trade_date: str
    quantity: str
    unit_price: str
    fees: str
    total_amount: str
    notes: str


@dataclass
class _LedgerIncomeForm:
    """Payload de formulário HTMX para criar ou editar ``IncomeEvent``."""

    income_type: str
    ticker: str
    pay_date: str
    net_amount: str
    notes: str


async def _get_raw_form(request: Request) -> FormData:
    """Lê os campos brutos de formulário HTML enviados via HTMX."""
    return await request.form()


def _parse_ledger_tx_form(form: FormData) -> _LedgerTxForm:
    return _LedgerTxForm(
        tx_type=(_form_str(form, "tx_type") or "").strip().lower(),
        ticker=(_form_str(form, "ticker") or "").strip().upper(),
        asset_class=(_form_str(form, "asset_class") or "").strip(),
        trade_date=(_form_str(form, "trade_date") or "").strip(),
        quantity=(_form_str(form, "quantity") or "").strip(),
        unit_price=(_form_str(form, "unit_price") or "").strip(),
        fees=(_form_str(form, "fees") or "").strip(),
        total_amount=(_form_str(form, "total_amount") or "").strip(),
        notes=(_form_str(form, "notes") or "").strip(),
    )


def _parse_ledger_income_form(form: FormData) -> _LedgerIncomeForm:
    return _LedgerIncomeForm(
        income_type=(_form_str(form, "income_type") or "").strip().lower(),
        ticker=(_form_str(form, "ticker") or "").strip().upper(),
        pay_date=(_form_str(form, "pay_date") or "").strip(),
        net_amount=(_form_str(form, "net_amount") or "").strip(),
        notes=(_form_str(form, "notes") or "").strip(),
    )


def _validate_and_populate_tx(data: _LedgerTxForm, target: Transaction) -> None:
    if not data.ticker:
        raise ValueError("Informe o código do ativo (ticker).")
    try:
        tx_type = TransactionType(data.tx_type)
    except ValueError as exc:
        raise ValueError("Tipo de operação inválido.") from exc
    try:
        trade_dt = date.fromisoformat(data.trade_date)
    except ValueError as exc:
        raise ValueError("Data inválida (use AAAA-MM-DD).") from exc

    qty = parse_brl(data.quantity) if data.quantity else 0.0
    unit_px = parse_brl(data.unit_price) if data.unit_price else 0.0
    fees = parse_brl(data.fees) if data.fees else 0.0
    total = parse_brl(data.total_amount) if data.total_amount else 0.0

    if qty < 0 or unit_px < 0 or fees < 0 or total < 0:
        raise ValueError("Valores numéricos não podem ser negativos.")

    if tx_type in (TransactionType.BUY, TransactionType.SELL):
        if qty <= 0:
            raise ValueError("Informe a quantidade positiva para compra ou venda.")
        if total <= 0 and unit_px > 0:
            total = round(qty * unit_px, 2)
        elif unit_px <= 0 and total > 0:
            unit_px = round(total / qty, 4)
        if total <= 0:
            raise ValueError("Informe o preço unitário ou valor total positivo.")
    elif tx_type in (TransactionType.DEPOSIT, TransactionType.WITHDRAW):
        if total <= 0:
            raise ValueError("Informe o valor total positivo para aporte/resgate RF.")
    elif tx_type == TransactionType.AMORTIZATION:
        if total <= 0 and (qty <= 0 or unit_px <= 0):
            raise ValueError("Informe o valor da amortização (total ou qtd x preço).")
        if total <= 0 and qty > 0 and unit_px > 0:
            total = round(qty * unit_px, 2)
    elif tx_type in (TransactionType.SPLIT, TransactionType.INPLIT):
        if unit_px <= 1.0 and qty <= 0:
            raise ValueError(
                "Informe fator multiplicativo (> 1 em Preço/Fator) ou quantidade."
            )
    elif tx_type == TransactionType.BONUS and qty <= 0:
        raise ValueError("Informe a quantidade bonificada.")

    target.ticker = data.ticker
    target.asset_class = data.asset_class or (
        "Renda Fixa"
        if tx_type in (TransactionType.DEPOSIT, TransactionType.WITHDRAW)
        else "Ações"
    )
    target.tx_type = tx_type
    target.trade_date = trade_dt
    target.quantity = round(qty, 6)
    target.unit_price = round(unit_px, 4)
    target.fees = round(fees, 4)
    target.total_amount = round(total, 2)
    target.notes = data.notes


def _validate_and_populate_income(data: _LedgerIncomeForm, target: IncomeEvent) -> None:
    if not data.ticker:
        raise ValueError("Informe o código do ativo (ticker).")
    try:
        inc_type = IncomeType(data.income_type)
    except ValueError as exc:
        raise ValueError("Tipo de provento inválido.") from exc
    try:
        pay_dt = date.fromisoformat(data.pay_date)
    except ValueError as exc:
        raise ValueError("Data de pagamento inválida (use AAAA-MM-DD).") from exc
    net_amt = parse_brl(data.net_amount) if data.net_amount else 0.0
    if net_amt <= 0:
        raise ValueError("O valor líquido do provento deve ser maior que zero.")

    target.ticker = data.ticker
    target.income_type = inc_type
    target.pay_date = pay_dt
    target.net_amount = round(net_amt, 2)
    target.notes = data.notes


def _after_ledger_mutation(session: Session, tickers: set[str]) -> None:
    for tk in tickers:
        if tk:
            ledger.reconcile_asset_from_ledger(session, tk)
    has_any = (
        session.exec(select(Transaction.id).limit(1)).first() is not None
        or session.exec(select(IncomeEvent.id).limit(1)).first() is not None
    )
    if has_any:
        ledger.rebuild_portfolio_snapshots(session)
    else:
        session.exec(delete(PortfolioSnapshot))
    session.commit()
    analytics.clear_risk_cache()
    performance.clear_performance_cache()


def _toast_refresh_response(message: str) -> Response:
    payload = json.dumps(
        {"midas:toast": {"message": message, "variant": "success"}},
        ensure_ascii=True,
    )
    return Response(
        status_code=200,
        headers={"HX-Refresh": "true", "HX-Trigger": payload},
    )


@router.get("/evolucao/transacoes/form", response_class=HTMLResponse)
def evolucao_tx_form(
    request: Request,
    session: SessionDep,
    tx_id: int | None = None,
) -> HTMLResponse:
    """Retorna o formulário HTMX para criar ou editar uma transação no ledger.

    Args:
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
        tx_id: ID opcional da transação para edição.

    Returns:
        Fragmento HTML do formulário de movimentação.
    """
    tx = session.get(Transaction, tx_id) if tx_id is not None else None
    if tx_id is not None and tx is None:
        raise HTTPException(status_code=404, detail="Movimentação não encontrada")
    return templates.TemplateResponse(
        request,
        "partials/ledger_tx_form.html",
        {
            "tx": tx,
            "default_date": datetime.now(scheduler.BRT).date().isoformat(),
            "error_msg": None,
        },
    )


@router.post("/evolucao/transacoes", response_model=None)
def evolucao_tx_create(
    request: Request,
    session: SessionDep,
    form: Annotated[FormData, Depends(_get_raw_form)],
) -> Response:
    """Cria uma movimentação manual no ledger, reconcilia PM e reconstrói TWR.

    Args:
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
        form: Campos enviados pelo formulário HTMX.

    Returns:
        Resposta HTMX com refresh ou fragmento de erro 422.
    """
    data = _parse_ledger_tx_form(form)
    tx = Transaction(
        ticker="",
        tx_type=TransactionType.BUY,
        trade_date=datetime.now(scheduler.BRT).date(),
        source="manual",
        created_at=datetime.now(UTC),
    )
    try:
        _validate_and_populate_tx(data, tx)
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "partials/ledger_tx_form.html",
            {
                "tx": None,
                "default_date": data.trade_date
                or datetime.now(scheduler.BRT).date().isoformat(),
                "error_msg": str(exc),
            },
            status_code=422,
        )
    session.add(tx)
    session.flush()
    ledger.record_decision_snapshot(session, tx, "manual")
    _after_ledger_mutation(session, {tx.ticker})
    return _toast_refresh_response(f"Movimentação de {tx.ticker} registrada.")


@router.post("/evolucao/transacoes/{tx_id}", response_model=None)
def evolucao_tx_update(
    tx_id: int,
    request: Request,
    session: SessionDep,
    form: Annotated[FormData, Depends(_get_raw_form)],
) -> Response:
    """Atualiza uma movimentação existente do ledger, reconcilia PM e TWR.

    Args:
        tx_id: Identificador único da transação.
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
        form: Campos enviados pelo formulário HTMX.

    Returns:
        Resposta HTMX com refresh ou fragmento de erro 422.
    """
    tx = session.get(Transaction, tx_id)
    if tx is None:
        raise HTTPException(status_code=404, detail="Movimentação não encontrada")
    old_ticker = tx.ticker
    data = _parse_ledger_tx_form(form)
    try:
        _validate_and_populate_tx(data, tx)
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "partials/ledger_tx_form.html",
            {
                "tx": tx,
                "default_date": tx.trade_date.isoformat(),
                "error_msg": str(exc),
            },
            status_code=422,
        )
    session.add(tx)
    session.flush()
    _after_ledger_mutation(session, {old_ticker, tx.ticker})
    return _toast_refresh_response(f"Movimentação de {tx.ticker} atualizada.")


@router.delete("/evolucao/transacoes/{tx_id}")
def evolucao_tx_delete(tx_id: int, session: SessionDep) -> Response:
    """Remove uma movimentação do ledger, reconcilia PM e reconstrói TWR.

    Args:
        tx_id: Identificador único da transação.
        session: Sessão ativa do banco de dados.

    Returns:
        Resposta HTMX solicitando atualização da tela.
    """
    tx = session.get(Transaction, tx_id)
    if tx is None:
        raise HTTPException(status_code=404, detail="Movimentação não encontrada")
    ticker = tx.ticker
    session.delete(tx)
    session.flush()
    _after_ledger_mutation(session, {ticker})
    return _toast_refresh_response(f"Movimentação de {ticker} removida.")


@router.get("/evolucao/proventos/form", response_class=HTMLResponse)
def evolucao_income_form(
    request: Request,
    session: SessionDep,
    inc_id: int | None = None,
) -> HTMLResponse:
    """Retorna o formulário HTMX para criar ou editar um provento no ledger.

    Args:
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
        inc_id: ID opcional do provento para edição.

    Returns:
        Fragmento HTML do formulário de provento.
    """
    ev = session.get(IncomeEvent, inc_id) if inc_id is not None else None
    if inc_id is not None and ev is None:
        raise HTTPException(status_code=404, detail="Provento não encontrado")
    return templates.TemplateResponse(
        request,
        "partials/ledger_income_form.html",
        {
            "ev": ev,
            "default_date": datetime.now(scheduler.BRT).date().isoformat(),
            "error_msg": None,
        },
    )


@router.post("/evolucao/proventos", response_model=None)
def evolucao_income_create(
    request: Request,
    session: SessionDep,
    form: Annotated[FormData, Depends(_get_raw_form)],
) -> Response:
    """Registra um provento manual líquido e reconstrói a curva TWR.

    Args:
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
        form: Campos enviados pelo formulário HTMX.

    Returns:
        Resposta HTMX com refresh ou fragmento de erro 422.
    """
    data = _parse_ledger_income_form(form)
    ev = IncomeEvent(
        ticker="",
        income_type=IncomeType.DIVIDENDO,
        pay_date=datetime.now(scheduler.BRT).date(),
        source="manual",
        created_at=datetime.now(UTC),
    )
    try:
        _validate_and_populate_income(data, ev)
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "partials/ledger_income_form.html",
            {
                "ev": None,
                "default_date": data.pay_date
                or datetime.now(scheduler.BRT).date().isoformat(),
                "error_msg": str(exc),
            },
            status_code=422,
        )
    session.add(ev)
    session.flush()
    _after_ledger_mutation(session, set())
    return _toast_refresh_response(f"Provento de {ev.ticker} registrado.")


@router.post("/evolucao/proventos/{inc_id}", response_model=None)
def evolucao_income_update(
    inc_id: int,
    request: Request,
    session: SessionDep,
    form: Annotated[FormData, Depends(_get_raw_form)],
) -> Response:
    """Atualiza um provento existente no ledger e reconstrói a curva TWR.

    Args:
        inc_id: Identificador único do provento.
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
        form: Campos enviados pelo formulário HTMX.

    Returns:
        Resposta HTMX com refresh ou fragmento de erro 422.
    """
    ev = session.get(IncomeEvent, inc_id)
    if ev is None:
        raise HTTPException(status_code=404, detail="Provento não encontrado")
    data = _parse_ledger_income_form(form)
    try:
        _validate_and_populate_income(data, ev)
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "partials/ledger_income_form.html",
            {
                "ev": ev,
                "default_date": ev.pay_date.isoformat(),
                "error_msg": str(exc),
            },
            status_code=422,
        )
    session.add(ev)
    session.flush()
    _after_ledger_mutation(session, set())
    return _toast_refresh_response(f"Provento de {ev.ticker} atualizado.")


@router.delete("/evolucao/proventos/{inc_id}")
def evolucao_income_delete(inc_id: int, session: SessionDep) -> Response:
    """Remove um provento do ledger e reconstrói a curva TWR.

    Args:
        inc_id: Identificador único do provento.
        session: Sessão ativa do banco de dados.

    Returns:
        Resposta HTMX solicitando atualização da tela.
    """
    ev = session.get(IncomeEvent, inc_id)
    if ev is None:
        raise HTTPException(status_code=404, detail="Provento não encontrado")
    ticker = ev.ticker
    session.delete(ev)
    session.flush()
    _after_ledger_mutation(session, set())
    return _toast_refresh_response(f"Provento de {ticker} removido.")


@router.get("/valuation", response_class=HTMLResponse)
def valuation_page(request: Request, session: SessionDep) -> HTMLResponse:
    """Valuation multi-método (Graham, Bazin, Lynch/PEG, FIIs) e proventos.

    Args:
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
    Returns:
        Resultado da operação.
    """
    ensure_classes(session)
    val_summary = portfolio.valuation_report(session)
    valuation_stale = False
    if val_summary.last_updated_at is not None:
        dt_upd = (
            val_summary.last_updated_at.replace(tzinfo=UTC)
            if val_summary.last_updated_at.tzinfo is None
            else val_summary.last_updated_at
        )
        valuation_stale = (datetime.now(UTC) - dt_upd).days > 7
    ctx = _base_context(request, session, "valuation")
    ctx.update(
        {
            "v": val_summary,
            "lollipop_chart": _build_valuation_lollipop_chart(val_summary),
            "valuation_stale": valuation_stale,
        }
    )
    return templates.TemplateResponse(request, "valuation.html", ctx)


@router.get("/jobs/{job_name}", response_class=HTMLResponse)
def job_status(request: Request, job_name: str) -> HTMLResponse:
    """Devolve o status/progresso da tarefa em background para polling HTMX.

    Args:
        request: Requisição HTTP recebida.
        job_name: Nome da tarefa em background.
    Returns:
        Resultado da operação.
    """
    state = jobs.get_state(job_name)
    headers = {"HX-Refresh": "true"} if state.status == "done" else {}
    return templates.TemplateResponse(
        request, "partials/job_status.html", {"job": state}, headers=headers
    )


@router.post("/valuation/atualizar", response_class=HTMLResponse)
def atualizar_fundamentos(request: Request) -> HTMLResponse:
    """Dispara a coleta paralela de fundamentos em background.

    Args:
        request: Requisição HTTP recebida.
    Returns:
        Resultado da operação.
    """
    state = jobs.trigger(
        "fundamentals",
        scheduler.run_fundamentals_job,
        "Coletando fundamentos e dividendos...",
    )
    return templates.TemplateResponse(
        request, "partials/job_status.html", {"job": state}
    )


SCREENER_PAGE_SIZE = 25


@router.get("/screener", response_class=HTMLResponse)
def screener_page(
    request: Request,
    session: SessionDep,
    classe: str = "todos",
    escopo: str = "todos",
    segmento: str = "",
) -> HTMLResponse:
    """Screener de oportunidades fora da carteira e Watchlist (paginado 25/pág).

    Args:
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
        classe: Filtro opcional de classe de ativo.
        escopo: Filtro de escopo do screener.
        segmento: Filtro opcional de segmento.
    Returns:
        Resultado da operação.
    """
    ensure_classes(session)
    try:
        safe_page = max(1, int(request.query_params.get("page", "1")))
    except ValueError:
        safe_page = 1
    report = screener.screener_report(
        session, class_filter=classe, scope=escopo, segment_filter=segmento
    )
    total_items = len(report.items)
    start_idx = (safe_page - 1) * SCREENER_PAGE_SIZE
    end_idx = start_idx + SCREENER_PAGE_SIZE
    page_items = report.items[start_idx:end_idx]
    shown_count = min(end_idx, total_items)
    remaining_count = max(0, total_items - shown_count)
    is_htmx_more = request.headers.get("HX-Target") == "screener-more"

    page_ctx: dict[str, object] = {
        "sc": report,
        "classe": classe,
        "escopo": escopo,
        "segmento": segmento,
        "page": safe_page,
        "page_items": page_items,
        "total_items": total_items,
        "shown_count": shown_count,
        "remaining_count": remaining_count,
        "has_more": remaining_count > 0,
        "is_htmx_more": is_htmx_more,
    }
    if is_htmx_more:
        return templates.TemplateResponse(
            request, "partials/screener_rows.html", page_ctx
        )

    ctx = _base_context(request, session, "screener")
    ctx.update(page_ctx)
    return templates.TemplateResponse(request, "screener.html", ctx)


@router.post("/screener/atualizar", response_class=HTMLResponse)
def screener_atualizar(request: Request) -> HTMLResponse:
    """Dispara a sincronização da B3 e avaliação paralela do Screener em background.

    Args:
        request: Requisição HTTP recebida.
    Returns:
        Resultado da operação.
    """
    state = jobs.trigger(
        "screener", scheduler.run_screener_job, "Sincronizando ativos líquidos da B3..."
    )
    return templates.TemplateResponse(
        request, "partials/job_status.html", {"job": state}
    )


@router.post("/screener/adicionar")
def screener_adicionar(
    session: SessionDep,
    ticker: Annotated[str, Form()],
    class_name: Annotated[str, Form()] = "Ações",
    segment: Annotated[str, Form()] = "",
) -> RedirectResponse:
    """Adiciona um ativo personalizado ao Screener e à Watchlist.

    Args:
        session: Sessão ativa do banco de dados.
        ticker: Código de negociação do ativo na B3.
        class_name: Nome da classe do ativo.
        segment: Segmento ou setor do ativo.
    Returns:
        Resultado da operação.
    """
    if ticker.strip():
        screener.add_candidate(
            session, ticker=ticker, class_name=class_name, segment=segment
        )
        jobs.trigger(
            "screener",
            scheduler.run_screener_job,
            f"Enriquecendo dados de {ticker.strip().upper()}...",
        )
    return RedirectResponse("/screener?escopo=watchlist", status_code=303)


@router.post("/screener/{candidate_id}/watchlist")
def screener_toggle_watchlist(candidate_id: int, session: SessionDep) -> Response:
    """Marca ou desmarca um ativo na Watchlist pessoal.

    Args:
        candidate_id: Identificador único do candidato no screener.
        session: Sessão ativa do banco de dados.
    Returns:
        Resultado da operação.
    """
    rec = screener.toggle_watchlist(session, candidate_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="Candidato não encontrado")
    return Response(headers={"HX-Refresh": "true"})


@router.get("/risco", response_class=HTMLResponse)
def risco_page(request: Request, session: SessionDep) -> HTMLResponse:
    """Análise estatística: volatilidade, drawdown, correlação, cenários e metas.

    Args:
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
    Returns:
        Resultado da operação.
    """
    ensure_classes(session)
    report = analytics.build_risk_report(
        session, monthly_contribution=DEFAULT_CONTRIBUTION
    )
    fan_chart = charts.render_scenario_fan_chart(
        [
            charts.FanHorizonPoint(
                label=sc.label,
                p10_pct=sc.p10_pct,
                p50_pct=sc.p50_pct,
                p90_pct=sc.p90_pct,
                p10_value=sc.p10_value,
                p50_value=sc.p50_value,
                p90_value=sc.p90_value,
            )
            for sc in report.scenarios
        ]
    )
    scatter_chart = charts.render_risk_scatter_chart(
        [
            charts.RiskScatterPoint(
                ticker=ar.ticker,
                weight_pct=ar.weight_pct,
                annual_vol_pct=ar.annual_vol_pct,
                risk_contribution_pct=ar.risk_contribution_pct,
                class_name=ar.class_name,
            )
            for ar in report.asset_risks
        ]
    )
    ctx = _base_context(request, session, "risco")
    ctx.update(
        {
            "r": report,
            "aporte_mensal": int(DEFAULT_CONTRIBUTION),
            "taxa_anual": 10,
            "benchmarks": analytics.compute_benchmarks_report(session),
            "rf_audit": _risk_free_audit_context(session),
            "fan_chart": fan_chart,
            "scatter_chart": scatter_chart,
        }
    )
    return templates.TemplateResponse(request, "risco.html", ctx)


@router.post("/risco/atualizar", response_class=HTMLResponse)
def risco_atualizar(request: Request) -> HTMLResponse:
    """Dispara o download em lote do histórico (2 anos) em background.

    Args:
        request: Requisição HTTP recebida.
    Returns:
        Resultado da operação.
    """
    state = jobs.trigger(
        "risk", scheduler.run_risk_job, "Baixando histórico de 2 anos (B3)..."
    )
    return templates.TemplateResponse(
        request, "partials/job_status.html", {"job": state}
    )


@router.post("/risco/metas", response_class=HTMLResponse)
def risco_simular_metas(
    request: Request,
    session: SessionDep,
    aporte_mensal: Annotated[str, Form()],
    taxa_anual: Annotated[str, Form()],
) -> HTMLResponse:
    """Recalcula a projeção de tempo para metas de patrimônio via HTMX.

    Args:
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
        aporte_mensal: Valor do aporte mensal simulado.
        taxa_anual: Taxa anual de retorno esperada (%).
    Returns:
        Resultado da operação.
    """
    try:
        monthly = _parse_number(aporte_mensal)
        rate = _parse_number(taxa_anual)
        summary = portfolio.summary(session)
        goals = analytics.project_goals(
            summary.total,
            monthly_contribution=monthly,
            annual_rate_pct=rate,
        )
    except ValueError as exc:
        return _html_error(str(exc))
    return templates.TemplateResponse(
        request, "partials/goals_table.html", {"goals": goals}
    )


@router.get("/eventos", response_class=HTMLResponse)
def eventos_page(
    request: Request,
    session: SessionDep,
    ticker: str = "",
    categoria: str = "",
    nao_lidos: str = "",
) -> HTMLResponse:
    """Monitor de Fatos Relevantes e Avisos aos Acionistas da CVM.

    Args:
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
        ticker: Código de negociação do ativo na B3.
        categoria: Filtro opcional de categoria de evento.
        nao_lidos: Flag ('1') para exibir apenas eventos não lidos.
    Returns:
        Resultado da operação.
    """
    ensure_classes(session)
    raw_page = request.query_params.get("page", "1")
    try:
        page_num = max(1, int(raw_page))
    except ValueError:
        page_num = 1
    clean_ticker = ticker.strip().upper()
    clean_cat = categoria.strip()
    only_unread = nao_lidos == "1"
    report = events.events_report(
        session,
        ticker_filter=clean_ticker,
        category_filter=clean_cat,
        only_unread=only_unread,
        page=page_num,
    )
    if request.headers.get("HX-Target") == "eventos-more":
        return templates.TemplateResponse(
            request,
            "partials/eventos_items.html",
            {
                "ev": report,
                "ticker": clean_ticker,
                "categoria": clean_cat,
                "nao_lidos": only_unread,
                "oob_counter": True,
            },
        )
    ctx = _base_context(request, session, "eventos")
    ctx.update(
        {
            "ev": report,
            "ticker": clean_ticker,
            "categoria": clean_cat,
            "nao_lidos": only_unread,
            "oob_counter": False,
        }
    )
    return templates.TemplateResponse(request, "eventos.html", ctx)


@router.post("/eventos/atualizar", response_class=HTMLResponse)
def eventos_atualizar(request: Request) -> HTMLResponse:
    """Dispara a sincronização de documentos da CVM (IPE) em background.

    Args:
        request: Requisição HTTP recebida.
    Returns:
        Resultado da operação.
    """
    state = jobs.trigger(
        "events", scheduler.run_events_job, "Baixando documentos oficiais CVM..."
    )
    return templates.TemplateResponse(
        request, "partials/job_status.html", {"job": state}
    )


@router.post("/eventos/{event_id}/lido")
def eventos_toggle_lido(event_id: int, session: SessionDep) -> Response:
    """Marca ou desmarca um evento como lido.

    Args:
        event_id: Identificador único do evento.
        session: Sessão ativa do banco de dados.
    Returns:
        Resultado da operação.
    """
    if events.toggle_read(session, event_id) is None:
        raise HTTPException(status_code=404, detail="Evento não encontrado")
    return Response(headers={"HX-Refresh": "true"})


@router.post("/eventos/marcar-todos-lidos")
def eventos_marcar_todos_lidos(session: SessionDep) -> Response:
    """Marca todos os eventos não lidos como lidos.

    Args:
        session: Sessão do banco de dados.

    Returns:
        Resposta HTMX solicitando atualização da tela.
    """
    unread = session.exec(
        select(MarketEvent).where(col(MarketEvent.is_read).is_(False))
    ).all()
    for ev_item in unread:
        ev_item.is_read = True
        session.add(ev_item)
    if unread:
        session.commit()
    return Response(headers={"HX-Refresh": "true"})


@router.post("/eventos/{event_id}/resumir")
def eventos_resumir(event_id: int, session: SessionDep) -> Response:
    """Gera resumo sob demanda via IA (quando GEMINI_API_KEY configurada).

    Args:
        event_id: Identificador único do evento.
        session: Sessão ativa do banco de dados.
    Returns:
        Resultado da operação.
    """
    if events.summarize_by_id(session, event_id) is None:
        raise HTTPException(status_code=404, detail="Evento não encontrado")
    return Response(headers={"HX-Refresh": "true"})


@router.get("/eventos/{event_id}/documento")
def eventos_documento(event_id: int, session: SessionDep) -> Response:
    """Serve o documento CVM inline com Content-Type corrigido (PDF/ZIP/XML).

    A CVM frequentemente responde ``Content-Type: text/html`` para PDFs reais,
    fazendo navegadores abrirem texto/XML ilegível. Documentos do Fundos.NET
    (FIIs) já são servidos corretamente e seguem via redirect direto.

    Args:
        event_id: Identificador único do evento no banco.
        session: Sessão ativa do banco de dados.

    Returns:
        Resposta HTTP inline (``application/pdf`` ou HTML legível) ou redirect.
    """
    ev = session.get(MarketEvent, event_id)
    if ev is None or not ev.document_url:
        raise HTTPException(status_code=404, detail="Documento não encontrado")

    if not events.is_cvm_document_url(ev.document_url):
        return RedirectResponse(url=ev.document_url, status_code=302)

    try:
        raw = events.fetch_event_document(ev.document_url)
    except (httpx.HTTPError, ValueError, OSError):
        logger.warning(
            "Falha ao baixar documento CVM %s (evento %d); redirecionando.",
            ev.ticker,
            event_id,
        )
        return RedirectResponse(url=ev.document_url, status_code=302)

    payload, media_type, filename = events.prepare_event_document_response(
        raw,
        filename_hint=f"{ev.ticker}_{ev.protocol}",
        title=f"{ev.ticker} — {ev.subject}",
    )
    return Response(
        content=payload,
        media_type=media_type,
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/aporte", response_class=HTMLResponse)
def aporte_page(request: Request, session: SessionDep) -> HTMLResponse:
    """Página dedicada de simulação de aporte.

    Args:
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
    Returns:
        Resultado da operação.
    """
    ctx = _base_context(request, session, "dashboard")
    ctx["default_amount"] = int(DEFAULT_CONTRIBUTION)
    return templates.TemplateResponse(request, "aporte.html", ctx)


@router.post("/aporte/simular", response_class=HTMLResponse)
def aporte_simular(
    request: Request, session: SessionDep, valor: Annotated[str, Form()]
) -> HTMLResponse:
    """Calcula o plano de aporte e devolve o fragmento HTML.

    Args:
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
        valor: Valor monetário informado pelo usuário.
    Returns:
        Resultado da operação.
    """
    try:
        amount = _parse_number(valor)
        if amount <= 0:
            raise ValueError("O valor do aporte deve ser maior que zero.")
        classes, assets = portfolio.to_engine_inputs(session)
        plan = plan_contribution(amount, classes, assets)
    except ValueError as exc:
        return _html_error(str(exc))
    return templates.TemplateResponse(
        request,
        "partials/plan.html",
        {
            "plan": plan,
            "plan_snapshot": _serialize_plan_snapshot(plan),
            "oob_priorities": True,
        },
    )


@router.post("/aporte/aplicar", response_class=HTMLResponse)
def aporte_aplicar(
    session: SessionDep,
    valor: Annotated[str, Form()],
    snapshot: Annotated[str | None, Form()] = None,
) -> HTMLResponse:
    """Aplica o plano de aporte calculado diretamente nas posições da carteira.

    Args:
        session: Sessão ativa do banco de dados.
        valor: Valor monetário informado pelo usuário.
        snapshot: Snapshot JSON opcional do plano simulado.
    Returns:
        Resultado da operação.
    """
    try:
        amount = _parse_number(valor)
        if amount <= 0:
            raise ValueError("O valor do aporte deve ser maior que zero.")
        if snapshot and snapshot.strip():
            plan = _deserialize_plan_snapshot(snapshot, amount)
        else:
            classes, assets = portfolio.to_engine_inputs(session)
            plan = plan_contribution(amount, classes, assets)
    except ValueError as exc:
        return _html_error(str(exc))
    count = portfolio.apply_contribution_plan(session, plan)
    if count > 0:
        analytics.clear_risk_cache()
        performance.clear_performance_cache()
    return HTMLResponse(
        f'<span class="text-xs text-sage">'
        f"{count} ativos atualizados na carteira!</span>",
        headers={"HX-Refresh": "true"},
    )


_VALID_RF_INDEXERS = frozenset({"CDI", "IPCA", "PRE"})


@dataclass
class _AssetPatchForm:
    """Campos editáveis inline ou via drawer de um ativo (RV e Renda Fixa)."""

    asset_class_id: str | None = None
    asset_type: str | None = None
    status: str | None = None
    weight: str | None = None
    price_ceiling: str | None = None
    segment: str | None = None
    principal_cost: str | None = None
    rf_indexer: str | None = None
    rf_rate_pct: str | None = None
    rf_start_date: str | None = None
    refresh: str | None = None


def _form_str(form: FormData, key: str) -> str | None:
    raw = form.get(key)
    return raw if isinstance(raw, str) else None


async def _get_asset_patch_form(request: Request) -> _AssetPatchForm:
    """Extrai campos editáveis inline do formulário de um ativo."""
    form = await request.form()
    return _AssetPatchForm(
        asset_class_id=_form_str(form, "asset_class_id"),
        asset_type=_form_str(form, "asset_type"),
        status=_form_str(form, "status"),
        weight=_form_str(form, "weight"),
        price_ceiling=_form_str(form, "price_ceiling"),
        segment=_form_str(form, "segment"),
        principal_cost=_form_str(form, "principal_cost"),
        rf_indexer=_form_str(form, "rf_indexer"),
        rf_rate_pct=_form_str(form, "rf_rate_pct"),
        rf_start_date=_form_str(form, "rf_start_date"),
        refresh=_form_str(form, "refresh"),
    )


def _apply_rf_patch(asset: Asset, form: _AssetPatchForm) -> None:
    """Valida e aplica metadados editáveis de Renda Fixa em um ativo."""
    if form.principal_cost is not None:
        if form.principal_cost.strip():
            parsed_cost = _parse_number(form.principal_cost)
            if parsed_cost < 0:
                raise ValueError("O custo aplicado de RF não pode ser negativo.")
            asset.principal_cost = round(parsed_cost, 2)
        else:
            asset.principal_cost = None
    if form.rf_indexer is not None:
        clean_idx = form.rf_indexer.strip().upper()
        if not clean_idx:
            asset.rf_indexer = None
        elif clean_idx not in _VALID_RF_INDEXERS:
            raise ValueError("Indexador RF inválido (use CDI, IPCA ou PRE).")
        else:
            asset.rf_indexer = clean_idx
    if form.rf_rate_pct is not None:
        if form.rf_rate_pct.strip():
            parsed_rate = _parse_number(form.rf_rate_pct)
            if parsed_rate < 0:
                raise ValueError("A taxa do indexador RF não pode ser negativa.")
            asset.rf_rate_pct = round(parsed_rate, 4)
        else:
            asset.rf_rate_pct = None
    if form.rf_start_date is not None:
        raw_dt = form.rf_start_date.strip()
        if not raw_dt:
            asset.rf_start_date = None
        else:
            try:
                asset.rf_start_date = date.fromisoformat(raw_dt)
            except ValueError as exc:
                raise ValueError(
                    "Data inicial de RF inválida (use AAAA-MM-DD)."
                ) from exc


@router.get("/ativos/{asset_id}/drawer", response_class=HTMLResponse)
def asset_drawer(
    asset_id: int,
    request: Request,
    session: SessionDep,
) -> HTMLResponse:
    """Retorna o drawer HTMX para configurar um ativo a partir de /estatisticas.

    Args:
        asset_id: Identificador único do ativo.
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.

    Returns:
        Fragmento HTML do drawer lateral de edição.
    """
    asset = session.get(Asset, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="Ativo não encontrado")
    classes = portfolio.load(session)[0]
    rf_audit = (
        benchmarks.audit_fixed_income_position(
            gross_balance=asset.value,
            principal_cost=asset.principal_cost,
            ticker=asset.ticker,
            segment=asset.segment,
            start_date=asset.rf_start_date,
        )
        if asset.divisible
        else None
    )
    return templates.TemplateResponse(
        request,
        "partials/asset_drawer.html",
        {
            "asset": asset,
            "classes": classes,
            "asset_types": list(AssetType),
            "statuses": list(AssetStatus),
            "rf_audit": rf_audit,
        },
    )


@router.post("/ativos/{asset_id}")
def update_asset(
    asset_id: int,
    session: SessionDep,
    form: Annotated[_AssetPatchForm, Depends(_get_asset_patch_form)],
) -> Response:
    """Edição inline ou via drawer de um ativo; devolve toast HTMX.

    Args:
        asset_id: Identificador único do ativo.
        session: Sessão ativa do banco de dados.
        form: Dados validados do formulário.
    Returns:
        Resultado da operação.
    """
    asset = session.get(Asset, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="Ativo não encontrado")
    try:
        if form.asset_class_id is not None and form.asset_class_id.strip():
            cid = int(form.asset_class_id)
            target_cls = session.get(AssetClass, cid)
            if target_cls is None:
                raise ValueError("Sub-meta / classe selecionada não existe.")
            asset.asset_class_id = cid
        if form.asset_type is not None and form.asset_type.strip():
            asset.asset_type = AssetType(form.asset_type.strip().lower())
        if form.status is not None:
            asset.status = AssetStatus(form.status)
        if form.weight is not None and form.weight.strip():
            parsed_weight = _parse_number(form.weight)
            if parsed_weight < 0:
                raise ValueError("O peso do ativo não pode ser negativo.")
            asset.weight = parsed_weight
        if form.price_ceiling is not None:
            if form.price_ceiling.strip():
                parsed_ceiling = _parse_number(form.price_ceiling)
                if parsed_ceiling < 0:
                    raise ValueError("O preço teto não pode ser negativo.")
                asset.price_ceiling = parsed_ceiling
            else:
                asset.price_ceiling = None
        if form.segment is not None:
            asset.segment = form.segment.strip()
        if asset.divisible:
            _apply_rf_patch(asset, form)
    except ValueError as exc:
        return _html_error(str(exc))
    session.add(asset)
    session.commit()
    analytics.clear_risk_cache()
    performance.clear_performance_cache()
    toast_payload = json.dumps(
        {
            "midas:toast": {
                "message": f"{asset.ticker} atualizado.",
                "variant": "success",
            }
        },
        ensure_ascii=True,
    )
    if form.refresh == "1":
        return Response(
            status_code=200,
            headers={"HX-Refresh": "true", "HX-Trigger": toast_payload},
        )
    return Response(status_code=204, headers={"HX-Trigger": toast_payload})


@router.post("/renda-fixa/recalcular", response_class=HTMLResponse)
def recalcular_renda_fixa(request: Request) -> HTMLResponse:
    """Dispara o recálculo de saldos de Renda Fixa via CDI (BCB SGS 12).

    Args:
        request: Requisição HTTP recebida.

    Returns:
        Fragmento HTMX de acompanhamento do progresso do job.
    """
    state = jobs.trigger(
        "rf_cdi",
        scheduler.run_rf_recalc_job,
        "Recalculando Renda Fixa via CDI (BCB SGS 12)...",
    )
    return templates.TemplateResponse(
        request, "partials/job_status.html", {"job": state}
    )


@dataclass
class _MetaTreeNode:
    """Nó da árvore hierárquica de metas para renderização em /metas."""

    cls: AssetClass
    depth: int
    eff_target_pct: float
    asset_count: int
    child_sum_pct: float | None
    suggested_cap_label: str
    children: list["_MetaTreeNode"]


def _build_metas_tree(
    classes: list[AssetClass], assets: list[Asset]
) -> list[_MetaTreeNode]:
    by_id = {c.id: c for c in classes if c.id is not None}
    children_map: dict[int, list[AssetClass]] = {}
    roots: list[AssetClass] = []
    for c in classes:
        if c.parent_id is not None and c.parent_id in by_id:
            children_map.setdefault(c.parent_id, []).append(c)
        else:
            roots.append(c)

    counts: dict[int, int] = {}
    for a in assets:
        counts[a.asset_class_id] = counts.get(a.asset_class_id, 0) + 1

    def _cap_hint(eff_target: float) -> str:
        if eff_target <= 0:
            return "Peso 0% (sem aporte)"
        # Regra anti-pulverização: posição mínima >= ~1,5% da carteira e janela 4-15
        min_pos = max(1, min(6, round(eff_target / 8.0)))
        max_pos = max(min_pos, min(15, int(eff_target / 2.0) or 1))
        per_asset = eff_target / max_pos
        return f"Cap sugerido: {min_pos}–{max_pos} ativos (~{per_asset:.1f}%/ativo)"

    def _make_node(
        cls: AssetClass, depth: int, parent_eff: float | None
    ) -> _MetaTreeNode:
        eff = (
            cls.target_pct
            if parent_eff is None
            else parent_eff * cls.target_pct / 100.0
        )
        ch_classes = children_map.get(cls.id or -1, [])
        ch_nodes = [_make_node(ch, depth + 1, eff) for ch in ch_classes]
        child_sum = (
            round(sum(ch.target_pct for ch in ch_classes), 1) if ch_classes else None
        )
        return _MetaTreeNode(
            cls=cls,
            depth=depth,
            eff_target_pct=round(eff, 2),
            asset_count=counts.get(cls.id or -1, 0),
            child_sum_pct=child_sum,
            suggested_cap_label=_cap_hint(eff),
            children=ch_nodes,
        )

    return [_make_node(r, 0, None) for r in roots]


_METAS_PRESETS: list[dict[str, object]] = [
    {
        "id": "ward_macro",
        "label": "Ward Macro por Exposição",
        "desc": (
            "Equilíbrio global 40% Brasil RV · 25% Exterior · 20% FIIs · 15% Liquidez."
        ),
        "targets": {
            "Ações": 40.0,
            "ETFs": 25.0,
            "Exterior": 25.0,
            "FIIs": 20.0,
            "Renda Fixa": 15.0,
        },
    },
    {
        "id": "fiis_split",
        "label": "FIIs Papel / Tijolo",
        "desc": (
            "Base defensiva em Renda Fixa/Ações com sub-pesos para renda imobiliária."
        ),
        "targets": {
            "Ações": 35.0,
            "FIIs": 35.0,
            "Tijolo": 60.0,
            "Papel": 40.0,
            "ETFs": 15.0,
            "Renda Fixa": 15.0,
        },
    },
    {
        "id": "besst_core",
        "label": "Ações BESST / Core-Satellite",
        "desc": "Núcleo concentrado em ações perenes (8–15) e colchão tático.",
        "targets": {
            "Ações": 50.0,
            "FIIs": 20.0,
            "ETFs": 15.0,
            "Renda Fixa": 15.0,
        },
    },
]


@router.get("/metas", response_class=HTMLResponse)
def metas_page(
    request: Request,
    session: SessionDep,
    aba: str = "metas",
    agrupamento: str = "b3",
) -> HTMLResponse:
    """Edição hierárquica de metas/sub-metas ou configuração completa de ativos.

    Args:
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
        aba: Aba ativa (``metas`` ou ``ativos``).
        agrupamento: Modo de agrupamento visual (``b3`` ou ``economica``).
    Returns:
        Página ``metas.html`` com árvore de metas e painel de ativos.
    """
    ensure_classes(session)
    classes, assets = portfolio.load(session)
    active_aba = "ativos" if aba == "ativos" else "metas"
    active_grouping = "economica" if agrupamento == "economica" else "b3"
    class_map = {c.id: c.name for c in classes if c.id is not None}
    rf_audits = {
        a.id: benchmarks.audit_fixed_income_position(
            gross_balance=a.value,
            principal_cost=a.principal_cost,
            ticker=a.ticker,
            segment=a.segment,
            start_date=a.rf_start_date,
        )
        for a in assets
        if a.divisible and a.id is not None
    }
    ctx = _base_context(request, session, "metas")
    ctx.update(
        {
            "classes": classes,
            "assets": sorted(assets, key=lambda item: item.ticker),
            "class_map": class_map,
            "tree_nodes": _build_metas_tree(classes, assets),
            "root_sum_pct": round(
                sum(c.target_pct for c in classes if c.parent_id is None), 1
            ),
            "has_hierarchy": any(c.parent_id is not None for c in classes),
            "band_modes": list(BandMode),
            "asset_types": list(AssetType),
            "statuses": list(AssetStatus),
            "rf_audits": rf_audits,
            "metas_aba": active_aba,
            "agrupamento": active_grouping,
            "presets": _METAS_PRESETS,
            "presets_json": json.dumps(_METAS_PRESETS, ensure_ascii=True),
        }
    )
    return templates.TemplateResponse(request, "metas.html", ctx)


@router.post("/metas/submeta", response_model=None)
def metas_add_submeta(
    session: SessionDep,
    form: Annotated[FormData, Depends(_get_raw_form)],
) -> Response:
    """Cria uma nova classe ou sub-meta hierárquica (até 3 níveis).

    Args:
        session: Sessão ativa do banco de dados.
        form: Dados do formulário com ``name``, ``parent_id`` e ``target_pct``.

    Returns:
        Redirecionamento para ``/metas`` ou erro HTML 422.
    """
    raw_name = (_form_str(form, "name") or "").strip()
    raw_parent = (_form_str(form, "parent_id") or "").strip()
    raw_target = (_form_str(form, "target_pct") or "0").strip()
    raw_band = (_form_str(form, "band_pp") or "5").strip()
    raw_mode = (_form_str(form, "band_mode") or "pp").strip()

    if not raw_name:
        return _html_error("Informe um nome válido para a sub-meta.")
    existing = session.exec(
        select(AssetClass).where(AssetClass.name == raw_name)
    ).first()
    if existing is not None:
        return _html_error(f"Já existe uma classe ou sub-meta com nome '{raw_name}'.")

    parent_id: int | None = None
    if raw_parent:
        try:
            parent_id = int(raw_parent)
        except ValueError:
            return _html_error("Classe pai inválida.")
        parent_obj = session.get(AssetClass, parent_id)
        if parent_obj is None:
            return _html_error("Classe pai não encontrada.")
        depth = 1
        cursor = parent_obj
        while cursor.parent_id is not None and depth < 5:
            next_p = session.get(AssetClass, cursor.parent_id)
            if next_p is None:
                break
            cursor = next_p
            depth += 1
        if depth >= 3:
            return _html_error("Limite máximo de 3 níveis na árvore de metas atingido.")

    try:
        target_val = _parse_number(raw_target or "0")
        band_val = _parse_number(raw_band or "5")
        if target_val < 0 or band_val < 0:
            raise ValueError("Meta e banda não podem ser negativas.")
        mode_val = BandMode(raw_mode)
    except ValueError as exc:
        return _html_error(str(exc))

    classes_all = portfolio.load(session)[0]
    next_order = max((c.sort_order for c in classes_all), default=0) + 1
    sub = AssetClass(
        name=raw_name,
        parent_id=parent_id,
        target_pct=target_val,
        band_pp=band_val,
        band_down_pp=band_val,
        band_up_pp=band_val,
        band_mode=mode_val,
        sort_order=next_order,
    )
    session.add(sub)
    session.commit()
    analytics.clear_risk_cache()
    performance.clear_performance_cache()
    return RedirectResponse("/metas?ok=1", status_code=303)


@router.delete("/metas/submeta/{class_id}", response_model=None)
def metas_delete_submeta(class_id: int, session: SessionDep) -> Response:
    """Exclui uma sub-meta vazia (sem ativos nem filhos vinculados).

    Args:
        class_id: Identificador único da classe/sub-meta.
        session: Sessão ativa do banco de dados.

    Returns:
        Resposta HTMX com refresh ou erro HTML 422 caso tenha vínculos.
    """
    target = session.get(AssetClass, class_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Sub-meta não encontrada")
    has_child = (
        session.exec(
            select(AssetClass.id).where(AssetClass.parent_id == class_id).limit(1)
        ).first()
        is not None
    )
    if has_child:
        return _html_error("Exclua ou mova os nós filhos antes de remover este grupo.")
    has_asset = (
        session.exec(
            select(Asset.id).where(Asset.asset_class_id == class_id).limit(1)
        ).first()
        is not None
    )
    if has_asset:
        return _html_error(
            "Realoque os ativos vinculados em 'Configurar Ativos' antes de excluir."
        )
    name = target.name
    session.delete(target)
    session.commit()
    analytics.clear_risk_cache()
    performance.clear_performance_cache()
    return _toast_refresh_response(f"Sub-meta '{name}' removida.")


@router.post("/metas", response_model=None)
def metas_save(
    session: SessionDep,
    form: Annotated[FormData, Depends(_get_raw_form)],
) -> Response:
    """Salva metas e bandas (planas ou em árvore hierárquica).

    Args:
        session: Sessão ativa do banco de dados.
        form: Dados do formulário enviado.
    Returns:
        Resultado da operação.
    """
    classes = portfolio.load(session)[0]
    try:
        for asset_class in classes:
            target = form.get(f"target_{asset_class.id}")
            band = form.get(f"band_{asset_class.id}")
            down = form.get(f"down_{asset_class.id}") or form.get(
                f"band_down_{asset_class.id}"
            )
            up = form.get(f"up_{asset_class.id}") or form.get(
                f"band_up_{asset_class.id}"
            )
            mode = form.get(f"mode_{asset_class.id}")
            if isinstance(target, str) and target.strip():
                parsed_target = _parse_number(target)
                if parsed_target < 0:
                    raise ValueError("A meta percentual não pode ser negativa.")
                asset_class.target_pct = parsed_target
            has_asym = (isinstance(down, str) and bool(down.strip())) or (
                isinstance(up, str) and bool(up.strip())
            )
            if has_asym:
                if isinstance(down, str) and down.strip():
                    parsed_down = _parse_number(down)
                    if parsed_down < 0:
                        raise ValueError("A banda inferior não pode ser negativa.")
                    asset_class.band_down_pp = parsed_down
                    asset_class.band_pp = parsed_down
                if isinstance(up, str) and up.strip():
                    parsed_up = _parse_number(up)
                    if parsed_up < 0:
                        raise ValueError("A banda superior não pode ser negativa.")
                    asset_class.band_up_pp = parsed_up
            elif isinstance(band, str) and band.strip():
                parsed_band = _parse_number(band)
                if parsed_band < 0:
                    raise ValueError("A banda de tolerância não pode ser negativa.")
                asset_class.band_pp = parsed_band
                asset_class.band_down_pp = parsed_band
                asset_class.band_up_pp = parsed_band
            if isinstance(mode, str) and mode.strip():
                asset_class.band_mode = BandMode(mode)
            session.add(asset_class)
    except ValueError as exc:
        return _html_error(str(exc))
    session.commit()
    analytics.clear_risk_cache()
    performance.clear_performance_cache()

    by_parent: dict[int | None, list[AssetClass]] = {}
    for cls in classes:
        by_parent.setdefault(cls.parent_id, []).append(cls)
    warn_sum = any(
        abs(sum(item.target_pct for item in grp) - 100.0) > 0.1
        for grp in by_parent.values()
        if grp
    )
    if warn_sum:
        return RedirectResponse("/metas?ok=1&warn=soma", status_code=303)
    return RedirectResponse("/metas?ok=1", status_code=303)


@router.get("/importar", response_class=HTMLResponse)
def importar_page(request: Request, session: SessionDep) -> HTMLResponse:
    """Formulário de importação da planilha.

    Args:
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
    Returns:
        Resultado da operação.
    """
    ctx = _base_context(request, session, "importar")
    ctx["pluggy"] = pluggy.get_webhook_status()
    ctx["ai_enabled"] = ai_provider.is_ai_enabled()
    ctx["daily_briefing"] = briefing.get_latest_briefing(session)
    return templates.TemplateResponse(request, "importar.html", ctx)


_MAX_IMPORT_BYTES = 15 * 1024 * 1024


@router.post("/importar", response_class=HTMLResponse)
def importar(
    request: Request, session: SessionDep, arquivo: UploadFile
) -> HTMLResponse:
    """Importa a carteira via CSV (Investidor10) ou Excel da B3 (.xlsx).

    Args:
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
        arquivo: Arquivo CSV ou XLSX enviado para importação.

    Returns:
        Página HTML com o resumo da importação ou mensagem de erro.
    """
    raw = arquivo.file.read(_MAX_IMPORT_BYTES + 1)
    ctx = _base_context(request, session, "importar")
    ctx["pluggy"] = pluggy.get_webhook_status()
    if len(raw) > _MAX_IMPORT_BYTES:
        ctx["error_msg"] = "Arquivo excede o limite de 15 MB."
        return templates.TemplateResponse(
            request, "importar.html", ctx, status_code=422
        )
    try:
        count, source = import_portfolio_file(session, raw, arquivo.filename or "")
    except ValueError as exc:
        ctx["error_msg"] = str(exc)
        return templates.TemplateResponse(
            request, "importar.html", ctx, status_code=422
        )
    ctx = _base_context(request, session, "importar")
    ctx["pluggy"] = pluggy.get_webhook_status()
    ctx["msg"] = f"{count} ativos importados/atualizados. ({source})"
    return templates.TemplateResponse(request, "importar.html", ctx)


_MAX_LEDGER_UPLOAD_BYTES = _MAX_IMPORT_BYTES


@router.post("/importar/ledger", response_class=HTMLResponse)
def importar_ledger(
    request: Request, session: SessionDep, arquivo: UploadFile
) -> HTMLResponse:
    """Importa extratos B3 (Movimentação ou Negociação .xlsx/.csv) para o Ledger.

    Args:
        request: Requisição HTTP recebida.
        session: Sessão ativa do banco de dados.
        arquivo: Arquivo ``.xlsx``, ``.csv`` ou ``.txt`` enviado pelo usuário.

    Returns:
        Página ``importar.html`` com resumo da importação ou erro amigável (422).
    """
    raw = arquivo.file.read(_MAX_LEDGER_UPLOAD_BYTES + 1)
    ctx = _base_context(request, session, "importar")
    ctx["pluggy"] = pluggy.get_webhook_status()
    if not raw:
        ctx["ledger_error"] = (
            "Selecione um arquivo de extrato B3 (.xlsx ou .csv) antes de importar."
        )
        return templates.TemplateResponse(
            request, "importar.html", ctx, status_code=422
        )
    if len(raw) > _MAX_LEDGER_UPLOAD_BYTES:
        ctx["ledger_error"] = "Arquivo excede o limite de 15 MB."
        return templates.TemplateResponse(
            request, "importar.html", ctx, status_code=422
        )

    try:
        result = import_b3_ledger_file(session, raw, arquivo.filename or "")
    except ValueError as exc:
        ctx["ledger_error"] = str(exc)
        return templates.TemplateResponse(
            request, "importar.html", ctx, status_code=422
        )

    ctx = _base_context(request, session, "importar")
    ctx["pluggy"] = pluggy.get_webhook_status()
    ctx["ledger_summary"] = result
    return templates.TemplateResponse(request, "importar.html", ctx)


@router.post("/cotacoes/atualizar", response_class=HTMLResponse)
def atualizar_cotacoes(request: Request) -> HTMLResponse:
    """Dispara a atualização de cotações em background.

    Args:
        request: Requisição HTTP recebida.
    Returns:
        Resultado da operação.
    """
    state = jobs.trigger(
        "quotes", scheduler.run_quotes_job, "Buscando cotações na B3..."
    )
    return templates.TemplateResponse(
        request, "partials/job_status.html", {"job": state}
    )


@router.post("/briefing/atualizar", response_class=HTMLResponse)
def briefing_atualizar(request: Request) -> HTMLResponse:
    """Dispara a geração sob demanda do briefing diário da carteira via IA.

    Args:
        request: Requisição HTTP recebida.

    Returns:
        Fragmento HTMX de acompanhamento do progresso do job.
    """
    if not ai_provider.is_ai_enabled():
        return _html_error(
            "Configure COLAB_MANAGER_URL ou GEMINI_API_KEY antes de gerar o briefing."
        )
    state = jobs.trigger(
        "daily_briefing",
        scheduler.run_daily_briefing_job,
        "Gerando briefing diário da carteira (IA)...",
    )
    return templates.TemplateResponse(
        request, "partials/job_status.html", {"job": state}
    )


def pluggy_sincronizar(request: Request) -> HTMLResponse:
    """Dispara a sincronização Open Finance (Pluggy -> Ledger/Carteira) em background.

    Args:
        request: Requisição HTTP recebida.

    Returns:
        Fragmento HTMX de acompanhamento do progresso do job.
    """
    if not config.is_pluggy_enabled() or pluggy.resolve_item_id() is None:
        return _html_error(
            "Configure PLUGGY_CLIENT_ID, PLUGGY_CLIENT_SECRET e PLUGGY_ITEM_ID "
            "antes de sincronizar."
        )
    state = jobs.trigger(
        "pluggy_sync",
        scheduler.run_pluggy_sync_job,
        "Sincronizando carteira e ledger via Pluggy...",
    )
    return templates.TemplateResponse(
        request, "partials/job_status.html", {"job": state}
    )
