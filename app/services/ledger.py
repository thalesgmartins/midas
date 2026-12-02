"""Motor puro do Ledger: Preço Médio, sistema de cotas e classificação Pluggy."""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from app.database.models import IncomeType, TransactionType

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
        elif entry.tx_type == TransactionType.SPLIT and entry.quantity > 0:
            qty += entry.quantity
            avg_price = total_cost / qty if qty > 0 else 0.0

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
    ``quantity=None``).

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
    effective_amount = abs(
        net_amount if net_amount is not None and net_amount != 0 else (amount or 0.0)
    )

    is_income_type = tx_type_upper in _INCOME_TX_TYPES
    is_income_desc = qty is None and any(
        term in desc_folded for term in _INCOME_DESC_TERMS
    )
    if is_income_type or is_income_desc:
        if effective_amount <= 0:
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
            net_amount=round(effective_amount, 2),
            notes=desc_raw or tx_type_upper,
        )

    if meta.divisible:
        if tx_type_upper not in ("BUY", "SELL"):
            return None
        fees = _sum_expenses(raw_tx.get("expenses"), _RF_FEE_KEYS)
        mapped = (
            TransactionType.DEPOSIT
            if tx_type_upper == "BUY"
            else TransactionType.WITHDRAW
        )
        if effective_amount <= 0:
            return None
        return PluggyNormalizedTx(
            external_id=external_id,
            ticker=meta.ticker,
            asset_class=meta.class_name,
            tx_type=mapped,
            trade_date=tx_date,
            quantity=0.0,
            unit_price=0.0,
            total_amount=round(effective_amount, 2),
            fees=fees,
            notes=desc_raw,
        )

    if tx_type_upper not in ("BUY", "SELL"):
        return None
    if qty is None or qty <= 0:
        return None
    fees = _sum_expenses(raw_tx.get("expenses"), _RV_FEE_KEYS)
    price = (
        unit_val
        if unit_val is not None and unit_val > 0
        else (effective_amount / qty if effective_amount > 0 else 0.0)
    )
    gross_total = effective_amount if effective_amount > 0 else round(qty * price, 2)
    mapped = TransactionType.BUY if tx_type_upper == "BUY" else TransactionType.SELL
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
