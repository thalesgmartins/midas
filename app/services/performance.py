"""Relatórios auditáveis de performance (TWR, XIRR e proventos estilo Ward)."""

from __future__ import annotations

from datetime import date, timedelta

from sqlmodel import Session, col, select

from app.database.models import (
    IncomeEvent,
    PortfolioSnapshot,
    Transaction,
    TransactionType,
)
from app.services import analytics, benchmarks, metrics, portfolio


def build_income_report(
    session: Session,
    months: int = 12,
    ticker: str | None = None,
) -> dict[str, object]:
    """Agrega proventos líquidos efetivamente recebidos no ledger.

    Args:
        session: Sessão ativa do banco de dados.
        months: Janela de meses para filtro (0 retorna todo o histórico).
        ticker: Filtro opcional por código de ativo.

    Returns:
        Dicionário com totais, séries mensais, quebra por ticker e eventos.
    """
    stmt = select(IncomeEvent)
    if months > 0:
        cutoff = date.today() - timedelta(days=months * 31)
        stmt = stmt.where(IncomeEvent.pay_date >= cutoff)
    norm_ticker = ticker.strip().upper() if ticker else None
    if norm_ticker:
        stmt = stmt.where(IncomeEvent.ticker == norm_ticker)
    stmt = stmt.order_by(col(IncomeEvent.pay_date).desc(), col(IncomeEvent.id).desc())
    events = list(session.exec(stmt).all())

    by_month: dict[str, float] = {}
    by_ticker: dict[str, float] = {}
    by_type: dict[str, float] = {}
    total_net = 0.0

    for ev in events:
        total_net += ev.net_amount
        month_key = ev.pay_date.strftime("%Y-%m")
        by_month[month_key] = round(by_month.get(month_key, 0.0) + ev.net_amount, 2)
        by_ticker[ev.ticker] = round(by_ticker.get(ev.ticker, 0.0) + ev.net_amount, 2)
        tkey = ev.income_type.value
        by_type[tkey] = round(by_type.get(tkey, 0.0) + ev.net_amount, 2)

    monthly_series = [
        {"month": month, "net_amount_brl": val}
        for month, val in sorted(by_month.items())
    ]
    ticker_ranking = [
        {"ticker": tk, "net_amount_brl": val}
        for tk, val in sorted(by_ticker.items(), key=lambda item: -item[1])
    ]

    return {
        "total_net_brl": round(total_net, 2),
        "events_count": len(events),
        "monthly_avg_brl": (round(total_net / len(by_month), 2) if by_month else 0.0),
        "by_type_brl": by_type,
        "monthly": monthly_series,
        "by_ticker": ticker_ranking,
        "events": [
            {
                "id": ev.id,
                "pay_date": ev.pay_date.isoformat(),
                "ticker": ev.ticker,
                "income_type": ev.income_type.value,
                "net_amount_brl": round(ev.net_amount, 2),
                "source": ev.source,
                "notes": ev.notes,
            }
            for ev in events[:200]
        ],
    }


def build_performance_report(session: Session) -> dict[str, object]:
    """Calcula performance consolidada estilo Ward (XIRR real, TWR cotas e renda).

    Convenção contábil de fluxos (sem dupla contagem de proventos reinvestidos):
    - ``BUY`` e ``DEPOSIT``: fluxo negativo ``-(total_amount + fees)``.
    - ``SELL`` e ``WITHDRAW``: fluxo positivo ``+(total_amount - fees)``.
    - ``IncomeEvent``: fluxo positivo ``+net_amount``.
    - Patrimônio atual hoje: fluxo terminal positivo ``+total_value``.
    - Lucro total: ``patrimonio + resgates + proventos - aportes`` (``None``
      quando ``has_ledger`` é ``False``).

    Args:
        session: Sessão ativa do banco de dados.

    Returns:
        Dicionário com resumo patrimonial, auditorias XIRR/TWR/Drawdown e renda.
    """
    summary = portfolio.summary(session)
    current_value = round(summary.total, 2)

    txs = list(
        session.exec(
            select(Transaction).order_by(
                col(Transaction.trade_date), col(Transaction.id)
            )
        ).all()
    )
    incomes = list(
        session.exec(
            select(IncomeEvent).order_by(col(IncomeEvent.pay_date), col(IncomeEvent.id))
        ).all()
    )
    snapshots = list(
        session.exec(
            select(PortfolioSnapshot).order_by(col(PortfolioSnapshot.ref_date))
        ).all()
    )

    total_invested = 0.0
    total_withdrawn = 0.0
    total_fees = 0.0
    cash_flows: list[metrics.CashFlow] = []

    for tx in txs:
        total_fees += max(0.0, tx.fees)
        if tx.tx_type in (TransactionType.BUY, TransactionType.DEPOSIT):
            outflow = tx.total_amount + max(0.0, tx.fees)
            if outflow > 0:
                total_invested += outflow
                cash_flows.append(
                    metrics.CashFlow(ref_date=tx.trade_date, amount=-round(outflow, 4))
                )
        elif tx.tx_type in (TransactionType.SELL, TransactionType.WITHDRAW):
            inflow = max(0.0, tx.total_amount - max(0.0, tx.fees))
            if inflow > 0:
                total_withdrawn += inflow
                cash_flows.append(
                    metrics.CashFlow(ref_date=tx.trade_date, amount=round(inflow, 4))
                )

    total_income = 0.0
    for inc in incomes:
        if inc.net_amount > 0:
            total_income += inc.net_amount
            cash_flows.append(
                metrics.CashFlow(ref_date=inc.pay_date, amount=round(inc.net_amount, 4))
            )

    if current_value > 0:
        cash_flows.append(metrics.CashFlow(ref_date=date.today(), amount=current_value))

    xirr_audit: dict[str, object]
    try:
        xirr_audit = metrics.calculate_xirr(cash_flows).to_dict()
    except ValueError as exc:
        xirr_audit = metrics.MetricAudit(
            name="XIRR_TIR",
            value=None,
            unit="% a.a.",
            formula="sum(CF_i / (1 + r)^((t_i - t_0) / 365)) = 0",
            inputs={"cash_flows_count": len(cash_flows)},
            notes=str(exc),
        ).to_dict()

    twr_returns: list[float] = []
    quota_values: list[float] = [s.quota_value for s in snapshots if s.quota_value > 0]
    for prev_q, cur_q in zip(quota_values, quota_values[1:], strict=False):
        if prev_q > 0:
            twr_returns.append(cur_q / prev_q - 1.0)

    twr_audit = metrics.calculate_twr(twr_returns).to_dict()
    dd_audit = metrics.calculate_max_drawdown(quota_values).to_dict()

    has_ledger = bool(txs or incomes)
    net_pocket_invested = round(total_invested - total_withdrawn - total_income, 2)
    total_profit: float | None = (
        round(current_value + total_withdrawn + total_income - total_invested, 2)
        if has_ledger
        else None
    )
    simple_return_pct = (
        round((total_profit / net_pocket_invested) * 100.0, 2)
        if total_profit is not None and net_pocket_invested > 0
        else None
    )

    income_12m = build_income_report(session, months=12)
    monthly_flows = _build_monthly_flow_series(txs, incomes)
    start_ref = (
        txs[0].trade_date if txs else (snapshots[0].ref_date if snapshots else None)
    )
    bench_report = analytics.compute_benchmarks_report(session, start_date=start_ref)
    cdi_cached = bool(
        benchmarks.load_cached_daily_rates(session, benchmarks.CDI_TICKER)
    )
    risk_free_source = "bcb_sgs_12_cdi" if cdi_cached else "default_fallback_10.5pct"

    return {
        "has_ledger": has_ledger,
        "risk_free_source": risk_free_source,
        "benchmarks": bench_report,
        "summary": {
            "current_value_brl": current_value,
            "total_invested_brl": round(total_invested, 2),
            "total_withdrawn_brl": round(total_withdrawn, 2),
            "total_income_received_brl": round(total_income, 2),
            "total_fees_brl": round(total_fees, 2),
            "net_pocket_invested_brl": net_pocket_invested,
            "total_profit_brl": total_profit,
            "simple_return_on_net_invested_pct": simple_return_pct,
            "transactions_count": len(txs),
            "income_events_count": len(incomes),
            "snapshots_count": len(snapshots),
            "first_transaction_date": txs[0].trade_date.isoformat() if txs else None,
            "last_transaction_date": txs[-1].trade_date.isoformat() if txs else None,
        },
        "ward_style_audits": {
            "xirr_tir": xirr_audit,
            "twr_quota": twr_audit,
            "max_drawdown_quota": dd_audit,
        },
        "income_12m": {
            "total_net_brl": income_12m["total_net_brl"],
            "monthly_avg_brl": income_12m["monthly_avg_brl"],
            "by_type_brl": income_12m["by_type_brl"],
            "monthly": income_12m["monthly"],
        },
        "monthly_flows": monthly_flows,
        "quota_curve": [
            {
                "date": snap.ref_date.isoformat(),
                "total_value_brl": round(snap.total_value, 2),
                "net_flow_brl": round(snap.net_flow, 2),
                "quota": round(snap.quota_value, 6),
                "income_received_brl": round(snap.income_received, 2),
            }
            for snap in snapshots[-365:]
        ],
    }


def _build_monthly_flow_series(
    txs: list[Transaction],
    incomes: list[IncomeEvent],
) -> list[dict[str, object]]:
    """Agrega aportes, resgates, proventos e capital acumulado mês a mês."""
    buckets: dict[str, dict[str, float]] = {}

    def _bucket(month_key: str) -> dict[str, float]:
        if month_key not in buckets:
            buckets[month_key] = {
                "invested": 0.0,
                "withdrawn": 0.0,
                "income": 0.0,
            }
        return buckets[month_key]

    for tx in txs:
        b = _bucket(tx.trade_date.strftime("%Y-%m"))
        if tx.tx_type in (TransactionType.BUY, TransactionType.DEPOSIT):
            b["invested"] += tx.total_amount + max(0.0, tx.fees)
        elif tx.tx_type in (TransactionType.SELL, TransactionType.WITHDRAW):
            b["withdrawn"] += max(0.0, tx.total_amount - max(0.0, tx.fees))

    for inc in incomes:
        b = _bucket(inc.pay_date.strftime("%Y-%m"))
        b["income"] += max(0.0, inc.net_amount)

    series: list[dict[str, object]] = []
    cumulative = 0.0
    for month in sorted(buckets):
        vals = buckets[month]
        invested = round(vals["invested"], 2)
        withdrawn = round(vals["withdrawn"], 2)
        income = round(vals["income"], 2)
        net_flow = round(invested - withdrawn, 2)
        cumulative = round(cumulative + net_flow, 2)
        series.append(
            {
                "month": month,
                "invested_brl": invested,
                "withdrawn_brl": withdrawn,
                "net_flow_brl": net_flow,
                "cumulative_net_brl": cumulative,
                "income_brl": income,
            }
        )
    return series
