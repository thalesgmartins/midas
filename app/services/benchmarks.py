"""Coleta BCB SGS (CDI/IPCA) e atualização CETIP de Renda Fixa pós-fixada."""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import orjson
from sqlmodel import Session, col, delete, select

from app.core import config
from app.database.models import Asset, PricePoint, Transaction, TransactionType
from app.services import http_client

logger = logging.getLogger(__name__)

BRT = ZoneInfo("America/Sao_Paulo")

CDI_TICKER = "^CDI"
IPCA_TICKER = "^IPCA"
IFIX_TICKER = "IFIX"
IBOV_TICKER = "^BVSP"

BCB_SGS_CDI = 12
BCB_SGS_IPCA = 433
BCB_SGS_URL = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.{series}/dados"
DEFAULT_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class RfCashFlow:
    """Fluxo datado de aporte (+) ou resgate (-) em ativo de Renda Fixa."""

    ref_date: date
    amount: float


def fetch_bcb_series(
    series_id: int,
    start_date: date,
    end_date: date,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    transport: httpx.BaseTransport | None = None,
) -> list[tuple[date, float]]:
    """Consulta uma série temporal do BCB SGS (ex.: 12=CDI diário, 433=IPCA).

    Args:
        series_id: Código numérico da série no SGS do Banco Central.
        start_date: Data inicial da consulta (inclusive).
        end_date: Data final da consulta (inclusive).
        timeout: Tempo limite da requisição HTTP em segundos.
        transport: Transporte ``httpx`` opcional para testes isolados.

    Returns:
        Lista ordenada de tuplas ``(data, taxa_percentual)``. Retorna lista
        vazia em caso de erro de rede, HTTP >= 400 ou payload inválido.
    """
    if start_date > end_date:
        return []

    url = BCB_SGS_URL.format(series=series_id)
    params = {
        "formato": "json",
        "dataInicial": start_date.strftime("%d/%m/%Y"),
        "dataFinal": end_date.strftime("%d/%m/%Y"),
    }
    headers = {
        "Accept": "application/json",
        "User-Agent": f"Midas/{config.APP_VERSION}",
    }
    try:
        with httpx.Client(
            timeout=timeout,
            headers=headers,
            transport=transport,
        ) as client:
            resp = http_client.get_with_retry(client, url, params=params)
    except (httpx.HTTPError, TimeoutError) as exc:
        logger.warning("Falha de rede ao consultar BCB SGS %d: %s", series_id, exc)
        return []

    if resp.status_code >= 400:
        logger.warning(
            "BCB SGS %d retornou HTTP %d para %s..%s",
            series_id,
            resp.status_code,
            start_date.isoformat(),
            end_date.isoformat(),
        )
        return []

    try:
        raw_items = orjson.loads(resp.content)
    except (orjson.JSONDecodeError, ValueError):
        logger.warning("Resposta JSON inválida do BCB SGS %d.", series_id)
        return []

    if not isinstance(raw_items, list):
        return []

    by_date: dict[date, float] = {}
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        raw_date = str(item.get("data") or "").strip()
        raw_val = str(item.get("valor") or "").strip().replace(",", ".")
        if not raw_date or not raw_val:
            continue
        try:
            ref_date = datetime.strptime(raw_date, "%d/%m/%Y").date()
            rate_pct = float(raw_val)
        except ValueError:
            continue
        if math.isfinite(rate_pct):
            by_date[ref_date] = rate_pct

    return sorted(by_date.items(), key=lambda pair: pair[0])


def build_accumulated_index(
    rates_pct: Sequence[tuple[date, float]],
    base: float = 100.0,
) -> list[tuple[date, float]]:
    """Converte taxas percentuais periódicas em índice acumulado base 100.

    Args:
        rates_pct: Sequência de tuplas ``(data, taxa_em_percentual)``.
        base: Valor inicial do índice antes da primeira capitalização.

    Returns:
        Lista ordenada ``(data, indice_acumulado)`` com 8 casas decimais.
    """
    if not rates_pct:
        return []
    acc = base
    points: list[tuple[date, float]] = []
    for ref_date, rate_pct in sorted(rates_pct, key=lambda pair: pair[0]):
        if not math.isfinite(rate_pct):
            continue
        acc *= 1.0 + rate_pct / 100.0
        points.append((ref_date, round(acc, 8)))
    return points


def _persist_index_points(
    session: Session,
    ticker: str,
    points: Sequence[tuple[date, float]],
) -> int:
    if not points:
        return 0
    session.exec(
        delete(PricePoint).where(
            PricePoint.ticker == ticker  # type: ignore[arg-type]
        )
    )
    for ref_date, close_val in points:
        session.add(PricePoint(ticker=ticker, ref_date=ref_date, close=close_val))
    return len(points)


def sync_bcb_benchmarks(
    session: Session,
    years: int = 2,
    end_date: date | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, int]:
    """Baixa CDI diário (SGS 12) e IPCA mensal (SGS 433) e salva em ``PricePoint``.

    Preserva os pontos já existentes no banco quando o BCB estiver offline.

    Args:
        session: Sessão ativa do banco de dados.
        years: Janela histórica em anos a consultar.
        end_date: Data final da janela (usa data atual em BRT se omitida).
        timeout: Tempo limite por chamada HTTP em segundos.
        transport: Transporte ``httpx`` opcional para testes isolados.

    Returns:
        Mapa ``{"^CDI": qtd_pontos, "^IPCA": qtd_pontos}`` gravados.
    """
    target_end = end_date or datetime.now(BRT).date()
    start = target_end - timedelta(days=max(1, years) * 365)

    cdi_rates = fetch_bcb_series(
        BCB_SGS_CDI, start, target_end, timeout=timeout, transport=transport
    )
    ipca_rates = fetch_bcb_series(
        BCB_SGS_IPCA, start, target_end, timeout=timeout, transport=transport
    )

    saved_cdi = _persist_index_points(
        session, CDI_TICKER, build_accumulated_index(cdi_rates)
    )
    saved_ipca = _persist_index_points(
        session, IPCA_TICKER, build_accumulated_index(ipca_rates)
    )
    if saved_cdi or saved_ipca:
        session.commit()
    return {CDI_TICKER: saved_cdi, IPCA_TICKER: saved_ipca}


def load_cached_daily_rates(
    session: Session,
    ticker: str = CDI_TICKER,
) -> list[tuple[date, float]]:
    """Extrai taxas periódicas decimais a partir do índice acumulado em ``PricePoint``.

    Args:
        session: Sessão ativa do banco de dados.
        ticker: Ticker do índice acumulado (padrão ``"^CDI"``).

    Returns:
        Lista ordenada ``(data, taxa_decimal)`` derivada das razões consecutivas.
    """
    rows = list(
        session.exec(
            select(PricePoint)
            .where(PricePoint.ticker == ticker)
            .order_by(col(PricePoint.ref_date))
        ).all()
    )
    if len(rows) < 2:
        return []
    rates: list[tuple[date, float]] = []
    for prev_pt, cur_pt in zip(rows, rows[1:], strict=False):
        if prev_pt.close > 0 and cur_pt.close > 0:
            rate = cur_pt.close / prev_pt.close - 1.0
            if math.isfinite(rate):
                rates.append((cur_pt.ref_date, rate))
    return rates


def accrue_cdi_balance(
    initial_balance: float,
    start_date: date,
    rf_rate_pct: float,
    daily_cdi_rates: Sequence[tuple[date, float]],
    cash_flows: Sequence[RfCashFlow] = (),
    as_of: date | None = None,
) -> float:
    """Calcula saldo composto CETIP de um título pós-fixado em percentual do CDI.

    Fórmula: ``V_t = V_{t-1} * (1 + (rf_rate_pct / 100) * cdi_d)``, aplicando
    aportes/resgates (``DEPOSIT``/``WITHDRAW``) nas respectivas datas civis.

    Args:
        initial_balance: Principal inicial na data ``start_date`` (antes dos
            fluxos em ``cash_flows``).
        start_date: Data inicial da capitalização.
        rf_rate_pct: Percentual contratado do CDI (ex.: ``100.0`` para 100% CDI).
        daily_cdi_rates: Sequência ``(data, cdi_diario_decimal)`` (ex.: ``0.00055``).
        cash_flows: Fluxos datados de ``DEPOSIT`` (+) e ``WITHDRAW`` (-).
        as_of: Data limite da capitalização (inclusive).

    Returns:
        Saldo atualizado arredondado em 2 casas decimais.
    """
    if rf_rate_pct <= 0 or not math.isfinite(rf_rate_pct):
        return round(max(0.0, initial_balance), 2)

    factor = rf_rate_pct / 100.0
    end_limit = as_of
    if end_limit is None:
        all_dates = [d for d, _ in daily_cdi_rates] + [cf.ref_date for cf in cash_flows]
        end_limit = max(all_dates) if all_dates else start_date

    rates_map: dict[date, float] = {
        d: r
        for d, r in daily_cdi_rates
        if start_date <= d <= end_limit and math.isfinite(r)
    }
    flows_map: dict[date, float] = defaultdict(float)
    for cf in cash_flows:
        if start_date <= cf.ref_date <= end_limit and math.isfinite(cf.amount):
            flows_map[cf.ref_date] += cf.amount

    timeline = sorted(set(rates_map.keys()) | set(flows_map.keys()))
    val = max(0.0, initial_balance) if math.isfinite(initial_balance) else 0.0
    for day in timeline:
        if day in flows_map:
            val = max(0.0, val + flows_map[day])
        if day in rates_map and val > 0:
            val *= 1.0 + factor * rates_map[day]

    return round(max(0.0, val), 2)


def update_fixed_income_balances(
    session: Session,
    as_of: date | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    transport: httpx.BaseTransport | None = None,
) -> int:
    """Atualiza o saldo de ativos de Renda Fixa indexados ao CDI via BCB SGS 12.

    Usa taxas diárias do BCB SGS 12 com fallback offline para ``^CDI`` em cache
    na tabela ``PricePoint``. Quando offline, nunca regride o ``balance`` atual
    (loga aviso e preserva o valor maior).

    Args:
        session: Sessão ativa do banco de dados.
        as_of: Data de referência opcional (usa data atual em BRT se omitida).
        timeout: Tempo limite da chamada ao BCB em segundos.
        transport: Transporte ``httpx`` opcional para testes isolados.

    Returns:
        Quantidade de ativos de renda fixa efetivamente atualizados.
    """
    all_assets = list(session.exec(select(Asset)).all())
    eligible = [
        a
        for a in all_assets
        if a.divisible
        and (a.rf_indexer or "").strip().upper() == "CDI"
        and a.rf_rate_pct is not None
        and a.rf_rate_pct > 0
        and a.rf_start_date is not None
    ]
    if not eligible:
        return 0

    target_date = as_of or datetime.now(BRT).date()
    earliest_start = min(
        a.rf_start_date for a in eligible if a.rf_start_date is not None
    )
    fetch_start = earliest_start - timedelta(days=5)

    bcb_rates_pct = fetch_bcb_series(
        BCB_SGS_CDI,
        fetch_start,
        target_date,
        timeout=timeout,
        transport=transport,
    )
    used_cache = False
    daily_cdi_decimal: list[tuple[date, float]]
    if bcb_rates_pct:
        daily_cdi_decimal = [(d, rate / 100.0) for d, rate in bcb_rates_pct]
        existing_cdi = session.exec(
            select(PricePoint).where(PricePoint.ticker == CDI_TICKER).limit(1)
        ).first()
        if existing_cdi is None:
            _persist_index_points(
                session, CDI_TICKER, build_accumulated_index(bcb_rates_pct)
            )
    else:
        used_cache = True
        daily_cdi_decimal = load_cached_daily_rates(session, CDI_TICKER)
        if not daily_cdi_decimal:
            logger.warning(
                "BCB SGS 12 indisponível e sem cache de %s; mantendo saldos de RF.",
                CDI_TICKER,
            )
            return 0
        logger.warning(
            "BCB SGS 12 indisponível; usando cache local de %s para RF.",
            CDI_TICKER,
        )

    now = datetime.now(UTC)
    updated = 0
    for asset in eligible:
        if asset.rf_start_date is None or asset.rf_rate_pct is None:
            continue
        txs = list(
            session.exec(
                select(Transaction)
                .where(
                    Transaction.ticker == asset.ticker,
                    Transaction.trade_date >= asset.rf_start_date,
                    Transaction.trade_date <= target_date,
                )
                .order_by(col(Transaction.trade_date), col(Transaction.id))
            ).all()
        )
        flows: list[RfCashFlow] = []
        net_flows = 0.0
        for tx in txs:
            if tx.tx_type == TransactionType.DEPOSIT:
                amt = tx.total_amount
                flows.append(RfCashFlow(ref_date=tx.trade_date, amount=amt))
                net_flows += amt
            elif tx.tx_type == TransactionType.WITHDRAW:
                amt = tx.total_amount
                flows.append(RfCashFlow(ref_date=tx.trade_date, amount=-amt))
                net_flows -= amt

        if asset.principal_cost is not None and asset.principal_cost > 0:
            opening = max(0.0, asset.principal_cost - net_flows)
        elif flows:
            opening = 0.0
        else:
            continue

        new_balance = accrue_cdi_balance(
            initial_balance=opening,
            start_date=asset.rf_start_date,
            rf_rate_pct=asset.rf_rate_pct,
            daily_cdi_rates=daily_cdi_decimal,
            cash_flows=flows,
            as_of=target_date,
        )
        if new_balance <= 0:
            continue
        if used_cache and new_balance < asset.balance:
            logger.warning(
                "Cache %s desatualizado para %s (%.2f < %.2f); saldo preservado.",
                CDI_TICKER,
                asset.ticker,
                new_balance,
                asset.balance,
            )
            continue

        asset.balance = new_balance
        asset.price_updated_at = now
        session.add(asset)
        updated += 1

    if updated:
        session.commit()
    return updated
