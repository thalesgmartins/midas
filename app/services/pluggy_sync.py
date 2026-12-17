"""Sincronização automática Open Finance (Pluggy) -> Ledger e Carteira Midas."""

from __future__ import annotations

import logging
import math
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import httpx
from sqlmodel import Session, col, select

from app.database.models import (
    Asset,
    AssetClass,
    AssetType,
    IncomeEvent,
    PortfolioSnapshot,
    Transaction,
    TransactionType,
)
from app.services import analytics, ledger, performance, pluggy, portfolio, valuation
from app.services.importer import DEFAULT_SEGMENTS, ensure_classes

logger = logging.getLogger(__name__)
BRT = ZoneInfo("America/Sao_Paulo")


@dataclass(frozen=True)
class PluggySyncResult:
    """Resumo de uma execução de sincronização Pluggy -> Midas."""

    item_id: str
    investments_seen: int
    active_investments: int
    assets_updated: int
    assets_created: int
    transactions_added: int
    income_events_added: int
    snapshot_quota: float


def _fold(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in norm if not unicodedata.combining(ch)).lower().strip()


def _to_float(val: object) -> float:
    if val is None or isinstance(val, bool):
        return 0.0
    if isinstance(val, (int, float)):
        num = float(val)
        return num if math.isfinite(num) else 0.0
    try:
        num = float(str(val).strip())
    except ValueError:
        return 0.0
    return num if math.isfinite(num) else 0.0


def _resolve_fixed_income_ticker(
    inv: dict[str, object],
    existing_divisible: list[Asset],
) -> str:
    subtype = str(inv.get("subtype") or "RF").strip().upper()
    issuer = str(inv.get("issuer") or inv.get("name") or "Banco").strip()
    rate = _to_float(inv.get("rate"))
    rate_type = str(inv.get("rateType") or "").strip().upper()

    folded_issuer = _fold(issuer)
    folded_subtype = _fold(subtype)
    folded_rate_type = _fold(rate_type)
    rate_int = int(round(rate)) if rate > 0 else 0

    for asset in existing_divisible:
        ft = _fold(asset.ticker)
        matches_sub = folded_subtype in ft if folded_subtype else True
        matches_rate = (not folded_rate_type) or (folded_rate_type in ft)
        matches_bank = ("inter" in folded_issuer and "inter" in ft) or (
            folded_issuer[:6] in ft if len(folded_issuer) >= 6 else False
        )
        matches_rate_num = rate_int <= 0 or f"{rate_int}%" in ft or f"{rate_int}" in ft
        if matches_sub and matches_rate and matches_bank and matches_rate_num:
            return asset.ticker

    clean_issuer = issuer.replace("BANCO INTER S.A", "Inter").strip()
    if rate_int > 0 and rate_type:
        return f"{subtype} - {clean_issuer} - {rate_int}% {rate_type}"
    return f"{subtype} - {clean_issuer}"


def _resolve_investment_meta(
    inv: dict[str, object],
    existing_divisible: list[Asset],
) -> ledger.PluggyInvestmentMeta | None:
    p_type = str(inv.get("type") or "").strip().upper()
    p_subtype = str(inv.get("subtype") or "").strip().upper()
    code = str(inv.get("code") or "").strip().upper()

    if p_type == "FIXED_INCOME" or p_subtype in (
        "CDB",
        "LCI",
        "LCA",
        "TREASURY",
        "CRI",
        "CRA",
        "DEBENTURE",
    ):
        ticker = _resolve_fixed_income_ticker(inv, existing_divisible)
        return ledger.PluggyInvestmentMeta(
            ticker=ticker,
            class_name="Renda Fixa",
            divisible=True,
            pluggy_type=p_type,
            pluggy_subtype=p_subtype,
        )

    if not code:
        return None
    if p_subtype == "REAL_ESTATE_FUND":
        class_name = "FIIs"
    elif p_type == "ETF" or p_subtype == "ETF":
        class_name = "ETFs"
    elif p_subtype == "BDR":
        class_name = "BDRs"
    else:
        class_name = "Ações"

    return ledger.PluggyInvestmentMeta(
        ticker=code,
        class_name=class_name,
        divisible=False,
        pluggy_type=p_type,
        pluggy_subtype=p_subtype,
    )


def record_daily_snapshot(
    session: Session,
    ref_date: date | None = None,
) -> PortfolioSnapshot:
    """Grava ou atualiza o snapshot diário de patrimônio e cota base 100.

    Acumula fluxos operacionais e ``income_received`` desde o último snapshot
    anterior (``prev_snap.ref_date < data <= target_date``) e aplica o fluxo
    efetivo ``net_flow_eff = net_flow_operacional - income_received`` (alinhado
    a ``ledger.rebuild_portfolio_snapshots``): proventos não reinvestidos
    entram no retorno da cota, e proventos reinvestidos (``BUY``/``DEPOSIT``)
    têm o fluxo cancelado para evitar dupla contagem no TWR.

    Args:
        session: Sessão ativa do banco de dados.
        ref_date: Data civil do snapshot (usa a data atual em BRT se omitida).

    Returns:
        Instância persistida de ``PortfolioSnapshot``.
    """
    target_date = ref_date or datetime.now(BRT).date()
    summary = portfolio.summary(session)
    total_value = round(summary.total, 2)

    prev_snap = session.exec(
        select(PortfolioSnapshot)
        .where(PortfolioSnapshot.ref_date < target_date)
        .order_by(col(PortfolioSnapshot.ref_date).desc())
        .limit(1)
    ).first()

    if prev_snap is not None:
        tx_stmt = select(Transaction).where(
            Transaction.trade_date > prev_snap.ref_date,
            Transaction.trade_date <= target_date,
        )
        inc_stmt = select(IncomeEvent).where(
            IncomeEvent.pay_date > prev_snap.ref_date,
            IncomeEvent.pay_date <= target_date,
        )
    else:
        tx_stmt = select(Transaction).where(Transaction.trade_date == target_date)
        inc_stmt = select(IncomeEvent).where(IncomeEvent.pay_date == target_date)

    period_txs = list(session.exec(tx_stmt).all())
    net_flow = 0.0
    amort_total = 0.0
    for tx in period_txs:
        if tx.tx_type in (TransactionType.BUY, TransactionType.DEPOSIT):
            net_flow += tx.total_amount + max(0.0, tx.fees)
        elif tx.tx_type in (TransactionType.SELL, TransactionType.WITHDRAW):
            net_flow -= max(0.0, tx.total_amount - max(0.0, tx.fees))
        elif tx.tx_type == TransactionType.AMORTIZATION:
            amort_val = (
                tx.total_amount
                if tx.total_amount > 0
                else tx.quantity * max(0.0, tx.unit_price)
            )
            amort_total += max(0.0, amort_val)
    net_flow = round(net_flow, 2)

    period_incomes = list(session.exec(inc_stmt).all())
    income_received = round(sum(ev.net_amount for ev in period_incomes), 2)
    net_flow_eff = round(net_flow - income_received - amort_total, 2)

    if prev_snap is None:
        quota_val = 100.0
    else:
        quota_val = ledger.compute_next_quota(
            prev_value=prev_snap.total_value,
            prev_quota=prev_snap.quota_value,
            current_value=total_value,
            net_flow=net_flow_eff,
        )

    existing = session.exec(
        select(PortfolioSnapshot).where(PortfolioSnapshot.ref_date == target_date)
    ).first()
    now = datetime.now(UTC)
    if existing is None:
        snap = PortfolioSnapshot(
            ref_date=target_date,
            total_value=total_value,
            net_flow=net_flow_eff,
            quota_value=quota_val,
            income_received=income_received,
            created_at=now,
        )
    else:
        existing.total_value = total_value
        existing.net_flow = net_flow_eff
        existing.quota_value = quota_val
        existing.income_received = income_received
        snap = existing

    session.add(snap)
    session.commit()
    session.refresh(snap)
    return snap


def _ensure_class(
    session: Session, classes: dict[str, AssetClass], class_name: str
) -> int:
    if class_name not in classes:
        cls_obj = AssetClass(name=class_name, sort_order=99)
        session.add(cls_obj)
        session.flush()
        classes[class_name] = cls_obj
    cls_id = classes[class_name].id
    if cls_id is None:
        raise ValueError(f"Classe {class_name} sem id após flush.")
    return cls_id


def _reconcile_rv_position(
    session: Session,
    asset: Asset,
    pluggy_qty: float,
) -> None:
    """Reconcilia quantidade e preço médio de um ativo RV usando o ledger.

    Quando o ativo possui histórico no ledger com posição positiva, a quantidade
    do ledger prevalece sobre o saldo bruto retornado pela Pluggy — evitando
    duplicação de ações alugadas (BTC / custódia remunerada) reportadas em
    dobro por conectores Open Finance. Sem histórico ou com ledger zerado, usa
    ``pluggy_qty`` como fallback.

    Args:
        session: Sessão ativa do banco de dados.
        asset: Entidade ``Asset`` de renda variável a atualizar.
        pluggy_qty: Quantidade consolidada retornada pela API da Pluggy.
    """
    txs = list(
        session.exec(
            select(Transaction)
            .where(Transaction.ticker == asset.ticker)
            .order_by(col(Transaction.trade_date), col(Transaction.id))
        ).all()
    )
    if not txs:
        asset.quantity = round(pluggy_qty, 6)
        return

    entries = [
        ledger.LedgerEntry(
            trade_date=t.trade_date,
            tx_type=t.tx_type,
            quantity=t.quantity,
            unit_price=t.unit_price,
            total_amount=t.total_amount,
            fees=t.fees,
        )
        for t in txs
    ]
    calc = ledger.compute_position_from_ledger(entries)
    if calc.quantity > 0:
        if abs(calc.quantity - pluggy_qty) > 1e-4:
            logger.warning(
                "Divergência de quantidade em %s (Pluggy=%s vs Ledger=%s); "
                "usando quantidade do Ledger (possível aluguel/BTC).",
                asset.ticker,
                pluggy_qty,
                calc.quantity,
            )
        asset.quantity = round(calc.quantity, 6)
        if calc.avg_price > 0:
            asset.avg_price = calc.avg_price
        return

    if pluggy_qty <= 0:
        asset.quantity = 0.0
        asset.avg_price = 0.0
        return

    logger.warning(
        "Ledger zerado para %s enquanto Pluggy reporta %s cotas ativas; "
        "mantendo quantidade da Pluggy como fallback.",
        asset.ticker,
        pluggy_qty,
    )
    asset.quantity = round(pluggy_qty, 6)


def _resolve_pluggy_unit_price(inv: dict[str, object], qty: float) -> float:
    """Extrai o preço unitário seguro de um investimento RV da Pluggy.

    Nunca trata ``inv.get("value")`` (que em diversos conectores é o valor total
    da posição) diretamente como preço unitário quando ``unitPrice`` estiver
    ausente ou ``<= 0``: divide ``value / quantity`` quando ``quantity > 0``
    (preservando apenas casos explícitos onde ``value * quantity == balance``).
    """
    explicit_unit = max(0.0, _to_float(inv.get("unitPrice") or inv.get("price")))
    if explicit_unit > 0:
        return round(explicit_unit, 4)

    val = max(0.0, _to_float(inv.get("value")))
    if val <= 0 or qty <= 0:
        return 0.0

    bal = max(0.0, _to_float(inv.get("balance")))
    if (
        bal > 0
        and abs(val * qty - bal) <= max(0.05, 0.01 * bal)
        and abs(val - bal) > 0.05
    ):
        return round(val, 4)
    return round(val / qty, 4)


def _infer_rf_metadata(
    inv: dict[str, object],
) -> tuple[float | None, str | None, float | None, date | None]:
    raw_orig = _to_float(inv.get("amountOriginal"))
    orig_val = round(raw_orig, 2) if raw_orig > 0 else None

    raw_rate_type = str(inv.get("rateType") or "").strip().upper()
    raw_rate = _to_float(inv.get("rate"))
    fixed_rate = _to_float(inv.get("fixedAnnualRate"))
    indexer: str | None = None
    rate_pct: float | None = None
    if raw_rate_type in ("CDI", "SELIC"):
        indexer = "CDI"
        if raw_rate > 0:
            rate_pct = round(raw_rate, 4)
    elif raw_rate_type == "IPCA":
        indexer = "IPCA"
        eff = fixed_rate if fixed_rate > 0 else raw_rate
        if eff >= 0:
            rate_pct = round(eff, 4)
    elif raw_rate_type in ("PRE", "PREFIXADO", "PRE_FIXADO"):
        indexer = "PRE"
        eff = fixed_rate if fixed_rate > 0 else raw_rate
        if eff > 0:
            rate_pct = round(eff, 4)

    raw_dt = str(inv.get("issueDate") or inv.get("date") or "").strip()
    start_dt: date | None = None
    if len(raw_dt) >= 10:
        try:
            start_dt = date.fromisoformat(raw_dt[:10])
        except ValueError:
            start_dt = None
    return orig_val, indexer, rate_pct, start_dt


def sync_from_pluggy(
    session: Session,
    item_id: str | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    transport: httpx.BaseTransport | None = None,
) -> PluggySyncResult:
    """Sincroniza posições, transações e proventos da Pluggy para o Midas.

    Preserva configurações manuais do usuário (peso, preço teto manual, status
    ``em_revisao``, segmento e notas), prioriza a quantidade do ledger em ativos
    de renda variável quando houver histórico (evitando duplicação de ações
    alugadas/BTC pela Pluggy), deduplica transações/proventos por
    ``external_id`` e atualiza o snapshot diário de cotas.

    Args:
        session: Sessão ativa do banco de dados.
        item_id: UUID opcional da conexão Pluggy (usa env/memória se omitido).
        on_progress: Callback opcional ``(concluido, total)``.
        transport: Transporte ``httpx`` opcional para testes isolados.

    Returns:
        ``PluggySyncResult`` com contagens de ativos, transações, proventos e cota.

    Raises:
        pluggy.PluggyError: Se ``item_id`` não estiver disponível ou a API falhar.
    """
    resolved_item = pluggy.resolve_item_id(item_id)
    if resolved_item is None:
        raise pluggy.PluggyError(
            "Nenhum PLUGGY_ITEM_ID configurado para sincronização."
        )

    investments = pluggy.fetch_investments(
        resolved_item,
        include_transactions=True,
        active_only=False,
        on_progress=on_progress,
        transport=transport,
    )

    classes = ensure_classes(session)
    all_assets = list(session.exec(select(Asset)).all())
    by_ticker: dict[str, Asset] = {a.ticker: a for a in all_assets}
    existing_divisible = [a for a in all_assets if a.divisible]

    existing_tx_ids: set[str] = {
        ext
        for ext in session.exec(select(Transaction.external_id)).all()
        if ext is not None
    }
    existing_inc_ids: set[str] = {
        ext
        for ext in session.exec(select(IncomeEvent.external_id)).all()
        if ext is not None
    }
    cross_idx = ledger.build_cross_source_dedup_index(session, exclude_source="pluggy")

    now = datetime.now(UTC)
    tx_added = 0
    inc_added = 0
    added_txs: list[Transaction] = []
    active_rv: dict[str, tuple[ledger.PluggyInvestmentMeta, float, float]] = {}
    active_rf: dict[str, tuple[ledger.PluggyInvestmentMeta, float]] = {}
    rf_orig_sums: dict[str, float] = {}
    rf_orig_complete: dict[str, bool] = {}
    rf_params: dict[str, tuple[str | None, float | None, date | None]] = {}
    seen_closed_rv: set[str] = set()
    seen_closed_rf: set[str] = set()
    active_count = 0

    for inv in investments:
        meta = _resolve_investment_meta(inv, existing_divisible)
        if meta is None:
            continue

        raw_txs = inv.get("transactions")
        if isinstance(raw_txs, list):
            for raw_tx in raw_txs:
                if not isinstance(raw_tx, dict):
                    continue
                classified = ledger.classify_pluggy_transaction(meta, raw_tx)
                if isinstance(classified, ledger.PluggyNormalizedTx):
                    if (
                        classified.external_id in existing_tx_ids
                        or cross_idx.consume_tx(
                            classified.trade_date,
                            classified.ticker,
                            classified.tx_type,
                            classified.total_amount,
                        )
                    ):
                        continue
                    new_tx = Transaction(
                        external_id=classified.external_id,
                        ticker=classified.ticker,
                        asset_class=classified.asset_class,
                        tx_type=classified.tx_type,
                        trade_date=classified.trade_date,
                        quantity=classified.quantity,
                        unit_price=classified.unit_price,
                        total_amount=classified.total_amount,
                        fees=classified.fees,
                        source="pluggy",
                        notes=classified.notes,
                        created_at=now,
                    )
                    session.add(new_tx)
                    added_txs.append(new_tx)
                    existing_tx_ids.add(classified.external_id)
                    tx_added += 1
                elif isinstance(classified, ledger.PluggyNormalizedIncome):
                    if (
                        classified.external_id in existing_inc_ids
                        or cross_idx.consume_income(
                            classified.pay_date,
                            classified.ticker,
                            classified.income_type,
                            classified.net_amount,
                        )
                    ):
                        continue
                    session.add(
                        IncomeEvent(
                            external_id=classified.external_id,
                            ticker=classified.ticker,
                            income_type=classified.income_type,
                            pay_date=classified.pay_date,
                            net_amount=classified.net_amount,
                            source="pluggy",
                            notes=classified.notes,
                            created_at=now,
                        )
                    )
                    existing_inc_ids.add(classified.external_id)
                    inc_added += 1

        if str(inv.get("status") or "").upper() != "ACTIVE":
            if meta.divisible:
                seen_closed_rf.add(meta.ticker)
            else:
                seen_closed_rv.add(meta.ticker)
            continue
        active_count += 1

        if meta.divisible:
            gross_amt = max(0.0, _to_float(inv.get("grossAmount") or inv.get("amount")))
            bal = (
                gross_amt if gross_amt > 0 else max(0.0, _to_float(inv.get("balance")))
            )
            prev_meta, prev_bal = active_rf.get(meta.ticker, (meta, 0.0))
            active_rf[meta.ticker] = (prev_meta, round(prev_bal + bal, 2))
            orig_val, inf_idx, inf_rate, inf_start = _infer_rf_metadata(inv)
            if orig_val is not None:
                rf_orig_sums[meta.ticker] = round(
                    rf_orig_sums.get(meta.ticker, 0.0) + orig_val, 2
                )
                rf_orig_complete.setdefault(meta.ticker, True)
            else:
                rf_orig_complete[meta.ticker] = False
            cur_idx, cur_rate, cur_start = rf_params.get(
                meta.ticker, (None, None, None)
            )
            best_start = cur_start
            if inf_start is not None and (best_start is None or inf_start < best_start):
                best_start = inf_start
            rf_params[meta.ticker] = (
                cur_idx or inf_idx,
                cur_rate if cur_rate is not None else inf_rate,
                best_start,
            )
        else:
            qty = max(0.0, _to_float(inv.get("quantity")))
            unit_px = _resolve_pluggy_unit_price(inv, qty)
            if qty <= 0:
                continue
            prev_entry = active_rv.get(meta.ticker)
            if prev_entry is None:
                active_rv[meta.ticker] = (meta, qty, unit_px)
            else:
                prev_meta, prev_qty, prev_val = prev_entry
                active_rv[meta.ticker] = (
                    prev_meta,
                    round(prev_qty + qty, 6),
                    unit_px if unit_px > 0 else prev_val,
                )

    session.flush()

    assets_updated = 0
    assets_created = 0

    for ticker, (meta, qty, unit_price) in active_rv.items():
        cls_id = _ensure_class(session, classes, meta.class_name)
        asset = by_ticker.get(ticker)
        if asset is None:
            asset = Asset(
                ticker=ticker,
                asset_class_id=cls_id,
                segment=DEFAULT_SEGMENTS.get(ticker, ""),
                divisible=False,
                weight=1.0,
                asset_type=AssetType(
                    valuation.infer_asset_type(
                        ticker, divisible=False, class_name=meta.class_name
                    )
                ),
            )
            by_ticker[ticker] = asset
            assets_created += 1
        else:
            assets_updated += 1
        _reconcile_rv_position(session, asset, qty)
        if unit_price > 0 and asset.current_price <= 0:
            asset.current_price = round(unit_price, 4)
            asset.price_updated_at = now
        session.add(asset)

    for closed_ticker in seen_closed_rv - set(active_rv.keys()):
        existing_closed = by_ticker.get(closed_ticker)
        if existing_closed is not None and not existing_closed.divisible:
            prev_qty = existing_closed.quantity
            prev_avg = existing_closed.avg_price
            _reconcile_rv_position(session, existing_closed, 0.0)
            if (
                existing_closed.quantity != prev_qty
                or existing_closed.avg_price != prev_avg
            ):
                session.add(existing_closed)
                assets_updated += 1

    for ticker, (meta, total_bal) in active_rf.items():
        cls_id = _ensure_class(session, classes, meta.class_name)
        asset = by_ticker.get(ticker)
        if asset is None:
            asset = Asset(
                ticker=ticker,
                asset_class_id=cls_id,
                segment="Renda Fixa · Pós-fixado",
                divisible=True,
                weight=1.0,
                asset_type=AssetType.RF_TITULO,
            )
            by_ticker[ticker] = asset
            assets_created += 1
        else:
            assets_updated += 1
        asset.balance = round(total_bal, 2)
        if asset.principal_cost is None:
            if rf_orig_complete.get(ticker) and rf_orig_sums.get(ticker, 0.0) > 0:
                asset.principal_cost = rf_orig_sums[ticker]
            else:
                rf_txs = list(
                    session.exec(
                        select(Transaction).where(Transaction.ticker == ticker)
                    ).all()
                )
                deps = sum(
                    t.total_amount
                    for t in rf_txs
                    if t.tx_type == TransactionType.DEPOSIT
                )
                wds = sum(
                    t.total_amount
                    for t in rf_txs
                    if t.tx_type == TransactionType.WITHDRAW
                )
                net_principal = round(deps - wds, 2)
                if net_principal > 0:
                    asset.principal_cost = net_principal
        inf_idx, inf_rate, inf_start = rf_params.get(ticker, (None, None, None))
        if not (asset.rf_indexer or "").strip() and inf_idx is not None:
            asset.rf_indexer = inf_idx
        if asset.rf_rate_pct is None and inf_rate is not None:
            asset.rf_rate_pct = inf_rate
        if asset.rf_start_date is None:
            if inf_start is not None:
                asset.rf_start_date = inf_start
            else:
                first_dep_dt = session.exec(
                    select(col(Transaction.trade_date))
                    .where(
                        Transaction.ticker == ticker,
                        Transaction.tx_type == TransactionType.DEPOSIT,
                    )
                    .order_by(col(Transaction.trade_date))
                    .limit(1)
                ).first()
                if first_dep_dt is not None:
                    asset.rf_start_date = first_dep_dt
        session.add(asset)

    for closed_rf_ticker in seen_closed_rf - set(active_rf.keys()):
        existing_closed_rf = by_ticker.get(closed_rf_ticker)
        if (
            existing_closed_rf is not None
            and existing_closed_rf.divisible
            and existing_closed_rf.balance > 0
        ):
            existing_closed_rf.balance = 0.0
            session.add(existing_closed_rf)
            assets_updated += 1

    if added_txs:
        session.flush()
        for tx_obj in added_txs:
            ledger.record_decision_snapshot(session, tx_obj, "pluggy")

    session.commit()
    if tx_added > 0 or inc_added > 0:
        ledger.rebuild_portfolio_snapshots(session)
        snap = session.exec(
            select(PortfolioSnapshot)
            .order_by(col(PortfolioSnapshot.ref_date).desc())
            .limit(1)
        ).first()
        if snap is None:
            snap = record_daily_snapshot(session)
    else:
        snap = record_daily_snapshot(session)
    analytics.clear_risk_cache()
    performance.clear_performance_cache()

    logger.info(
        "Pluggy sync concluído: inv=%d active=%d updated=%d created=%d tx=+%d inc=+%d",
        len(investments),
        active_count,
        assets_updated,
        assets_created,
        tx_added,
        inc_added,
    )
    return PluggySyncResult(
        item_id=resolved_item,
        investments_seen=len(investments),
        active_investments=active_count,
        assets_updated=assets_updated,
        assets_created=assets_created,
        transactions_added=tx_added,
        income_events_added=inc_added,
        snapshot_quota=snap.quota_value,
    )
