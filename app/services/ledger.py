"""Motor puro do Ledger: Preço Médio, sistema de cotas e classificação Pluggy."""

from __future__ import annotations

import logging
import math
import unicodedata
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Protocol
from zoneinfo import ZoneInfo

from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, col, select

from app.database.models import (
    Asset,
    AssetClass,
    AssetFundamentals,
    DecisionSnapshot,
    IncomeEvent,
    IncomeType,
    PortfolioSnapshot,
    PricePoint,
    Transaction,
    TransactionType,
    WatchlistAsset,
)
from app.services import benchmarks

logger = logging.getLogger(__name__)

BRT = ZoneInfo("America/Sao_Paulo")

_INCOME_TX_TYPES = frozenset({"INTEREST", "DIVIDEND", "TAX_EXEMPT_INCOME", "INCOME"})
_INCOME_DESC_TERMS = (
    "rendimento",
    "dividendo",
    "jcp",
    "juros sobre capital",
    "amortizacao",
)
_RV_FEE_KEYS = (
    "settlementFee",
    "tradingAssetsNoticeFee",
    "brokerageFee",
    "clearingFee",
    "stockExchangeFee",
    "custodyFee",
    "operatingFee",
    "serviceTax",
    "other",
)
_RF_FEE_KEYS = ("iof", "incomeTax", "serviceTax", "other")


@dataclass(frozen=True)
class LedgerEntry:
    """Entrada mínima de transação para cálculo determinístico de posição."""

    trade_date: date
    tx_type: TransactionType
    quantity: float
    unit_price: float
    total_amount: float
    fees: float = 0.0


@dataclass(frozen=True)
class PositionCalc:
    """Posição consolidada calculada a partir do histórico do ledger."""

    quantity: float
    avg_price: float
    total_cost: float
    realized_pnl: float


@dataclass(frozen=True)
class PluggyInvestmentMeta:
    """Metadados normalizados de um investimento retornado pela Pluggy."""

    ticker: str
    class_name: str
    divisible: bool
    pluggy_type: str
    pluggy_subtype: str


@dataclass(frozen=True)
class PluggyNormalizedTx:
    """Transação normalizada da Pluggy pronta para persistência no ledger."""

    external_id: str
    ticker: str
    asset_class: str
    tx_type: TransactionType
    trade_date: date
    quantity: float
    unit_price: float
    total_amount: float
    fees: float
    notes: str = ""


@dataclass(frozen=True)
class PluggyNormalizedIncome:
    """Provento líquido normalizado da Pluggy pronto para ``IncomeEvent``."""

    external_id: str
    ticker: str
    income_type: IncomeType
    pay_date: date
    net_amount: float
    notes: str = ""


@dataclass(frozen=True)
class LedgerIncome:
    """Entrada mínima de provento líquido para cálculo de retorno encerrado."""

    pay_date: date
    income_type: IncomeType
    net_amount: float


class IncomeLike(Protocol):
    """Protocolo de provento compatível com ``LedgerIncome`` e ``IncomeEvent``."""

    @property
    def pay_date(self) -> date: ...

    @property
    def income_type(self) -> IncomeType: ...

    @property
    def net_amount(self) -> float: ...


@dataclass(frozen=True)
class ClosedPositionMeta:
    """Metadados opcionais de classificação e custódia de um ticker."""

    asset_type: str = ""
    asset_class: str = ""
    divisible: bool = False
    custody_active: bool | None = None


@dataclass(frozen=True)
class ClosedPosition:
    """Resumo auditável estilo Ward de uma posição encerrada (1 ou mais ciclos)."""

    ticker: str
    asset_type: str
    asset_class: str
    divisible: bool
    opened_at: date
    closed_at: date
    holding_days: int
    qty_sold: float
    avg_buy_price: float
    avg_sell_price: float
    cost_sold_brl: float
    proceeds_brl: float
    fees_brl: float
    capital_gain_brl: float
    capital_gain_pct: float
    dividends_brl: float
    other_income_brl: float
    total_return_brl: float
    total_return_pct: float

    def to_dict(self) -> dict[str, object]:
        """Serializa a posição encerrada para JSON estrito."""
        return {
            "ticker": self.ticker,
            "asset_type": self.asset_type,
            "asset_class": self.asset_class,
            "divisible": self.divisible,
            "opened_at": self.opened_at.isoformat(),
            "closed_at": self.closed_at.isoformat(),
            "holding_days": self.holding_days,
            "qty_sold": self.qty_sold,
            "avg_buy_price": self.avg_buy_price,
            "avg_sell_price": self.avg_sell_price,
            "cost_sold_brl": self.cost_sold_brl,
            "proceeds_brl": self.proceeds_brl,
            "fees_brl": self.fees_brl,
            "capital_gain_brl": self.capital_gain_brl,
            "capital_gain_pct": self.capital_gain_pct,
            "dividends_brl": self.dividends_brl,
            "other_income_brl": self.other_income_brl,
            "total_return_brl": self.total_return_brl,
            "total_return_pct": self.total_return_pct,
        }


@dataclass(frozen=True)
class ClosedPositionsSummary:
    """Agregado consolidado de todas as posições encerradas."""

    assets_count: int
    total_cost_sold_brl: float
    total_proceeds_brl: float
    total_fees_brl: float
    total_capital_gain_brl: float
    total_capital_gain_pct: float
    total_dividends_brl: float
    total_other_income_brl: float
    total_return_brl: float
    total_return_pct: float

    def to_dict(self) -> dict[str, object]:
        """Serializa o resumo agregado para JSON estrito."""
        return {
            "assets_count": self.assets_count,
            "total_cost_sold_brl": self.total_cost_sold_brl,
            "total_proceeds_brl": self.total_proceeds_brl,
            "total_fees_brl": self.total_fees_brl,
            "total_capital_gain_brl": self.total_capital_gain_brl,
            "total_capital_gain_pct": self.total_capital_gain_pct,
            "total_dividends_brl": self.total_dividends_brl,
            "total_other_income_brl": self.total_other_income_brl,
            "total_return_brl": self.total_return_brl,
            "total_return_pct": self.total_return_pct,
        }


@dataclass(frozen=True)
class ClosedPositionsReport:
    """Relatório completo de posições encerradas (resumo + itens)."""

    summary: ClosedPositionsSummary
    items: tuple[ClosedPosition, ...]

    def to_dict(self) -> dict[str, object]:
        """Serializa o relatório completo para API v1 e UI."""
        return {
            "summary": self.summary.to_dict(),
            "items": [item.to_dict() for item in self.items],
        }


def _fold(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in norm if not unicodedata.combining(ch)).lower().strip()


def _to_float(val: object) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        num = float(val)
        return num if math.isfinite(num) else None
    try:
        num = float(str(val).strip())
    except ValueError:
        return None
    return num if math.isfinite(num) else None


def _parse_iso_date(raw: object) -> date | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _sum_expenses(raw_expenses: object, keys: tuple[str, ...]) -> float:
    if not isinstance(raw_expenses, dict):
        return 0.0
    total = 0.0
    for key in keys:
        val = _to_float(raw_expenses.get(key))
        if val is not None and val > 0:
            total += val
    return round(total, 4)


def compute_position_from_ledger(entries: Sequence[LedgerEntry]) -> PositionCalc:
    """Calcula quantidade, preço médio fiscal e lucro realizado a partir do ledger.

    Segue a convenção padrão (Receita Federal / Ward):
    - Compras somam ``quantity * unit_price + fees`` ao custo acumulado.
    - Vendas reduzem quantidade mantendo o preço médio constante e apuram P&L.
    - Zerar posição reinicia custo e preço médio para ``0.0``.

    Args:
        entries: Sequência de movimentações de um único ativo de renda variável.

    Returns:
        ``PositionCalc`` com quantidade final, preço médio, custo e P&L realizado.
    """
    qty = 0.0
    total_cost = 0.0
    avg_price = 0.0
    realized_pnl = 0.0

    for entry in entries:
        fees = max(0.0, entry.fees)
        if entry.tx_type == TransactionType.BUY:
            if entry.quantity <= 0:
                continue
            gross = (
                entry.quantity * entry.unit_price
                if entry.unit_price > 0
                else entry.total_amount
            )
            total_cost += max(0.0, gross) + fees
            qty += entry.quantity
            avg_price = total_cost / qty if qty > 0 else 0.0
        elif entry.tx_type == TransactionType.SELL:
            if entry.quantity <= 0 or qty <= 0:
                continue
            sold = min(entry.quantity, qty)
            proceeds = (
                sold * entry.unit_price if entry.unit_price > 0 else entry.total_amount
            )
            realized_pnl += (proceeds - fees) - (sold * avg_price)
            qty = max(0.0, qty - sold)
            if qty <= 1e-8:
                qty = 0.0
                total_cost = 0.0
                avg_price = 0.0
            else:
                total_cost = qty * avg_price
        elif entry.tx_type == TransactionType.BONUS:
            if entry.quantity <= 0:
                continue
            qty += entry.quantity
            total_cost += max(0.0, entry.total_amount)
            avg_price = total_cost / qty if qty > 0 else 0.0
        elif entry.tx_type == TransactionType.SPLIT:
            if entry.unit_price > 1.0 and entry.total_amount == 0.0 and qty > 0:
                qty *= entry.unit_price
                avg_price = total_cost / qty
            elif entry.quantity > 0:
                qty += entry.quantity
                avg_price = total_cost / qty if qty > 0 else 0.0
        elif entry.tx_type == TransactionType.INPLIT:
            if entry.unit_price > 1.0 and qty > 0:
                qty /= entry.unit_price
            elif 0.0 < entry.quantity < qty:
                qty -= entry.quantity
            elif entry.quantity >= qty and entry.quantity > 0:
                qty = 0.0
            if qty <= 1e-8:
                qty = 0.0
                total_cost = 0.0
                avg_price = 0.0
            else:
                avg_price = total_cost / qty
        elif entry.tx_type == TransactionType.AMORTIZATION:
            amort = (
                entry.total_amount
                if entry.total_amount > 0
                else qty * max(0.0, entry.unit_price)
            )
            if amort > 0 and qty > 0:
                total_cost = max(0.0, total_cost - amort)
                avg_price = total_cost / qty

    return PositionCalc(
        quantity=round(qty, 6),
        avg_price=round(avg_price, 4),
        total_cost=round(total_cost, 2),
        realized_pnl=round(realized_pnl, 2),
    )


def compute_next_quota(
    prev_value: float,
    prev_quota: float,
    current_value: float,
    net_flow: float,
) -> float:
    """Calcula a nova cota (sistema de cotas / TWR estilo Ward).

    Fórmula: ``r_t = (V_t - Fluxo_t) / V_{t-1} - 1`` e ``Q_t = Q_{t-1} * (1 + r_t)``.

    Args:
        prev_value: Patrimônio total no fechamento anterior.
        prev_quota: Valor da cota no fechamento anterior (ex.: base 100.0).
        current_value: Patrimônio total atual.
        net_flow: Fluxo líquido do período (aportes positivos, resgates negativos).

    Returns:
        Novo valor da cota arredondado em 6 casas decimais.
    """
    if prev_value <= 0 or prev_quota <= 0 or current_value < 0:
        return 100.0
    period_return = (current_value - net_flow) / prev_value - 1.0
    if not math.isfinite(period_return) or period_return <= -0.99:
        return round(prev_quota, 6)
    return round(prev_quota * (1.0 + period_return), 6)


def classify_pluggy_transaction(
    meta: PluggyInvestmentMeta,
    raw_tx: dict[str, object],
) -> PluggyNormalizedTx | PluggyNormalizedIncome | None:
    """Converte uma transação bruta da Pluggy em transação de ledger ou provento.

    Trata peculiaridades reais do Open Finance Brasil (ex.: rendimentos de FIIs
    enviados como ``type="SELL"`` com ``description="Rendimento"`` e
    ``quantity=None`` ou ``0.0``).

    Args:
        meta: Metadados normalizados do investimento pai.
        raw_tx: Objeto JSON retornado por ``GET /investments/{id}/transactions``.

    Returns:
        ``PluggyNormalizedTx``, ``PluggyNormalizedIncome`` ou ``None`` se ignorável.
    """
    raw_id = str(raw_tx.get("id") or "").strip()
    if not raw_id:
        return None
    external_id = f"pluggy:{raw_id}"

    tx_date = _parse_iso_date(raw_tx.get("tradeDate") or raw_tx.get("date"))
    if tx_date is None:
        return None

    tx_type_upper = str(raw_tx.get("type") or "").strip().upper()
    desc_raw = str(raw_tx.get("description") or "").strip()
    desc_folded = _fold(desc_raw)
    qty = _to_float(raw_tx.get("quantity"))
    unit_val = _to_float(raw_tx.get("value"))
    amount = _to_float(raw_tx.get("amount"))
    net_amount = _to_float(raw_tx.get("netAmount"))
    is_income_type = tx_type_upper in _INCOME_TX_TYPES
    is_income_desc = (qty is None or qty == 0.0) and any(
        term in desc_folded for term in _INCOME_DESC_TERMS
    )
    if is_income_type or is_income_desc:
        income_val = abs(
            net_amount
            if net_amount is not None and net_amount != 0
            else (amount or 0.0)
        )
        if income_val <= 0:
            return None
        if meta.pluggy_subtype == "REAL_ESTATE_FUND" or "rendimento" in desc_folded:
            inc_type = IncomeType.RENDIMENTO_FII
        elif "jcp" in desc_folded or "juros" in desc_folded:
            inc_type = IncomeType.JCP
        else:
            inc_type = IncomeType.DIVIDENDO
        return PluggyNormalizedIncome(
            external_id=external_id,
            ticker=meta.ticker,
            income_type=inc_type,
            pay_date=tx_date,
            net_amount=round(income_val, 2),
            notes=desc_raw or tx_type_upper,
        )

    def _resolve_gross_trade_amount(
        raw_gross: float | None,
        raw_net: float | None,
        tx_fees: float,
        is_exit: bool,
    ) -> float:
        g_val = abs(raw_gross) if raw_gross is not None and raw_gross != 0 else 0.0
        n_val = abs(raw_net) if raw_net is not None and raw_net != 0 else 0.0
        if tx_fees > 0:
            if is_exit:
                if g_val > 0 and (n_val == 0.0 or g_val >= n_val - 1e-6):
                    if n_val > 0 and abs(g_val - n_val) < 1e-6:
                        return round(n_val + tx_fees, 2)
                    return round(g_val, 2)
                if n_val > 0:
                    return round(n_val + tx_fees, 2)
            elif g_val > 0:
                return round(g_val, 2)
        return round(g_val if g_val > 0 else n_val, 2)

    if meta.divisible:
        if tx_type_upper not in ("BUY", "SELL"):
            return None
        fees = _sum_expenses(raw_tx.get("expenses"), _RF_FEE_KEYS)
        is_exit = tx_type_upper == "SELL"
        gross_rf = _resolve_gross_trade_amount(amount, net_amount, fees, is_exit)
        mapped = TransactionType.WITHDRAW if is_exit else TransactionType.DEPOSIT
        if gross_rf <= 0:
            return None
        return PluggyNormalizedTx(
            external_id=external_id,
            ticker=meta.ticker,
            asset_class=meta.class_name,
            tx_type=mapped,
            trade_date=tx_date,
            quantity=0.0,
            unit_price=0.0,
            total_amount=gross_rf,
            fees=fees,
            notes=desc_raw,
        )

    if tx_type_upper not in ("BUY", "SELL"):
        return None
    if qty is None or qty <= 0:
        return None
    fees = _sum_expenses(raw_tx.get("expenses"), _RV_FEE_KEYS)
    is_exit = tx_type_upper == "SELL"
    effective_gross = _resolve_gross_trade_amount(amount, net_amount, fees, is_exit)
    price = (
        unit_val
        if unit_val is not None and unit_val > 0
        else (effective_gross / qty if effective_gross > 0 else 0.0)
    )
    gross_total = effective_gross if effective_gross > 0 else round(qty * price, 2)
    mapped = TransactionType.SELL if is_exit else TransactionType.BUY
    return PluggyNormalizedTx(
        external_id=external_id,
        ticker=meta.ticker,
        asset_class=meta.class_name,
        tx_type=mapped,
        trade_date=tx_date,
        quantity=round(qty, 6),
        unit_price=round(price, 4),
        total_amount=round(gross_total, 2),
        fees=fees,
        notes=desc_raw,
    )


@dataclass
class _RebuildState:
    """Estado cumulativo de posições e fluxos durante o rebuild de snapshots."""

    rv_qty: dict[str, float]
    rv_last_price: dict[str, float]
    rf_balance: dict[str, float]
    price_series: dict[str, list[tuple[date, float]]]
    price_cursors: dict[str, int]
    assets_by_ticker: dict[str, Asset]


def _latest_price_up_to(
    state: _RebuildState,
    ticker: str,
    target_date: date,
) -> float | None:
    series = state.price_series.get(ticker)
    if not series:
        return None
    idx = state.price_cursors.get(ticker, -1)
    while idx + 1 < len(series) and series[idx + 1][0] <= target_date:
        idx += 1
    state.price_cursors[ticker] = idx
    if idx >= 0 and series[idx][1] > 0:
        return series[idx][1]
    return None


def _accrue_rf_for_day(
    state: _RebuildState,
    ref_date: date,
    cdi_rate: float | None,
    ipca_by_ym: dict[tuple[int, int], float] | None = None,
    latest_ipca: float = 0.0,
) -> None:
    is_bday = benchmarks.is_b3_business_day(ref_date)
    for ticker, bal in list(state.rf_balance.items()):
        if bal <= 0:
            continue
        asset = state.assets_by_ticker.get(ticker)
        indexer = (asset.rf_indexer or "CDI").strip().upper() if asset else "CDI"
        rate_pct = (
            asset.rf_rate_pct
            if asset is not None and asset.rf_rate_pct is not None
            else None
        )
        if indexer == "PRE":
            if is_bday and rate_pct is not None and rate_pct > 0:
                daily_factor = (1.0 + rate_pct / 100.0) ** (
                    1.0 / benchmarks.TRADING_DAYS_YEAR
                )
                state.rf_balance[ticker] = max(0.0, bal * daily_factor)
            continue
        if indexer == "IPCA":
            if is_bday and rate_pct is not None and rate_pct >= 0:
                ym = (ref_date.year, ref_date.month)
                monthly_ipca = (
                    ipca_by_ym[ym]
                    if ipca_by_ym is not None and ym in ipca_by_ym
                    else latest_ipca
                )
                du_month = benchmarks._month_business_day_count(
                    ref_date.year, ref_date.month
                )
                ipca_factor = (1.0 + monthly_ipca) ** (1.0 / du_month)
                real_factor = (1.0 + rate_pct / 100.0) ** (
                    1.0 / benchmarks.TRADING_DAYS_YEAR
                )
                state.rf_balance[ticker] = max(0.0, bal * ipca_factor * real_factor)
            continue
        if cdi_rate is None or cdi_rate == 0.0 or not math.isfinite(cdi_rate):
            continue
        effective_pct = rate_pct if rate_pct is not None and rate_pct > 0 else 100.0
        factor = effective_pct / 100.0
        state.rf_balance[ticker] = max(0.0, bal * (1.0 + factor * cdi_rate))


def _apply_day_transactions(
    state: _RebuildState,
    day_txs: Sequence[Transaction],
) -> tuple[float, float, float, float, float]:
    buys_d = 0.0
    deposits_d = 0.0
    sells_d = 0.0
    withdraws_d = 0.0
    amort_d = 0.0

    for tx in day_txs:
        fees = max(0.0, tx.fees)
        tk = tx.ticker
        if tx.tx_type == TransactionType.BUY:
            qty = max(0.0, tx.quantity)
            if qty > 0:
                state.rv_qty[tk] = state.rv_qty.get(tk, 0.0) + qty
                if tx.unit_price > 0:
                    state.rv_last_price[tk] = tx.unit_price
                elif tx.total_amount > 0:
                    state.rv_last_price[tk] = tx.total_amount / qty
            buys_d += max(0.0, tx.total_amount) + fees
        elif tx.tx_type == TransactionType.SELL:
            qty = max(0.0, tx.quantity)
            if qty > 0:
                rem = max(0.0, state.rv_qty.get(tk, 0.0) - qty)
                state.rv_qty[tk] = 0.0 if rem <= 1e-8 else rem
                if tx.unit_price > 0:
                    state.rv_last_price[tk] = tx.unit_price
                elif tx.total_amount > 0:
                    state.rv_last_price[tk] = tx.total_amount / qty
            sells_d += max(0.0, tx.total_amount - fees)
        elif tx.tx_type == TransactionType.BONUS:
            qty = max(0.0, tx.quantity)
            if qty > 0:
                state.rv_qty[tk] = state.rv_qty.get(tk, 0.0) + qty
        elif tx.tx_type == TransactionType.SPLIT:
            if tx.unit_price > 1.0 and tx.total_amount == 0.0:
                cur_qty = state.rv_qty.get(tk, 0.0)
                if cur_qty > 0:
                    state.rv_qty[tk] = cur_qty * tx.unit_price
                    last_px = state.rv_last_price.get(tk, 0.0)
                    if last_px > 0:
                        state.rv_last_price[tk] = last_px / tx.unit_price
            elif tx.quantity > 0:
                state.rv_qty[tk] = state.rv_qty.get(tk, 0.0) + tx.quantity
        elif tx.tx_type == TransactionType.INPLIT:
            cur_qty = state.rv_qty.get(tk, 0.0)
            if tx.unit_price > 1.0 and cur_qty > 0:
                new_q = cur_qty / tx.unit_price
                state.rv_qty[tk] = 0.0 if new_q <= 1e-8 else new_q
                last_px = state.rv_last_price.get(tk, 0.0)
                if last_px > 0:
                    state.rv_last_price[tk] = last_px * tx.unit_price
            elif 0.0 < tx.quantity < cur_qty:
                new_q = cur_qty - tx.quantity
                state.rv_qty[tk] = 0.0 if new_q <= 1e-8 else new_q
            elif tx.quantity >= cur_qty and tx.quantity > 0:
                state.rv_qty[tk] = 0.0
        elif tx.tx_type == TransactionType.AMORTIZATION:
            cur_qty = state.rv_qty.get(tk, 0.0)
            amort = (
                tx.total_amount
                if tx.total_amount > 0
                else cur_qty * max(0.0, tx.unit_price)
            )
            if amort > 0:
                amort_d += amort
        elif tx.tx_type == TransactionType.DEPOSIT:
            amt = max(0.0, tx.total_amount)
            if amt > 0:
                state.rf_balance[tk] = state.rf_balance.get(tk, 0.0) + amt
            deposits_d += amt + fees
        elif tx.tx_type == TransactionType.WITHDRAW:
            amt = max(0.0, tx.total_amount)
            if amt > 0:
                state.rf_balance[tk] = max(0.0, state.rf_balance.get(tk, 0.0) - amt)
            withdraws_d += max(0.0, amt - fees)

    return buys_d, deposits_d, sells_d, withdraws_d, amort_d


def _evaluate_day_portfolio(state: _RebuildState, ref_date: date) -> float:
    total = 0.0
    for ticker, qty in state.rv_qty.items():
        if qty <= 0:
            continue
        price = _latest_price_up_to(state, ticker, ref_date)
        asset = state.assets_by_ticker.get(ticker)
        if price is None and asset is not None and asset.avg_price > 0:
            price = asset.avg_price
        if price is None:
            last_px = state.rv_last_price.get(ticker, 0.0)
            if last_px > 0:
                price = last_px
        if price is None and asset is not None and asset.current_price > 0:
            price = asset.current_price
        if price is not None and price > 0:
            total += qty * price

    for bal in state.rf_balance.values():
        if bal > 0:
            total += bal

    return round(total, 2)


def rebuild_portfolio_snapshots(
    session: Session,
    as_of: date | None = None,
) -> int:
    """Reconstrói a curva diária de ``PortfolioSnapshot`` (TWR) a partir do ledger.

    Percorre da primeira movimentação/provento até ``as_of`` (hoje em BRT) nas
    datas de pregão existentes em ``PricePoint`` somadas às datas de eventos do
    ledger. Avalia posições RV pelo último ``PricePoint <= d`` (fallback
    ``Asset.avg_price`` ou último ``unit_price``) e RF pelo saldo acumulado
    corrigido pelo índice ``^CDI`` quando disponível.

    Convenção anti-dupla-contagem de proventos:
    ``net_flow_eff = (buys_d + deposits_d) - (sells_d + withdraws_d) - income_d``
    (alinhada a ``pluggy_sync.record_daily_snapshot``).
    Se o provento ficar fora da carteira rastreada, ``-income_d`` credita o
    retorno de renda na cota; se for reinvestido em ``BUY`` ou ``DEPOSIT``, o
    fluxo positivo da compra cancela ``-income_d`` e a valorização patrimonial
    contabiliza o retorno exatamente uma vez.

    Args:
        session: Sessão ativa do banco de dados.
        as_of: Data limite opcional (usa data atual em BRT quando omitida).

    Returns:
        Quantidade de registros ``PortfolioSnapshot`` gravados ou atualizados.
    """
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
    if not txs and not incomes:
        return 0

    event_dates: set[date] = {tx.trade_date for tx in txs} | {
        inc.pay_date for inc in incomes
    }
    first_date = min(event_dates)
    today = as_of or datetime.now(BRT).date()
    if first_date > today:
        today = first_date

    assets_by_ticker = {a.ticker: a for a in session.exec(select(Asset)).all()}
    price_rows = list(
        session.exec(
            select(PricePoint)
            .where(PricePoint.ref_date <= today)
            .order_by(col(PricePoint.ref_date))
        ).all()
    )

    price_series: dict[str, list[tuple[date, float]]] = defaultdict(list)
    trading_dates: set[date] = set()
    for pt in price_rows:
        price_series[pt.ticker].append((pt.ref_date, pt.close))
        if first_date <= pt.ref_date <= today:
            trading_dates.add(pt.ref_date)

    cdi_rates = dict(benchmarks.load_cached_daily_rates(session, benchmarks.CDI_TICKER))
    ipca_rates_list = benchmarks.load_cached_monthly_ipca_rates(session)
    ipca_by_ym = {(dt.year, dt.month): r for dt, r in ipca_rates_list}
    latest_ipca = ipca_rates_list[-1][1] if ipca_rates_list else 0.0

    txs_by_date: dict[date, list[Transaction]] = defaultdict(list)
    for tx in txs:
        if tx.trade_date <= today:
            txs_by_date[tx.trade_date].append(tx)

    incomes_by_date: dict[date, list[IncomeEvent]] = defaultdict(list)
    for inc in incomes:
        if inc.pay_date <= today:
            incomes_by_date[inc.pay_date].append(inc)

    has_pre_or_ipca_rf = any(
        a.divisible and (a.rf_indexer or "").strip().upper() in ("PRE", "IPCA")
        for a in assets_by_ticker.values()
    )
    rf_bdays: set[date] = set()
    if has_pre_or_ipca_rf and first_date < today:
        rf_bdays = set(benchmarks._business_days_after(first_date, today))

    timeline = sorted(
        trading_dates | rf_bdays | {d for d in event_dates if d <= today} | {today}
    )
    existing_snaps = {
        snap.ref_date: snap for snap in session.exec(select(PortfolioSnapshot)).all()
    }

    state = _RebuildState(
        rv_qty={},
        rv_last_price={},
        rf_balance={},
        price_series=price_series,
        price_cursors={},
        assets_by_ticker=assets_by_ticker,
    )

    prev_val: float | None = None
    prev_quota = 100.0
    now = datetime.now(UTC)
    written = 0

    for day in timeline:
        _accrue_rf_for_day(
            state,
            day,
            cdi_rates.get(day),
            ipca_by_ym=ipca_by_ym,
            latest_ipca=latest_ipca,
        )

        buys_d, deposits_d, sells_d, withdraws_d, amort_d = _apply_day_transactions(
            state, txs_by_date.get(day, ())
        )
        income_d = sum(max(0.0, inc.net_amount) for inc in incomes_by_date.get(day, ()))

        val_d = _evaluate_day_portfolio(state, day)
        effective_net_flow_d = (
            (buys_d + deposits_d) - (sells_d + withdraws_d) - income_d - amort_d
        )

        if prev_val is None or prev_val <= 0:
            quota_d = 100.0 if val_d > 0 else prev_quota
            if val_d > 0:
                prev_val = val_d
                prev_quota = quota_d
        else:
            quota_d = compute_next_quota(
                prev_val, prev_quota, val_d, effective_net_flow_d
            )
            prev_val = val_d
            prev_quota = quota_d

        snap = existing_snaps.get(day)
        if snap is None:
            snap = PortfolioSnapshot(
                ref_date=day,
                total_value=val_d,
                net_flow=round(effective_net_flow_d, 2),
                quota_value=quota_d,
                income_received=round(income_d, 2),
                created_at=now,
            )
            existing_snaps[day] = snap
        else:
            snap.total_value = val_d
            snap.net_flow = round(effective_net_flow_d, 2)
            snap.quota_value = quota_d
            snap.income_received = round(income_d, 2)
            snap.created_at = now
        session.add(snap)
        written += 1

    session.commit()
    return written


RECONCILIATION_RV_QTY_TOL = 1e-4
RECONCILIATION_RV_AVG_PRICE_TOL = 0.02
RECONCILIATION_RF_PRINCIPAL_TOL = 0.02


def build_reconciliation_report(session: Session) -> dict[str, object]:
    """Compara custódia atual (``Asset``) com o histórico calculado do ledger.

    - Renda Variável (``divisible=False``): compara ``Asset.quantity`` e
      ``Asset.avg_price`` contra ``compute_position_from_ledger``, usando
      tolerância ``|qty_diff| <= 1e-4`` e ``|avg_price_diff| <= 0.02``.
    - Renda Fixa (``divisible=True``): compara ``Asset.principal_cost`` contra
      ``DEPOSIT - WITHDRAW`` acumulados no ledger (tolerância ``<= 0.02``).

    Args:
        session: Sessão ativa do banco de dados.

    Returns:
        Dicionário com ``summary`` e lista ``items`` auditável por ticker.
    """
    assets = list(session.exec(select(Asset)).all())
    by_ticker = {a.ticker: a for a in assets}

    txs = list(
        session.exec(
            select(Transaction).order_by(
                col(Transaction.trade_date), col(Transaction.id)
            )
        ).all()
    )
    txs_by_ticker: dict[str, list[Transaction]] = defaultdict(list)
    for tx in txs:
        txs_by_ticker[tx.ticker].append(tx)

    ordered_tickers = sorted(set(by_ticker.keys()) | set(txs_by_ticker.keys()))
    items: list[dict[str, object]] = []
    counts: dict[str, int] = defaultdict(int)
    total_realized_pnl = 0.0

    for ticker in ordered_tickers:
        asset = by_ticker.get(ticker)
        t_list = txs_by_ticker.get(ticker, [])
        entries = [
            LedgerEntry(
                trade_date=t.trade_date,
                tx_type=t.tx_type,
                quantity=t.quantity,
                unit_price=t.unit_price,
                total_amount=t.total_amount,
                fees=t.fees,
            )
            for t in t_list
        ]

        if asset is not None and asset.divisible:
            deposits = sum(
                t.total_amount for t in t_list if t.tx_type == TransactionType.DEPOSIT
            )
            withdraws = sum(
                t.total_amount for t in t_list if t.tx_type == TransactionType.WITHDRAW
            )
            ledger_net_principal = round(deposits - withdraws, 2)
            custody_principal = (
                round(asset.principal_cost, 2)
                if asset.principal_cost is not None
                else None
            )
            principal_diff = (
                round(custody_principal - ledger_net_principal, 2)
                if custody_principal is not None
                else None
            )
            if not t_list:
                status = "no_ledger" if asset.balance > 0 else "matched"
            elif custody_principal is None:
                status = "missing_principal_cost"
            elif (
                principal_diff is not None
                and abs(principal_diff) <= RECONCILIATION_RF_PRINCIPAL_TOL
            ):
                status = "matched"
            else:
                status = "divergent"

            counts[status] += 1
            items.append(
                {
                    "ticker": ticker,
                    "divisible": True,
                    "status": status,
                    "transactions_count": len(t_list),
                    "custody_quantity": None,
                    "ledger_quantity": None,
                    "qty_diff": None,
                    "custody_avg_price": None,
                    "ledger_avg_price": None,
                    "avg_price_diff": None,
                    "custody_principal_cost": custody_principal,
                    "ledger_net_principal": ledger_net_principal,
                    "principal_diff": principal_diff,
                    "ledger_total_cost": ledger_net_principal,
                    "realized_pnl_brl": 0.0,
                }
            )
            continue

        calc = compute_position_from_ledger(entries)
        total_realized_pnl += calc.realized_pnl
        if asset is None:
            if calc.quantity <= RECONCILIATION_RV_QTY_TOL and calc.realized_pnl == 0.0:
                continue
            status = (
                "missing_in_custody"
                if calc.quantity > RECONCILIATION_RV_QTY_TOL
                else "matched"
            )
            counts[status] += 1
            items.append(
                {
                    "ticker": ticker,
                    "divisible": False,
                    "status": status,
                    "transactions_count": len(t_list),
                    "custody_quantity": 0.0,
                    "ledger_quantity": calc.quantity,
                    "qty_diff": round(-calc.quantity, 6),
                    "custody_avg_price": 0.0,
                    "ledger_avg_price": calc.avg_price,
                    "avg_price_diff": round(-calc.avg_price, 4),
                    "custody_principal_cost": None,
                    "ledger_net_principal": None,
                    "principal_diff": None,
                    "ledger_total_cost": calc.total_cost,
                    "realized_pnl_brl": calc.realized_pnl,
                }
            )
            continue

        qty_diff = round(asset.quantity - calc.quantity, 6)
        avg_price_diff = round(asset.avg_price - calc.avg_price, 4)
        if not t_list:
            status = "no_ledger" if asset.quantity > 0 else "matched"
        elif (
            abs(qty_diff) <= RECONCILIATION_RV_QTY_TOL
            and abs(avg_price_diff) <= RECONCILIATION_RV_AVG_PRICE_TOL
        ):
            status = "matched"
        else:
            status = "divergent"

        counts[status] += 1
        items.append(
            {
                "ticker": ticker,
                "divisible": False,
                "status": status,
                "transactions_count": len(t_list),
                "custody_quantity": round(asset.quantity, 6),
                "ledger_quantity": calc.quantity,
                "qty_diff": qty_diff,
                "custody_avg_price": round(asset.avg_price, 4),
                "ledger_avg_price": calc.avg_price,
                "avg_price_diff": avg_price_diff,
                "custody_principal_cost": None,
                "ledger_net_principal": None,
                "principal_diff": None,
                "ledger_total_cost": calc.total_cost,
                "realized_pnl_brl": calc.realized_pnl,
            }
        )

    return {
        "summary": {
            "total_items": len(items),
            "matched_count": counts["matched"],
            "divergent_count": counts["divergent"],
            "no_ledger_count": counts["no_ledger"],
            "missing_principal_cost_count": counts["missing_principal_cost"],
            "missing_in_custody_count": counts["missing_in_custody"],
            "total_realized_pnl_brl": round(total_realized_pnl, 2),
            "tolerances": {
                "rv_qty": RECONCILIATION_RV_QTY_TOL,
                "rv_avg_price": RECONCILIATION_RV_AVG_PRICE_TOL,
                "rf_principal": RECONCILIATION_RF_PRINCIPAL_TOL,
            },
        },
        "items": items,
    }


CROSS_SOURCE_DEDUP_TOLERANCE_BRL = 0.05


@dataclass
class CrossSourceDedupIndex:
    """Índice multiset em memória para deduplicação bidirecional B3 <-> Pluggy."""

    tx_amounts: dict[tuple[date, str, TransactionType], list[float]]
    inc_amounts: dict[tuple[date, str, IncomeType], list[float]]

    def consume_tx(
        self,
        ref_date: date,
        ticker: str,
        tx_type: TransactionType,
        amount: float,
        tolerance: float = CROSS_SOURCE_DEDUP_TOLERANCE_BRL,
    ) -> bool:
        """Verifica e consome lançamento equivalente de outra fonte (1 para 1)."""
        key = (ref_date, ticker.upper(), tx_type)
        candidates = self.tx_amounts.get(key)
        if not candidates:
            return False
        for idx, existing in enumerate(candidates):
            if abs(amount - existing) <= tolerance:
                candidates.pop(idx)
                return True
        return False

    def consume_income(
        self,
        pay_date: date,
        ticker: str,
        income_type: IncomeType,
        net_amount: float,
        tolerance: float = CROSS_SOURCE_DEDUP_TOLERANCE_BRL,
    ) -> bool:
        """Verifica e consome provento equivalente de outra fonte (1 para 1)."""
        key = (pay_date, ticker.upper(), income_type)
        candidates = self.inc_amounts.get(key)
        if not candidates:
            return False
        for idx, existing in enumerate(candidates):
            if abs(net_amount - existing) <= tolerance:
                candidates.pop(idx)
                return True
        return False


def build_cross_source_dedup_index(
    session: Session,
    *,
    only_source: str | None = None,
    exclude_source: str | None = None,
) -> CrossSourceDedupIndex:
    """Carrega transações e proventos de fontes existentes para deduplicação.

    Args:
        session: Sessão ativa do banco de dados.
        only_source: Se informado, indexa apenas registros dessa origem.
        exclude_source: Se informado, indexa apenas registros de outras origens.

    Returns:
        ``CrossSourceDedupIndex`` pronto para consumo 1-para-1.
    """
    tx_stmt = select(Transaction)
    inc_stmt = select(IncomeEvent)
    if only_source is not None:
        tx_stmt = tx_stmt.where(Transaction.source == only_source)
        inc_stmt = inc_stmt.where(IncomeEvent.source == only_source)
    elif exclude_source is not None:
        tx_stmt = tx_stmt.where(Transaction.source != exclude_source)
        inc_stmt = inc_stmt.where(IncomeEvent.source != exclude_source)

    tx_amounts: dict[tuple[date, str, TransactionType], list[float]] = defaultdict(list)
    for tx in session.exec(tx_stmt).all():
        tx_amounts[(tx.trade_date, tx.ticker.upper(), tx.tx_type)].append(
            tx.total_amount
        )

    inc_amounts: dict[tuple[date, str, IncomeType], list[float]] = defaultdict(list)
    for inc in session.exec(inc_stmt).all():
        inc_amounts[(inc.pay_date, inc.ticker.upper(), inc.income_type)].append(
            inc.net_amount
        )

    return CrossSourceDedupIndex(tx_amounts=tx_amounts, inc_amounts=inc_amounts)


def reconcile_asset_from_ledger(session: Session, ticker: str) -> Asset | None:
    """Recalcula ``quantity`` e ``avg_price`` de um ativo RV usando o ledger.

    Não altera ativos divisíveis (RF) nem cria ativos inexistentes.

    Args:
        session: Sessão ativa do banco de dados.
        ticker: Código do ativo a reconciliar.

    Returns:
        ``Asset`` atualizado ou ``None`` se inexistente ou divisível.
    """
    clean_ticker = ticker.strip().upper()
    asset = session.exec(select(Asset).where(Asset.ticker == clean_ticker)).first()
    if asset is None and ticker.strip() != clean_ticker:
        asset = session.exec(
            select(Asset).where(Asset.ticker == ticker.strip())
        ).first()
    if asset is None or asset.divisible:
        return None

    txs = list(
        session.exec(
            select(Transaction)
            .where(col(Transaction.ticker).in_([asset.ticker, clean_ticker]))
            .order_by(col(Transaction.trade_date), col(Transaction.id))
        ).all()
    )
    if not txs:
        return asset
    entries = [
        LedgerEntry(
            trade_date=t.trade_date,
            tx_type=t.tx_type,
            quantity=t.quantity,
            unit_price=t.unit_price,
            total_amount=t.total_amount,
            fees=t.fees,
        )
        for t in txs
    ]
    calc = compute_position_from_ledger(entries)
    asset.quantity = calc.quantity
    asset.avg_price = calc.avg_price
    session.add(asset)
    return asset


def _benchmark_close_at_or_before(
    session: Session, ticker: str, ref_date: date
) -> float | None:
    val = session.exec(
        select(PricePoint.close)
        .where(
            PricePoint.ticker == ticker,
            PricePoint.ref_date <= ref_date,
        )
        .order_by(col(PricePoint.ref_date).desc())
        .limit(1)
    ).first()
    if val is None or not math.isfinite(float(val)):
        return None
    return float(val)


def record_decision_snapshot(
    session: Session,
    tx: Transaction,
    decision_source: str,
) -> DecisionSnapshot | None:
    """Captura silenciosamente o contexto 1:1 no momento de uma ordem BUY/SELL.

    Respeita regra estrita anti-look-ahead:
    - Benchmarks (``^CDI``, ``^BVSP``, ``IFIX``) consultam apenas
      ``PricePoint.ref_date <= tx.trade_date``.
    - Estado vivo (valuation, desvio da classe, DY esperado e Sharpe da carteira)
      só é gravado quando ``abs((today_brt - tx.trade_date).days) <= 3``;
      operações retroativas recebem ``None`` nesses campos.
    - Nunca aborta a transação em caso de falha (registra ``logger.warning``).

    Args:
        session: Sessão ativa do banco de dados (com ``tx.id`` já populado).
        tx: Transação já inserida e flushed no banco.
        decision_source: Origem da decisão (``"rebalance_engine"``, ``"manual"``,
            ``"pluggy"`` ou ``"b3"``).

    Returns:
        ``DecisionSnapshot`` criado/existente ou ``None`` para outros tipos/falhas.
    """
    if tx.tx_type not in (TransactionType.BUY, TransactionType.SELL):
        return None
    if tx.id is None:
        return None

    existing = session.exec(
        select(DecisionSnapshot).where(DecisionSnapshot.transaction_id == tx.id)
    ).first()
    if existing is not None:
        return existing

    try:
        exec_price = (
            round(float(tx.unit_price), 4)
            if tx.unit_price > 0
            else (
                round(float(tx.total_amount) / float(tx.quantity), 4)
                if tx.quantity > 0
                else 0.0
            )
        )
        cdi_idx = _benchmark_close_at_or_before(
            session, benchmarks.CDI_TICKER, tx.trade_date
        )
        ibov_close = _benchmark_close_at_or_before(session, "^BVSP", tx.trade_date)
        ifix_close = _benchmark_close_at_or_before(
            session, benchmarks.IFIX_TICKER, tx.trade_date
        )

        valuation_status: str | None = None
        consensus_ceiling: float | None = None
        margin_of_safety_pct: float | None = None
        expected_dy_pct: float | None = None
        class_diff_pp: float | None = None
        portfolio_sharpe_at_trade: float | None = None

        today_brt = datetime.now(BRT).date()
        if abs((today_brt - tx.trade_date).days) <= 3:
            from app.services import analytics, metrics, portfolio, valuation

            clean_ticker = tx.ticker.strip().upper()
            asset = session.exec(
                select(Asset).where(Asset.ticker == clean_ticker)
            ).first()
            if asset is None and tx.ticker.strip() != clean_ticker:
                asset = session.exec(
                    select(Asset).where(Asset.ticker == tx.ticker.strip())
                ).first()

            if asset is not None and not asset.divisible and asset.id is not None:
                cls_obj = session.get(AssetClass, asset.asset_class_id)
                cls_name = cls_obj.name if cls_obj is not None else tx.asset_class
                fund = session.exec(
                    select(AssetFundamentals).where(
                        AssetFundamentals.asset_id == asset.id
                    )
                ).first()
                wl = session.exec(
                    select(WatchlistAsset).where(WatchlistAsset.ticker == clean_ticker)
                ).first()
                val_res = valuation.evaluate_asset(
                    valuation.ValuationInput(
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
                        drawdown_52w=wl.drawdown_52w if wl else None,
                        debt_to_equity=wl.debt_to_equity if wl else None,
                        profit_margin=wl.profit_margin if wl else None,
                        asset_type=(
                            asset.asset_type.value if asset.asset_type else None
                        ),
                    )
                )
                valuation_status = val_res.status
                consensus_ceiling = val_res.consensus_ceiling
                margin_of_safety_pct = val_res.margin_of_safety_pct
                expected_dy_pct = val_res.dy_pct

            summary = portfolio.summary(session)
            for grp in summary.groups:
                if (
                    asset is not None and grp.asset_class.id == asset.asset_class_id
                ) or (
                    tx.asset_class
                    and grp.asset_class.name.lower() == tx.asset_class.strip().lower()
                ):
                    class_diff_pp = round(grp.diff, 2)
                    break

            port_returns, rf_series = analytics.compute_portfolio_daily_series(session)
            if len(port_returns) >= 2:
                use_cdi = len(rf_series) == len(port_returns)
                sharpe_audit = metrics.calculate_sharpe_ratio(
                    port_returns,
                    rf_daily_series=rf_series if use_cdi else None,
                )
                if sharpe_audit.value is not None and math.isfinite(sharpe_audit.value):
                    portfolio_sharpe_at_trade = round(float(sharpe_audit.value), 4)

        snap = DecisionSnapshot(
            transaction_id=tx.id,
            decision_source=decision_source,
            exec_price=exec_price,
            valuation_status=valuation_status,
            consensus_ceiling=consensus_ceiling,
            margin_of_safety_pct=margin_of_safety_pct,
            class_diff_pp=class_diff_pp,
            bench_cdi_idx=cdi_idx,
            bench_ibov_close=ibov_close,
            bench_ifix_close=ifix_close,
            portfolio_sharpe_at_trade=portfolio_sharpe_at_trade,
            expected_dy_pct=expected_dy_pct,
            created_at=datetime.now(UTC),
        )
        session.add(snap)
        return snap
    except (
        SQLAlchemyError,
        ValueError,
        RuntimeError,
        LookupError,
        ArithmeticError,
        OSError,
    ) as exc:
        logger.warning(
            "Falha ao registrar DecisionSnapshot para tx_id=%s: %s",
            tx.id,
            exc,
        )
        return None


def _extract_closed_meta(
    raw_meta: ClosedPositionMeta | Mapping[str, object] | None,
    entries: Sequence[LedgerEntry],
) -> ClosedPositionMeta:
    inferred_div = any(
        e.tx_type in (TransactionType.DEPOSIT, TransactionType.WITHDRAW)
        for e in entries
    )
    if raw_meta is None:
        return ClosedPositionMeta(divisible=inferred_div)
    if isinstance(raw_meta, ClosedPositionMeta):
        return ClosedPositionMeta(
            asset_type=raw_meta.asset_type,
            asset_class=raw_meta.asset_class,
            divisible=raw_meta.divisible or inferred_div,
            custody_active=raw_meta.custody_active,
        )
    raw_active = raw_meta.get("custody_active")
    custody_active = raw_active if isinstance(raw_active, bool) else None
    raw_div = raw_meta.get("divisible")
    divisible = bool(raw_div) if isinstance(raw_div, bool) else inferred_div
    return ClosedPositionMeta(
        asset_type=str(raw_meta.get("asset_type") or ""),
        asset_class=str(raw_meta.get("asset_class") or ""),
        divisible=divisible or inferred_div,
        custody_active=custody_active,
    )


def _simulate_rv_closed(
    entries: Sequence[LedgerEntry],
) -> tuple[date, date, int, float, float, float, float, float] | None:
    ordered = [
        entry
        for _, entry in sorted(
            enumerate(entries), key=lambda pair: (pair[1].trade_date, pair[0])
        )
    ]
    qty = 0.0
    total_cost = 0.0
    avg_price = 0.0
    qty_sold = 0.0
    cost_sold_brl = 0.0
    proceeds_brl = 0.0
    fees_brl = 0.0
    excess_amort_brl = 0.0
    has_exit = False
    opened_at: date | None = None
    cycle_open_date: date | None = None
    closed_at: date | None = None
    holding_days = 0

    for entry in ordered:
        fees = max(0.0, entry.fees)
        if entry.tx_type == TransactionType.BUY:
            if entry.quantity <= 0:
                continue
            gross = (
                entry.quantity * entry.unit_price
                if entry.unit_price > 0
                else entry.total_amount
            )
            if qty <= RECONCILIATION_RV_QTY_TOL:
                cycle_open_date = entry.trade_date
            if opened_at is None:
                opened_at = entry.trade_date
            total_cost += max(0.0, gross) + fees
            fees_brl += fees
            qty += entry.quantity
            avg_price = total_cost / qty if qty > 0 else 0.0
        elif entry.tx_type == TransactionType.SELL:
            if entry.quantity <= 0 or qty <= 0:
                continue
            has_exit = True
            sold = min(entry.quantity, qty)
            if entry.unit_price > 0:
                gross_proceeds = sold * entry.unit_price
            elif entry.quantity > 0 and sold < entry.quantity:
                gross_proceeds = entry.total_amount * (sold / entry.quantity)
            else:
                gross_proceeds = entry.total_amount
            cost_sold_brl += sold * avg_price
            proceeds_brl += max(0.0, gross_proceeds) - fees
            fees_brl += fees
            qty_sold += sold
            qty = max(0.0, qty - sold)
            if qty <= RECONCILIATION_RV_QTY_TOL:
                if cycle_open_date is not None:
                    holding_days += max(0, (entry.trade_date - cycle_open_date).days)
                    cycle_open_date = None
                closed_at = entry.trade_date
                if qty <= 1e-8:
                    qty = 0.0
                    total_cost = 0.0
                    avg_price = 0.0
                else:
                    total_cost = qty * avg_price
            else:
                total_cost = qty * avg_price
        elif entry.tx_type == TransactionType.BONUS:
            if entry.quantity <= 0:
                continue
            if qty <= RECONCILIATION_RV_QTY_TOL:
                cycle_open_date = entry.trade_date
            if opened_at is None:
                opened_at = entry.trade_date
            qty += entry.quantity
            total_cost += max(0.0, entry.total_amount)
            avg_price = total_cost / qty if qty > 0 else 0.0
        elif entry.tx_type == TransactionType.SPLIT:
            if entry.unit_price > 1.0 and entry.total_amount == 0.0 and qty > 0:
                qty *= entry.unit_price
                avg_price = total_cost / qty
            elif entry.quantity > 0:
                qty += entry.quantity
                avg_price = total_cost / qty if qty > 0 else 0.0
        elif entry.tx_type == TransactionType.INPLIT:
            if entry.unit_price > 1.0 and qty > 0:
                qty /= entry.unit_price
            elif 0.0 < entry.quantity < qty:
                qty -= entry.quantity
            elif entry.quantity >= qty and entry.quantity > 0:
                qty = 0.0
            if qty <= 1e-8:
                qty = 0.0
                total_cost = 0.0
                avg_price = 0.0
                cycle_open_date = None
            else:
                avg_price = total_cost / qty
        elif entry.tx_type == TransactionType.AMORTIZATION:
            amort = (
                entry.total_amount
                if entry.total_amount > 0
                else qty * max(0.0, entry.unit_price)
            )
            if amort > 0 and qty > 0:
                excess_amort_brl += max(0.0, amort - total_cost)
                total_cost = max(0.0, total_cost - amort)
                avg_price = total_cost / qty

    if (
        not has_exit
        or qty > RECONCILIATION_RV_QTY_TOL
        or opened_at is None
        or closed_at is None
        or qty_sold <= 0
    ):
        return None

    return (
        opened_at,
        closed_at,
        holding_days,
        qty_sold,
        cost_sold_brl,
        proceeds_brl,
        fees_brl,
        excess_amort_brl,
    )


def _simulate_rf_closed(
    entries: Sequence[LedgerEntry],
) -> tuple[date, date, int, float, float, float] | None:
    ordered = [
        entry
        for _, entry in sorted(
            enumerate(entries), key=lambda pair: (pair[1].trade_date, pair[0])
        )
    ]
    rf_principal = 0.0
    total_deposited = 0.0
    proceeds_brl = 0.0
    fees_brl = 0.0
    has_exit = False
    opened_at: date | None = None
    cycle_open_date: date | None = None
    closed_at: date | None = None
    holding_days = 0

    for entry in ordered:
        fees = max(0.0, entry.fees)
        if entry.tx_type in (TransactionType.DEPOSIT, TransactionType.BUY):
            dep = (
                entry.total_amount
                if entry.total_amount > 0
                else entry.quantity * max(0.0, entry.unit_price)
            )
            if dep <= 0:
                continue
            if rf_principal <= 0.01:
                cycle_open_date = entry.trade_date
            if opened_at is None:
                opened_at = entry.trade_date
            rf_principal += dep + fees
            total_deposited += dep + fees
            fees_brl += fees
        elif entry.tx_type in (TransactionType.WITHDRAW, TransactionType.SELL):
            gross = (
                entry.total_amount
                if entry.total_amount > 0
                else entry.quantity * max(0.0, entry.unit_price)
            )
            if gross <= 0:
                continue
            has_exit = True
            proceeds_brl += max(0.0, gross) - fees
            fees_brl += fees
            rf_principal = max(0.0, rf_principal - gross)
            if rf_principal <= 0.01:
                if cycle_open_date is not None:
                    holding_days += max(0, (entry.trade_date - cycle_open_date).days)
                    cycle_open_date = None
                closed_at = entry.trade_date

    if not has_exit or rf_principal > 0.01 or opened_at is None or closed_at is None:
        return None

    return (
        opened_at,
        closed_at,
        holding_days,
        total_deposited,
        proceeds_brl,
        fees_brl,
    )


def compute_closed_positions(
    entries_by_ticker: Mapping[str, Sequence[LedgerEntry]],
    incomes_by_ticker: Mapping[str, Sequence[IncomeLike]] | None = None,
    meta_by_ticker: Mapping[str, ClosedPositionMeta | Mapping[str, object]]
    | None = None,
) -> ClosedPositionsReport:
    """Apura posições encerradas estilo Ward a partir do histórico puro do ledger.

    Um ticker entra em ``items`` se, e somente se:
    - Teve ao menos uma saída (``SELL`` em RV ou ``WITHDRAW`` em RF);
    - Sua posição final está zerada (``qty <= 1e-4`` em RV ou saldo líquido
      ``<= 0.01`` em RF) e ``custody_active`` não indica posição aberta.

    Suporta múltiplos ciclos (compra -> zera -> recompra -> zera), acumulando
    custo vendido, valor vendido líquido, taxas, dias posicionados e proventos.

    Args:
        entries_by_ticker: Mapa ``ticker -> sequência de LedgerEntry``.
        incomes_by_ticker: Mapa opcional ``ticker -> sequência de proventos``.
        meta_by_ticker: Metadados opcionais (``asset_type``, ``asset_class``,
            ``divisible`` e ``custody_active``).

    Returns:
        ``ClosedPositionsReport`` ordenado por ``closed_at`` decrescente.
    """
    incomes_map = incomes_by_ticker or {}
    meta_map = meta_by_ticker or {}
    items: list[ClosedPosition] = []

    for ticker, entries in entries_by_ticker.items():
        if not entries:
            continue
        meta = _extract_closed_meta(meta_map.get(ticker), entries)
        if meta.custody_active is True:
            continue

        excess_amort_brl = 0.0
        if meta.divisible:
            rf_sim = _simulate_rf_closed(entries)
            if rf_sim is None:
                continue
            (
                opened_at,
                closed_at,
                holding_days,
                cost_sold_brl,
                proceeds_brl,
                fees_brl,
            ) = rf_sim
            qty_sold = 0.0
            avg_buy_price = 0.0
            avg_sell_price = 0.0
        else:
            rv_sim = _simulate_rv_closed(entries)
            if rv_sim is None:
                continue
            (
                opened_at,
                closed_at,
                holding_days,
                qty_sold,
                cost_sold_brl,
                proceeds_brl,
                fees_brl,
                excess_amort_brl,
            ) = rv_sim
            avg_buy_price = cost_sold_brl / qty_sold if qty_sold > 0 else 0.0
            avg_sell_price = proceeds_brl / qty_sold if qty_sold > 0 else 0.0

        dividends_brl = 0.0
        other_income_brl = excess_amort_brl
        for inc in incomes_map.get(ticker, ()):
            amt = max(0.0, float(inc.net_amount))
            if amt <= 0:
                continue
            if inc.income_type in (
                IncomeType.DIVIDENDO,
                IncomeType.JCP,
                IncomeType.RENDIMENTO_FII,
            ):
                dividends_brl += amt
            else:
                other_income_brl += amt

        capital_gain_brl = proceeds_brl - cost_sold_brl
        capital_gain_pct = (
            (capital_gain_brl / cost_sold_brl) * 100.0 if cost_sold_brl > 0 else 0.0
        )
        total_return_brl = capital_gain_brl + dividends_brl + other_income_brl
        total_return_pct = (
            (total_return_brl / cost_sold_brl) * 100.0 if cost_sold_brl > 0 else 0.0
        )

        items.append(
            ClosedPosition(
                ticker=ticker,
                asset_type=meta.asset_type
                or ("rf_titulo" if meta.divisible else "acao"),
                asset_class=meta.asset_class,
                divisible=meta.divisible,
                opened_at=opened_at,
                closed_at=closed_at,
                holding_days=max(0, holding_days),
                qty_sold=round(qty_sold, 6),
                avg_buy_price=round(avg_buy_price, 4),
                avg_sell_price=round(avg_sell_price, 4),
                cost_sold_brl=round(cost_sold_brl, 2),
                proceeds_brl=round(proceeds_brl, 2),
                fees_brl=round(fees_brl, 2),
                capital_gain_brl=round(capital_gain_brl, 2),
                capital_gain_pct=round(capital_gain_pct, 2),
                dividends_brl=round(dividends_brl, 2),
                other_income_brl=round(other_income_brl, 2),
                total_return_brl=round(total_return_brl, 2),
                total_return_pct=round(total_return_pct, 2),
            )
        )

    items.sort(key=lambda pos: (pos.closed_at, pos.ticker), reverse=True)

    total_cost = round(sum(p.cost_sold_brl for p in items), 2)
    total_proc = round(sum(p.proceeds_brl for p in items), 2)
    total_fees = round(sum(p.fees_brl for p in items), 2)
    total_gain = round(sum(p.capital_gain_brl for p in items), 2)
    total_divs = round(sum(p.dividends_brl for p in items), 2)
    total_other = round(sum(p.other_income_brl for p in items), 2)
    total_ret = round(sum(p.total_return_brl for p in items), 2)
    total_gain_pct = (
        round((total_gain / total_cost) * 100.0, 2) if total_cost > 0 else 0.0
    )
    total_ret_pct = (
        round((total_ret / total_cost) * 100.0, 2) if total_cost > 0 else 0.0
    )

    summary = ClosedPositionsSummary(
        assets_count=len(items),
        total_cost_sold_brl=total_cost,
        total_proceeds_brl=total_proc,
        total_fees_brl=total_fees,
        total_capital_gain_brl=total_gain,
        total_capital_gain_pct=total_gain_pct,
        total_dividends_brl=total_divs,
        total_other_income_brl=total_other,
        total_return_brl=total_ret,
        total_return_pct=total_ret_pct,
    )
    return ClosedPositionsReport(summary=summary, items=tuple(items))


def build_closed_positions_report(session: Session) -> ClosedPositionsReport:
    """Carrega ledger e custódia do banco e gera ``ClosedPositionsReport``.

    Args:
        session: Sessão ativa do banco de dados.

    Returns:
        ``ClosedPositionsReport`` pronto para API v1 e templates.
    """
    from app.services.valuation import infer_asset_type

    classes = {
        c.id: c.name for c in session.exec(select(AssetClass)).all() if c.id is not None
    }
    assets = list(session.exec(select(Asset)).all())
    asset_by_upper = {a.ticker.strip().upper(): a for a in assets}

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

    entries_by_ticker: dict[str, list[LedgerEntry]] = defaultdict(list)
    tx_class_by_ticker: dict[str, str] = {}
    for tx in txs:
        upper_key = tx.ticker.strip().upper()
        matched = asset_by_upper.get(upper_key)
        canonical = matched.ticker if matched is not None else tx.ticker.strip()
        if not canonical:
            continue
        entries_by_ticker[canonical].append(
            LedgerEntry(
                trade_date=tx.trade_date,
                tx_type=tx.tx_type,
                quantity=tx.quantity,
                unit_price=tx.unit_price,
                total_amount=tx.total_amount,
                fees=tx.fees,
            )
        )
        if tx.asset_class.strip() and canonical not in tx_class_by_ticker:
            tx_class_by_ticker[canonical] = tx.asset_class.strip()

    incomes_by_ticker: dict[str, list[LedgerIncome]] = defaultdict(list)
    for inc in incomes:
        upper_key = inc.ticker.strip().upper()
        matched = asset_by_upper.get(upper_key)
        canonical = matched.ticker if matched is not None else inc.ticker.strip()
        if not canonical:
            continue
        incomes_by_ticker[canonical].append(
            LedgerIncome(
                pay_date=inc.pay_date,
                income_type=inc.income_type,
                net_amount=inc.net_amount,
            )
        )

    meta_by_ticker: dict[str, ClosedPositionMeta] = {}
    for canonical, entries in entries_by_ticker.items():
        asset = asset_by_upper.get(canonical.upper())
        if asset is not None:
            cls_name = classes.get(asset.asset_class_id, "") or tx_class_by_ticker.get(
                canonical, ""
            )
            atype = (
                asset.asset_type.value
                if asset.asset_type is not None
                else infer_asset_type(canonical, asset.divisible, cls_name)
            )
            custody_active = (
                asset.balance > 0.01
                if asset.divisible
                else asset.quantity > RECONCILIATION_RV_QTY_TOL
            )
            meta_by_ticker[canonical] = ClosedPositionMeta(
                asset_type=atype,
                asset_class=cls_name,
                divisible=asset.divisible,
                custody_active=custody_active,
            )
        else:
            cls_name = tx_class_by_ticker.get(canonical, "")
            is_div = any(
                e.tx_type in (TransactionType.DEPOSIT, TransactionType.WITHDRAW)
                for e in entries
            )
            atype = infer_asset_type(canonical, is_div, cls_name)
            meta_by_ticker[canonical] = ClosedPositionMeta(
                asset_type=atype,
                asset_class=cls_name,
                divisible=is_div,
                custody_active=None,
            )

    return compute_closed_positions(
        entries_by_ticker,
        incomes_by_ticker,
        meta_by_ticker,
    )
