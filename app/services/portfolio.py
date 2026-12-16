"""Consultas e agregações da carteira usadas pelas telas."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlmodel import Session, col, select

from app.database.models import (
    Asset,
    AssetClass,
    AssetFundamentals,
    AssetStatus,
    AssetType,
    Transaction,
    TransactionType,
    WatchlistAsset,
)
from app.services import analytics
from app.services.rebalance import AssetInput, ClassInput, Plan, band_bounds
from app.services.valuation import (
    ValuationInput,
    ValuationResult,
    classify_asset_class,
    evaluate_asset,
    infer_asset_type,
)

BRT = ZoneInfo("America/Sao_Paulo")


@dataclass
class PositionRow:
    """Linha da tabela de posições."""

    asset: Asset
    pct: float
    ideal: float


@dataclass
class ClassGroup:
    """Classe com suas posições e situação frente à meta."""

    asset_class: AssetClass
    value: float
    pct: float
    diff: float
    band_low: float
    band_high: float
    state: str
    rows: list[PositionRow] = field(default_factory=list)
    parent_name: str | None = None
    effective_target_pct: float = 0.0
    hierarchy_path: str = ""
    is_leaf: bool = True


@dataclass
class Summary:
    """Visão consolidada da carteira."""

    total: float
    groups: list[ClassGroup]
    segments: dict[str, list[tuple[str, float, float]]]
    variable_cost: float
    variable_value: float
    adherence_pct: float
    asset_count: int
    review_count: int
    last_quote_at: datetime | None


@dataclass
class ValuationSummary:
    """Resumo de valuation multi-método e proventos da carteira."""

    stocks: list[ValuationResult]
    fiis: list[ValuationResult]
    others: list[ValuationResult]
    est_monthly_income: float
    est_annual_income: float
    weighted_dy_pct: float
    weighted_yoc_pct: float
    opportunity_count: int
    evaluated_count: int
    last_updated_at: datetime | None


@dataclass
class DashboardBundle:
    """Agregado único do dashboard carregado com apenas uma leitura do banco."""

    summary: Summary
    valuation: ValuationSummary
    engine_classes: list[ClassInput]
    engine_assets: list[AssetInput]
    concentration_alerts: list[analytics.ConcentrationAlert]


def load(session: Session) -> tuple[list[AssetClass], list[Asset]]:
    """Carrega classes (ordenadas) e ativos.

    Args:
        session: Sessão do banco de dados.

    Returns:
        Tupla com a lista ordenada de classes e a lista de ativos.
    """
    stmt = select(AssetClass).order_by(col(AssetClass.sort_order))
    classes = list(session.exec(stmt).all())
    return classes, list(session.exec(select(Asset)).all())


def _load_fundamentals_map(session: Session) -> dict[int, AssetFundamentals]:
    rows = session.exec(select(AssetFundamentals)).all()
    return {f.asset_id: f for f in rows}


def _load_watchlist_map(session: Session) -> dict[str, WatchlistAsset]:
    rows = session.exec(select(WatchlistAsset)).all()
    return {w.ticker.upper(): w for w in rows}


def _effective_asset_type(asset: Asset, class_name: str) -> str:
    raw = asset.asset_type.value if asset.asset_type else AssetType.ACAO.value
    if raw != AssetType.ACAO.value:
        return raw
    if classify_asset_class(class_name) != "stock":
        inferred = infer_asset_type(
            asset.ticker, divisible=asset.divisible, class_name=class_name
        )
        if inferred != AssetType.ACAO.value:
            return inferred
    return raw


def _evaluate_for_asset(
    asset: Asset,
    class_name: str,
    fund: AssetFundamentals | None,
    watchlist: WatchlistAsset | None = None,
) -> ValuationResult:
    return evaluate_asset(
        ValuationInput(
            ticker=asset.ticker,
            class_name=class_name,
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
            asset_type=_effective_asset_type(asset, class_name),
        )
    )


def _class_state(pct: float, low: float, high: float) -> str:
    if pct < low:
        return "abaixo"
    if pct > high:
        return "acima"
    return "ok"


def _compute_class_hierarchy(
    classes: list[AssetClass],
) -> tuple[
    dict[int, AssetClass],
    dict[int, list[int]],
    dict[int, float],
    dict[int, str],
]:
    by_id: dict[int, AssetClass] = {c.id: c for c in classes if c.id is not None}
    children: dict[int, list[int]] = {}
    for c in classes:
        if c.id is None:
            continue
        children.setdefault(c.id, [])
        if c.parent_id is not None and c.parent_id in by_id:
            children.setdefault(c.parent_id, []).append(c.id)

    eff_targets: dict[int, float] = {}
    paths: dict[int, str] = {}

    def _resolve(cid: int, seen: set[int]) -> tuple[float, str]:
        if cid in eff_targets:
            return eff_targets[cid], paths[cid]
        cls = by_id[cid]
        if (
            cls.parent_id is not None
            and cls.parent_id in by_id
            and cls.parent_id not in seen
        ):
            p_eff, p_path = _resolve(cls.parent_id, seen | {cid})
            eff = p_eff * cls.target_pct / 100.0
            path = f"{p_path} › {cls.name}"
        else:
            eff = cls.target_pct
            path = cls.name
        eff_targets[cid] = eff
        paths[cid] = path
        return eff, path

    for cid in by_id:
        _resolve(cid, {cid})

    return by_id, children, eff_targets, paths


def _group(
    asset_class: AssetClass,
    assets: list[Asset],
    total: float,
    eff_target_pct: float | None = None,
    subtree_value: float | None = None,
    parent_name: str | None = None,
    hierarchy_path: str = "",
    is_leaf: bool = True,
) -> ClassGroup:
    items = sorted(
        (a for a in assets if a.asset_class_id == asset_class.id),
        key=lambda a: -a.value,
    )
    direct_value = sum(a.value for a in items)
    value = subtree_value if subtree_value is not None else direct_value
    target_eff = (
        eff_target_pct if eff_target_pct is not None else asset_class.target_pct
    )
    pct = value / total * 100 if total else 0.0
    diff = pct - target_eff
    low, high = band_bounds(
        target_eff,
        asset_class.band_pp,
        asset_class.band_mode,
        asset_class.band_down_pp,
        asset_class.band_up_pp,
    )
    active_weight = 0.0
    for item in items:
        if item.status == AssetStatus.ATIVO and item.weight > 0:
            active_weight += item.weight
    rows = [
        PositionRow(
            asset=a,
            pct=a.value / total * 100 if total else 0.0,
            ideal=(
                target_eff * a.weight / active_weight
                if active_weight and a.status == AssetStatus.ATIVO and a.weight > 0
                else 0.0
            ),
        )
        for a in items
    ]
    return ClassGroup(
        asset_class=asset_class,
        value=value,
        pct=pct,
        diff=diff,
        band_low=low,
        band_high=high,
        state=_class_state(pct, low, high),
        rows=rows,
        parent_name=parent_name,
        effective_target_pct=target_eff,
        hierarchy_path=hierarchy_path or asset_class.name,
        is_leaf=is_leaf,
    )


def _is_active_asset(asset: Asset) -> bool:
    """Indica se um ativo possui posição ativa em custódia (não zerada).

    Args:
        asset: Instância persistida de ``Asset``.

    Returns:
        ``True`` quando o saldo RF > 0,01 ou a quantidade RV > 1e-4.
    """
    if asset.divisible:
        return asset.balance > 0.01
    return asset.quantity > 1e-4


def _summary_from_loaded(
    classes: list[AssetClass],
    assets: list[Asset],
) -> Summary:
    assets = [a for a in assets if _is_active_asset(a)]
    total = sum(a.value for a in assets)
    by_id, children, eff_targets, paths = _compute_class_hierarchy(classes)
    direct_vals: dict[int, float] = {}
    for a in assets:
        direct_vals[a.asset_class_id] = direct_vals.get(a.asset_class_id, 0.0) + a.value

    subtree_vals: dict[int, float] = {}

    def _sub_val(cid: int, seen: set[int]) -> float:
        if cid in subtree_vals:
            return subtree_vals[cid]
        val = direct_vals.get(cid, 0.0)
        for ch_id in children.get(cid, ()):
            if ch_id not in seen:
                val += _sub_val(ch_id, seen | {ch_id})
        subtree_vals[cid] = val
        return val

    for cid in by_id:
        _sub_val(cid, {cid})

    groups = [
        _group(
            c,
            assets,
            total,
            eff_target_pct=eff_targets.get(c.id, c.target_pct)
            if c.id
            else c.target_pct,
            subtree_value=subtree_vals.get(c.id, 0.0) if c.id else None,
            parent_name=(
                by_id[c.parent_id].name
                if c.parent_id is not None and c.parent_id in by_id
                else None
            ),
            hierarchy_path=paths.get(c.id, c.name) if c.id else c.name,
            is_leaf=not bool(children.get(c.id, [])) if c.id is not None else True,
        )
        for c in classes
    ]
    class_names = {c.id: c.name for c in classes if c.id is not None}

    by_segment: dict[str, dict[str, float]] = {}
    for a in assets:
        class_name = class_names.get(a.asset_class_id, "?")
        seg_name = a.segment or "Sem segmento"
        seg_map = by_segment.setdefault(class_name, {})
        seg_map[seg_name] = seg_map.get(seg_name, 0.0) + a.value
    segments: dict[str, list[tuple[str, float, float]]] = {}
    for name, values in by_segment.items():
        class_total = sum(values.values())
        segments[name] = sorted(
            (
                (
                    seg,
                    val,
                    (val / class_total * 100.0) if class_total > 0 else 0.0,
                )
                for seg, val in values.items()
            ),
            key=lambda item: -item[1],
        )
    variable = [a for a in assets if not a.divisible]
    leaf_groups = [g for g in groups if g.is_leaf]
    total_abs_dev = sum(
        abs(g.pct - g.effective_target_pct) for g in (leaf_groups or groups)
    )
    adherence = max(0.0, 100.0 - total_abs_dev / 2.0) if total else 0.0
    timestamps = [dt for a in assets if (dt := a.price_updated_at) is not None]
    return Summary(
        total=total,
        groups=groups,
        segments=segments,
        variable_cost=sum(a.cost for a in variable),
        variable_value=sum(a.value for a in variable),
        adherence_pct=adherence,
        asset_count=len(assets),
        review_count=sum(1 for a in assets if a.status == AssetStatus.EM_REVISAO),
        last_quote_at=max(timestamps) if timestamps else None,
    )


def summary(session: Session) -> Summary:
    """Monta a visão consolidada: totais, classes vs metas, aderência e segmentos.

    Args:
        session: Sessão do banco de dados.

    Returns:
        Resumo consolidado da carteira.
    """
    classes, assets = load(session)
    return _summary_from_loaded(classes, assets)


def _valuation_report_from_loaded(
    classes: list[AssetClass],
    assets: list[Asset],
    funds: dict[int, AssetFundamentals],
    watchlist_map: dict[str, WatchlistAsset],
) -> ValuationSummary:
    assets = [a for a in assets if _is_active_asset(a)]
    names = {c.id: c.name for c in classes}

    stocks: list[ValuationResult] = []
    fiis: list[ValuationResult] = []
    others: list[ValuationResult] = []

    total_annual = 0.0
    rv_value = 0.0
    rv_cost = 0.0

    for asset in assets:
        if asset.divisible or asset.id is None:
            continue
        cname = names.get(asset.asset_class_id, "")
        wl = watchlist_map.get(asset.ticker.upper())
        res = _evaluate_for_asset(asset, cname, funds.get(asset.id), wl)
        total_annual += res.est_annual_income
        rv_value += asset.value
        rv_cost += asset.cost
        kind = classify_asset_class(
            cname,
            asset_type=_effective_asset_type(asset, cname),
        )
        if kind == "stock":
            stocks.append(res)
        elif kind == "fii":
            fiis.append(res)
        else:
            others.append(res)

    def _sort_key(item: ValuationResult) -> float:
        margin = item.margin_of_safety_pct
        return -(margin if margin is not None else -9999.0)

    stocks.sort(key=_sort_key)
    fiis.sort(key=_sort_key)
    all_eval = stocks + fiis + others
    evaluated = [r for r in all_eval if r.effective_ceiling is not None]
    opportunities: list[ValuationResult] = []
    for res_item in evaluated:
        margin = res_item.margin_of_safety_pct
        if margin is not None and margin >= 0 and res_item.status != "alerta":
            opportunities.append(res_item)
    timestamps = [f.updated_at for f in funds.values() if f.updated_at is not None]
    weighted_dy = round(total_annual / rv_value * 100.0, 2) if rv_value > 0 else 0.0
    weighted_yoc = round(total_annual / rv_cost * 100.0, 2) if rv_cost > 0 else 0.0

    return ValuationSummary(
        stocks=stocks,
        fiis=fiis,
        others=others,
        est_monthly_income=round(total_annual / 12.0, 2),
        est_annual_income=round(total_annual, 2),
        weighted_dy_pct=weighted_dy,
        weighted_yoc_pct=weighted_yoc,
        opportunity_count=len(opportunities),
        evaluated_count=len(evaluated),
        last_updated_at=max(timestamps) if timestamps else None,
    )


def valuation_report(session: Session) -> ValuationSummary:
    """Calcula valuation multi-método e proventos projetados para toda a carteira.

    Args:
        session: Sessão do banco de dados.

    Returns:
        Resumo com ativos classificados, renda estimada e oportunidades.
    """
    classes, assets = load(session)
    funds = _load_fundamentals_map(session)
    watchlist_map = _load_watchlist_map(session)
    return _valuation_report_from_loaded(classes, assets, funds, watchlist_map)


def _to_engine_inputs_from_loaded(
    classes: list[AssetClass],
    assets: list[Asset],
    funds: dict[int, AssetFundamentals],
    watchlist_by_ticker: dict[str, WatchlistAsset],
    avg_corrs: dict[str, float],
) -> tuple[list[ClassInput], list[AssetInput]]:
    assets = [a for a in assets if _is_active_asset(a)]
    names = {c.id: c.name for c in classes}
    engine_assets: list[AssetInput] = []
    for a in assets:
        cname = names[a.asset_class_id]
        ceiling = a.price_ceiling
        flags: tuple[str, ...] = ()
        if not a.divisible:
            fund = funds.get(a.id) if a.id is not None else None
            wl = watchlist_by_ticker.get(a.ticker.upper())
            val = _evaluate_for_asset(a, cname, fund, wl)
            if ceiling is None and fund is not None:
                ceiling = val.consensus_ceiling
            flags = val.risk_flags
        engine_assets.append(
            AssetInput(
                ticker=a.ticker,
                class_name=cname,
                value=a.value,
                price=a.current_price,
                weight=a.weight,
                divisible=a.divisible,
                frozen=a.status == AssetStatus.EM_REVISAO,
                price_ceiling=ceiling,
                risk_flags=flags,
                avg_portfolio_corr=(None if a.divisible else avg_corrs.get(a.ticker)),
            )
        )
    id_to_name = {c.id: c.name for c in classes if c.id is not None}
    return [
        ClassInput(
            c.name,
            c.target_pct,
            c.band_pp,
            c.band_mode,
            c.band_down_pp,
            c.band_up_pp,
            parent_name=(
                id_to_name.get(c.parent_id) if c.parent_id is not None else None
            ),
        )
        for c in classes
    ], engine_assets


def to_engine_inputs(session: Session) -> tuple[list[ClassInput], list[AssetInput]]:
    """Converte o estado do banco para as entradas do motor de aporte.

    Quando o ativo não tem preço teto manual, utiliza o preço teto consenso
    calculado pelos fundamentos (se disponível).

    Args:
        session: Sessão do banco de dados.

    Returns:
        Tupla com as metas por classe e os ativos formatados para o motor.
    """
    classes, assets = load(session)
    funds = _load_fundamentals_map(session)
    watchlist_by_ticker = _load_watchlist_map(session)
    avg_corrs = analytics.compute_asset_avg_correlations(session)
    return _to_engine_inputs_from_loaded(
        classes, assets, funds, watchlist_by_ticker, avg_corrs
    )


def dashboard_bundle(session: Session) -> DashboardBundle:
    """Carrega dados da carteira uma única vez para compor o dashboard.

    Args:
        session: Sessão do banco de dados.

    Returns:
        ``DashboardBundle`` com resumo, valuation, entradas do motor e alertas.
    """
    classes, assets = load(session)
    funds = _load_fundamentals_map(session)
    watchlist_map = _load_watchlist_map(session)
    avg_corrs = analytics.compute_asset_avg_correlations(session)
    class_names = {c.id: c.name for c in classes if c.id is not None}
    conc_inputs = [
        analytics.ConcentrationInput(
            ticker=a.ticker,
            class_name=class_names.get(a.asset_class_id, "Sem classe"),
            segment=a.segment,
            value=a.value,
            divisible=a.divisible,
        )
        for a in assets
        if _is_active_asset(a) and a.value > 0
    ]
    eng_classes, eng_assets = _to_engine_inputs_from_loaded(
        classes, assets, funds, watchlist_map, avg_corrs
    )
    return DashboardBundle(
        summary=_summary_from_loaded(classes, assets),
        valuation=_valuation_report_from_loaded(classes, assets, funds, watchlist_map),
        engine_classes=eng_classes,
        engine_assets=eng_assets,
        concentration_alerts=analytics.evaluate_concentration_guardrails(conc_inputs),
    )


def apply_contribution_plan(session: Session, plan: Plan) -> int:
    """Registra na carteira e no ledger as compras sugeridas por um plano de aporte.

    Atualiza quantidades e recalcula o preço médio ponderado para ativos de renda
    variável (registrando ``TransactionType.BUY``), ou soma o valor ao saldo de
    ativos divisíveis de renda fixa (registrando ``TransactionType.DEPOSIT``),
    ambos com ``source="aporte"``.

    Args:
        session: Sessão do banco.
        plan: Plano gerado por ``plan_contribution``.

    Returns:
        Número de ativos atualizados.
    """
    now = datetime.now(UTC)
    trade_date = now.astimezone(BRT).date()
    updated = 0
    new_buy_txs: list[Transaction] = []
    for buy in plan.buys:
        if buy.amount <= 0:
            continue
        asset = session.exec(select(Asset).where(Asset.ticker == buy.ticker)).first()
        if asset is None:
            continue
        class_name = buy.class_name or (
            asset.asset_class.name if asset.asset_class is not None else ""
        )
        if asset.divisible:
            deposit_amount = round(buy.amount, 2)
            asset.balance = round(asset.balance + deposit_amount, 2)
            if asset.principal_cost is not None:
                asset.principal_cost = round(asset.principal_cost + deposit_amount, 2)
            session.add(
                Transaction(
                    ticker=asset.ticker,
                    asset_class=class_name,
                    tx_type=TransactionType.DEPOSIT,
                    trade_date=trade_date,
                    quantity=0.0,
                    unit_price=0.0,
                    total_amount=deposit_amount,
                    fees=0.0,
                    source="aporte",
                    notes="Aporte aplicado pelo motor de rebalanceamento",
                    created_at=now,
                )
            )
        else:
            units = float(buy.units)
            if units <= 0:
                continue
            new_qty = asset.quantity + units
            total_cost = asset.quantity * asset.avg_price + units * buy.price
            asset.quantity = new_qty
            avg = round(total_cost / new_qty, 4) if new_qty > 0 else buy.price
            asset.avg_price = avg
            if buy.price > 0:
                asset.current_price = buy.price
                asset.price_updated_at = now
            tx_total = (
                round(units * buy.price, 2) if buy.price > 0 else round(buy.amount, 2)
            )
            buy_tx = Transaction(
                ticker=asset.ticker,
                asset_class=class_name,
                tx_type=TransactionType.BUY,
                trade_date=trade_date,
                quantity=round(units, 6),
                unit_price=round(buy.price, 4),
                total_amount=tx_total,
                fees=0.0,
                source="aporte",
                notes="Aporte aplicado pelo motor de rebalanceamento",
                created_at=now,
            )
            session.add(buy_tx)
            new_buy_txs.append(buy_tx)
        session.add(asset)
        updated += 1
    if updated:
        if new_buy_txs:
            from app.services import ledger

            session.flush()
            for buy_tx in new_buy_txs:
                ledger.record_decision_snapshot(session, buy_tx, "rebalance_engine")
        session.commit()
    return updated
