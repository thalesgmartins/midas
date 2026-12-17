"""Coleta BCB SGS (CDI/IPCA) e atualização CETIP de Renda Fixa pós-fixada."""

from __future__ import annotations

import logging
import math
import re
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass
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
TRADING_DAYS_YEAR = 252

_FIXED_B3_HOLIDAYS: frozenset[tuple[int, int]] = frozenset(
    {
        (1, 1),
        (4, 21),
        (5, 1),
        (9, 7),
        (10, 12),
        (11, 2),
        (11, 15),
        (11, 20),
        (12, 25),
    }
)
_IOF_RFB_PCT: tuple[int, ...] = (
    96,
    93,
    90,
    86,
    83,
    80,
    76,
    73,
    70,
    66,
    63,
    60,
    56,
    53,
    50,
    46,
    43,
    40,
    36,
    33,
    30,
    26,
    23,
    20,
    16,
    13,
    10,
    6,
    3,
)
_TAX_EXEMPT_TOKEN_RE = re.compile(r"\b(lci|lca|cri|cra)\b")


@dataclass(frozen=True)
class RfCashFlow:
    """Fluxo datado de aporte (+) ou resgate (-) em ativo de Renda Fixa."""

    ref_date: date
    amount: float


@dataclass(frozen=True)
class RfTaxAudit:
    """Auditoria tributária (bruto vs líquido) para posição de Renda Fixa."""

    gross_balance_brl: float
    principal_cost_brl: float
    gross_gain_brl: float
    days_elapsed: int | None
    is_tax_exempt: bool
    tax_regime: str
    iof_rate_pct: float
    iof_brl: float
    ir_rate_pct: float
    ir_brl: float
    net_gain_brl: float
    net_balance_brl: float
    ipca_proxy: bool = False

    def to_dict(self) -> dict[str, object]:
        """Serializa a auditoria tributária de RF para dicionário JSON.

        Returns:
            Representação em dicionário pronta para serialização.
        """
        return asdict(self)


def _easter_sunday(year: int) -> date:
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    el = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * el) // 451
    month = (h + el - 7 * m + 114) // 31
    day = ((h + el - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def is_b3_holiday(day: date) -> bool:
    """Retorna ``True`` se ``day`` for feriado nacional sem pregão/liquidação CETIP.

    Args:
        day: Data civil a verificar.

    Returns:
        ``True`` quando a data é feriado nacional brasileiro.
    """
    if (day.month, day.day) in _FIXED_B3_HOLIDAYS:
        return True
    easter = _easter_sunday(day.year)
    movable = {
        easter - timedelta(days=48),
        easter - timedelta(days=47),
        easter - timedelta(days=2),
        easter + timedelta(days=60),
    }
    return day in movable


def is_b3_business_day(day: date) -> bool:
    """Retorna ``True`` para dias úteis brasileiros (seg-sex sem feriado B3).

    Args:
        day: Data civil a verificar.

    Returns:
        ``True`` se for dia útil bancário/B3.
    """
    return day.weekday() < 5 and not is_b3_holiday(day)


def _business_days_after(start_date: date, end_date: date) -> list[date]:
    if end_date <= start_date:
        return []
    days: list[date] = []
    cur = start_date + timedelta(days=1)
    while cur <= end_date:
        if is_b3_business_day(cur):
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _month_business_day_count(year: int, month: int) -> int:
    cur = date(year, month, 1)
    count = 0
    while cur.month == month:
        if is_b3_business_day(cur):
            count += 1
        cur += timedelta(days=1)
    return max(1, count)


def _fold_text(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in norm if not unicodedata.combining(ch)).lower().strip()


def is_tax_exempt_rf(ticker: str, segment: str = "") -> bool:
    """Identifica títulos de Renda Fixa isentos de IR/IOF para pessoa física.

    Reconhece ``LCI``, ``LCA``, ``CRI``, ``CRA`` e ``Debênture Incentivada``.

    Args:
        ticker: Nome/código do ativo de renda fixa.
        segment: Segmento ou descrição complementar.

    Returns:
        ``True`` quando o título é isento de IR/IOF.
    """
    blob = _fold_text(f"{ticker} {segment}")
    if _TAX_EXEMPT_TOKEN_RE.search(blob):
        return True
    return "incentivad" in blob and "debent" in blob


def audit_fixed_income_position(
    gross_balance: float,
    principal_cost: float | None,
    ticker: str = "",
    segment: str = "",
    start_date: date | None = None,
    as_of: date | None = None,
    ipca_proxy: bool = False,
) -> RfTaxAudit:
    """Calcula auditoria bruto vs líquido (IOF 1..29d + IR regressivo RFB).

    Mantém ``Asset.balance`` bruto no banco e expõe o resgate líquido estimado
    segundo a tabela regressiva oficial da RFB (IOF 96%->3% em 1..29 dias;
    IR 22,5%/20%/17,5%/15%), com isenção para LCI/LCA/CRI/CRA e Debênture
    Incentivada.

    Args:
        gross_balance: Saldo bruto atual da posição em reais.
        principal_cost: Custo aplicado (principal); usa ``gross_balance`` se ausente.
        ticker: Nome/código do título para detectar isenção fiscal.
        segment: Segmento do ativo para detectar isenção fiscal.
        start_date: Data inicial da aplicação para contagem de dias corridos.
        as_of: Data de referência opcional (padrão hoje em BRT).
        ipca_proxy: Indica se o IPCA do mês corrente usou proxy do último índice.

    Returns:
        ``RfTaxAudit`` com IOF, IR, ganho líquido e saldo líquido estimado.
    """
    gross = round(max(0.0, gross_balance), 2) if math.isfinite(gross_balance) else 0.0
    principal = (
        round(max(0.0, principal_cost), 2)
        if principal_cost is not None
        and math.isfinite(principal_cost)
        and principal_cost >= 0
        else gross
    )
    gross_gain = round(max(0.0, gross - principal), 2)
    ref_day = as_of or datetime.now(BRT).date()
    days_elapsed = (
        max(0, (ref_day - start_date).days) if start_date is not None else None
    )
    exempt = is_tax_exempt_rf(ticker, segment)

    if exempt:
        return RfTaxAudit(
            gross_balance_brl=gross,
            principal_cost_brl=principal,
            gross_gain_brl=gross_gain,
            days_elapsed=days_elapsed,
            is_tax_exempt=True,
            tax_regime="isento",
            iof_rate_pct=0.0,
            iof_brl=0.0,
            ir_rate_pct=0.0,
            ir_brl=0.0,
            net_gain_brl=gross_gain,
            net_balance_brl=gross,
            ipca_proxy=ipca_proxy,
        )

    if days_elapsed is None:
        return RfTaxAudit(
            gross_balance_brl=gross,
            principal_cost_brl=principal,
            gross_gain_brl=gross_gain,
            days_elapsed=None,
            is_tax_exempt=False,
            tax_regime="sem_data_inicio",
            iof_rate_pct=0.0,
            iof_brl=0.0,
            ir_rate_pct=0.0,
            ir_brl=0.0,
            net_gain_brl=gross_gain,
            net_balance_brl=gross,
            ipca_proxy=ipca_proxy,
        )

    if days_elapsed == 0:
        iof_pct = float(_IOF_RFB_PCT[0])
    elif 1 <= days_elapsed <= 29:
        iof_pct = float(_IOF_RFB_PCT[days_elapsed - 1])
    else:
        iof_pct = 0.0

    if days_elapsed <= 180:
        ir_pct = 22.5
    elif days_elapsed <= 360:
        ir_pct = 20.0
    elif days_elapsed <= 720:
        ir_pct = 17.5
    else:
        ir_pct = 15.0

    iof_brl = round(gross_gain * (iof_pct / 100.0), 2)
    ir_base = max(0.0, gross_gain - iof_brl)
    ir_brl = round(ir_base * (ir_pct / 100.0), 2)
    net_gain = round(max(0.0, gross_gain - iof_brl - ir_brl), 2)
    net_balance = round(max(0.0, gross - iof_brl - ir_brl), 2)
    return RfTaxAudit(
        gross_balance_brl=gross,
        principal_cost_brl=principal,
        gross_gain_brl=gross_gain,
        days_elapsed=days_elapsed,
        is_tax_exempt=False,
        tax_regime="regressivo_rfb",
        iof_rate_pct=iof_pct,
        iof_brl=iof_brl,
        ir_rate_pct=ir_pct,
        ir_brl=ir_brl,
        net_gain_brl=net_gain,
        net_balance_brl=net_balance,
        ipca_proxy=ipca_proxy,
    )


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


def load_cached_monthly_ipca_rates(session: Session) -> list[tuple[date, float]]:
    """Extrai taxas mensais decimais do ``^IPCA`` acumulado em ``PricePoint``.

    Preserva o primeiro mês da série acumulada (derivado de ``close / 100 - 1``)
    além das razões subsequentes.

    Args:
        session: Sessão ativa do banco de dados.

    Returns:
        Lista ordenada ``(data_referencia, taxa_mensal_decimal)``.
    """
    rows = list(
        session.exec(
            select(PricePoint)
            .where(PricePoint.ticker == IPCA_TICKER)
            .order_by(col(PricePoint.ref_date))
        ).all()
    )
    if not rows:
        return []
    rates: list[tuple[date, float]] = []
    first_rate = rows[0].close / 100.0 - 1.0
    if rows[0].close > 0 and math.isfinite(first_rate):
        rates.append((rows[0].ref_date, first_rate))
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


def accrue_prefixed_balance(
    initial_balance: float,
    start_date: date,
    annual_rate_pct: float,
    cash_flows: Sequence[RfCashFlow] = (),
    as_of: date | None = None,
) -> float:
    """Calcula saldo composto CETIP de um título prefixado (252 DU/ano).

    Fórmula: ``V_d = V_{d-1} * (1 + taxa_anual)^(1/252)`` em cada dia útil
    entre ``start_date`` (exclusivo) e ``as_of`` (inclusive), aplicando fluxos
    ``DEPOSIT``/``WITHDRAW`` nas datas civis correspondentes.

    Args:
        initial_balance: Principal inicial na data ``start_date``.
        start_date: Data inicial da aplicação.
        annual_rate_pct: Taxa prefixada anual contratada (ex.: ``12.5`` = 12,5%).
        cash_flows: Fluxos datados de ``DEPOSIT`` (+) e ``WITHDRAW`` (-).
        as_of: Data limite da capitalização (usa hoje em BRT se omitida).

    Returns:
        Saldo bruto atualizado arredondado em 2 casas decimais.
    """
    if annual_rate_pct < 0 or not math.isfinite(annual_rate_pct):
        return round(max(0.0, initial_balance), 2)

    end_limit = as_of or datetime.now(BRT).date()
    bdays = _business_days_after(start_date, end_limit)
    bdays_set = set(bdays)
    daily_factor = (1.0 + annual_rate_pct / 100.0) ** (1.0 / TRADING_DAYS_YEAR)

    flows_map: dict[date, float] = defaultdict(float)
    for cf in cash_flows:
        if start_date <= cf.ref_date <= end_limit and math.isfinite(cf.amount):
            flows_map[cf.ref_date] += cf.amount

    timeline = sorted(bdays_set | set(flows_map.keys()))
    val = max(0.0, initial_balance) if math.isfinite(initial_balance) else 0.0
    for day in timeline:
        if day in flows_map:
            val = max(0.0, val + flows_map[day])
        if day in bdays_set and val > 0:
            val *= daily_factor

    return round(max(0.0, val), 2)


def accrue_ipca_balance(
    initial_balance: float,
    start_date: date,
    real_rate_pct: float,
    monthly_ipca_rates: Sequence[tuple[date, float]],
    cash_flows: Sequence[RfCashFlow] = (),
    as_of: date | None = None,
) -> tuple[float, bool]:
    """Calcula saldo bruto CETIP de título IPCA+ (BCB SGS 433 + juro real 252 DU).

    Distribui cada taxa mensal do IPCA pro-rata pelos dias úteis do mês
    correspondente e compõe com ``(1 + real_rate_pct/100)^(1/252)``. Quando o
    IPCA do mês corrente ainda não foi divulgado, usa o último IPCA mensal
    disponível como proxy e sinaliza ``ipca_proxy=True``.

    Args:
        initial_balance: Principal inicial na data ``start_date``.
        start_date: Data inicial da aplicação.
        real_rate_pct: Taxa real fixa anual acima do IPCA (ex.: ``6.5`` = IPCA+6,5%).
        monthly_ipca_rates: Sequência ``(data_ref, ipca_mensal_decimal)``.
        cash_flows: Fluxos datados de ``DEPOSIT`` (+) e ``WITHDRAW`` (-).
        as_of: Data limite da capitalização (usa hoje em BRT se omitida).

    Returns:
        Tupla ``(saldo_bruto, ipca_proxy)``.
    """
    if real_rate_pct < 0 or not math.isfinite(real_rate_pct):
        return round(max(0.0, initial_balance), 2), False

    end_limit = as_of or datetime.now(BRT).date()
    bdays = _business_days_after(start_date, end_limit)
    bdays_set = set(bdays)

    ipca_by_ym: dict[tuple[int, int], float] = {}
    for ref_dt, rate_dec in sorted(monthly_ipca_rates, key=lambda pair: pair[0]):
        if math.isfinite(rate_dec) and rate_dec > -1.0:
            ipca_by_ym[(ref_dt.year, ref_dt.month)] = rate_dec

    latest_ipca = ipca_by_ym[max(ipca_by_ym)] if ipca_by_ym else 0.0
    real_daily_factor = (1.0 + real_rate_pct / 100.0) ** (1.0 / TRADING_DAYS_YEAR)
    month_du_cache: dict[tuple[int, int], int] = {}
    used_proxy = False

    flows_map: dict[date, float] = defaultdict(float)
    for cf in cash_flows:
        if start_date <= cf.ref_date <= end_limit and math.isfinite(cf.amount):
            flows_map[cf.ref_date] += cf.amount

    timeline = sorted(bdays_set | set(flows_map.keys()))
    val = max(0.0, initial_balance) if math.isfinite(initial_balance) else 0.0
    for day in timeline:
        if day in flows_map:
            val = max(0.0, val + flows_map[day])
        if day in bdays_set and val > 0:
            ym = (day.year, day.month)
            if ym in ipca_by_ym:
                monthly_ipca = ipca_by_ym[ym]
            else:
                monthly_ipca = latest_ipca
                used_proxy = True
            if ym not in month_du_cache:
                month_du_cache[ym] = _month_business_day_count(day.year, day.month)
            daily_ipca_factor = (1.0 + monthly_ipca) ** (1.0 / month_du_cache[ym])
            val *= daily_ipca_factor * real_daily_factor

    return round(max(0.0, val), 2), used_proxy


def _load_asset_rf_flows(
    session: Session,
    asset: Asset,
    target_date: date,
) -> tuple[float, list[RfCashFlow]] | None:
    if asset.rf_start_date is None:
        return None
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
        return None
    return opening, flows


def update_fixed_income_balances(
    session: Session,
    as_of: date | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    transport: httpx.BaseTransport | None = None,
) -> int:
    """Atualiza o saldo bruto de ativos de Renda Fixa (CDI, IPCA+ e PRE).

    - ``CDI``: taxas diárias do BCB SGS 12 com fallback para ``^CDI`` em cache.
    - ``IPCA``: inflação mensal BCB SGS 433 (fallback ``^IPCA`` em cache,
      usando último IPCA como proxy no mês corrente) + taxa fixa anual em 252 DU.
    - ``PRE``: taxa fixa anual capitalizada em 252 DU por dia útil B3.

    Mantém ``Asset.balance`` bruto e preserva o valor atual quando offline em
    caso de fallback para cache desatualizado.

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
        and (a.rf_indexer or "").strip().upper() in ("CDI", "IPCA", "PRE")
        and a.rf_rate_pct is not None
        and (
            a.rf_rate_pct >= 0
            if (a.rf_indexer or "").strip().upper() == "IPCA"
            else a.rf_rate_pct > 0
        )
        and a.rf_start_date is not None
    ]
    if not eligible:
        return 0

    target_date = as_of or datetime.now(BRT).date()
    earliest_start = min(
        a.rf_start_date for a in eligible if a.rf_start_date is not None
    )

    needs_cdi = any((a.rf_indexer or "").strip().upper() == "CDI" for a in eligible)
    needs_ipca = any((a.rf_indexer or "").strip().upper() == "IPCA" for a in eligible)

    daily_cdi_decimal: list[tuple[date, float]] = []
    cdi_used_cache = False
    if needs_cdi:
        bcb_cdi = fetch_bcb_series(
            BCB_SGS_CDI,
            earliest_start - timedelta(days=5),
            target_date,
            timeout=timeout,
            transport=transport,
        )
        if bcb_cdi:
            daily_cdi_decimal = [(d, rate / 100.0) for d, rate in bcb_cdi]
            existing_cdi = session.exec(
                select(PricePoint).where(PricePoint.ticker == CDI_TICKER).limit(1)
            ).first()
            if existing_cdi is None:
                _persist_index_points(
                    session, CDI_TICKER, build_accumulated_index(bcb_cdi)
                )
        else:
            cdi_used_cache = True
            daily_cdi_decimal = load_cached_daily_rates(session, CDI_TICKER)
            if not daily_cdi_decimal:
                logger.warning(
                    "BCB SGS 12 indisponível e sem cache de %s; mantendo saldos CDI.",
                    CDI_TICKER,
                )

    monthly_ipca_decimal: list[tuple[date, float]] = []
    ipca_used_cache = False
    ipca_updated_cache = False
    if needs_ipca:
        ipca_start = date(earliest_start.year, earliest_start.month, 1) - timedelta(
            days=35
        )
        bcb_ipca = fetch_bcb_series(
            BCB_SGS_IPCA,
            ipca_start,
            target_date,
            timeout=timeout,
            transport=transport,
        )
        if bcb_ipca:
            monthly_ipca_decimal = [(d, rate / 100.0) for d, rate in bcb_ipca]
            existing_ipca_rows = list(
                session.exec(
                    select(PricePoint)
                    .where(PricePoint.ticker == IPCA_TICKER)
                    .order_by(col(PricePoint.ref_date))
                ).all()
            )
            if not existing_ipca_rows:
                ipca_updated_cache = bool(
                    _persist_index_points(
                        session, IPCA_TICKER, build_accumulated_index(bcb_ipca)
                    )
                )
            else:
                last_dt = existing_ipca_rows[-1].ref_date
                acc = existing_ipca_rows[-1].close
                for ref_dt, rate_pct in sorted(bcb_ipca, key=lambda pair: pair[0]):
                    if ref_dt > last_dt and math.isfinite(rate_pct) and acc > 0:
                        acc *= 1.0 + rate_pct / 100.0
                        session.add(
                            PricePoint(
                                ticker=IPCA_TICKER,
                                ref_date=ref_dt,
                                close=round(acc, 8),
                            )
                        )
                        ipca_updated_cache = True
        else:
            ipca_used_cache = True
            monthly_ipca_decimal = load_cached_monthly_ipca_rates(session)
            if not monthly_ipca_decimal:
                logger.warning(
                    "BCB SGS 433 indisponível e sem cache de %s; mantendo saldos IPCA.",
                    IPCA_TICKER,
                )

    now = datetime.now(UTC)
    updated = 0
    for asset in eligible:
        if asset.rf_start_date is None or asset.rf_rate_pct is None:
            continue
        loaded = _load_asset_rf_flows(session, asset, target_date)
        if loaded is None:
            continue
        opening, flows = loaded
        indexer = (asset.rf_indexer or "").strip().upper()
        used_cache = False

        if indexer == "CDI":
            if not daily_cdi_decimal:
                continue
            used_cache = cdi_used_cache
            new_balance = accrue_cdi_balance(
                initial_balance=opening,
                start_date=asset.rf_start_date,
                rf_rate_pct=asset.rf_rate_pct,
                daily_cdi_rates=daily_cdi_decimal,
                cash_flows=flows,
                as_of=target_date,
            )
        elif indexer == "IPCA":
            if not monthly_ipca_decimal:
                continue
            used_cache = ipca_used_cache
            new_balance, _ = accrue_ipca_balance(
                initial_balance=opening,
                start_date=asset.rf_start_date,
                real_rate_pct=asset.rf_rate_pct,
                monthly_ipca_rates=monthly_ipca_decimal,
                cash_flows=flows,
                as_of=target_date,
            )
        else:
            new_balance = accrue_prefixed_balance(
                initial_balance=opening,
                start_date=asset.rf_start_date,
                annual_rate_pct=asset.rf_rate_pct,
                cash_flows=flows,
                as_of=target_date,
            )

        if new_balance <= 0:
            continue
        if used_cache and new_balance < asset.balance:
            logger.warning(
                "Cache desatualizado para %s (%.2f < %.2f); saldo preservado.",
                asset.ticker,
                new_balance,
                asset.balance,
            )
            continue

        asset.balance = new_balance
        asset.price_updated_at = now
        session.add(asset)
        updated += 1

    if updated or ipca_updated_cache:
        session.commit()
    return updated
