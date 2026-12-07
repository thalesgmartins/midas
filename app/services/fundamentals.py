"""Coleta paralela de indicadores fundamentalistas e proventos via yfinance."""

import csv
import io
import logging
import math
import os
import time
import zipfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
from sqlmodel import Session, select

from app.core import config
from app.database.models import Asset, AssetClass, AssetFundamentals
from app.services import http_client
from app.services.events import FII_TICKER_CNPJ
from app.services.valuation import classify_asset_class

logger = logging.getLogger(__name__)

CVM_FII_INF_MENSAL_URL = (
    "https://dados.cvm.gov.br/dados/FII/DOC/INF_MENSAL/DADOS/inf_mensal_fii_{year}.zip"
)
CVM_CACHE_TTL_SECONDS = 12 * 3600
MAX_WORKERS = 3
BATCH_TIMEOUT_SECONDS = 90
_SNAPSHOT_ERRORS = (
    OSError,
    TimeoutError,
    FuturesTimeoutError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    RuntimeError,
)


@dataclass
class TickerSnapshot:
    """Dados coletados de um ticker fora da sessão do banco."""

    ticker: str
    price: float | None
    lpa: float | None
    vpa: float | None
    pl: float | None
    pvp: float | None
    roe: float | None
    payout: float | None
    div_12m: float | None
    div_avg_5y: float | None
    profit_margin: float | None = None
    debt_to_equity: float | None = None
    drawdown_52w: float | None = None


def _to_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _to_utc_datetime(ts: object) -> datetime | None:
    to_py = getattr(ts, "to_pydatetime", None)
    if callable(to_py):
        candidate = to_py()
        if not isinstance(candidate, datetime):
            return None
        dt = candidate
    elif isinstance(ts, datetime):
        dt = ts
    else:
        year = getattr(ts, "year", None)
        month = getattr(ts, "month", None)
        day = getattr(ts, "day", None)
        if not (
            isinstance(year, int) and isinstance(month, int) and isinstance(day, int)
        ):
            return None
        dt = datetime(year, month, day, tzinfo=UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _dividend_metrics(
    dividends: object, now: datetime | None = None
) -> tuple[float | None, float | None]:
    """Calcula proventos dos últimos 12 meses e média anual (anos fechados)."""
    if dividends is None or getattr(dividends, "empty", True):
        return None, None
    ref_now = now if now is not None else datetime.now(UTC)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=UTC)
    cutoff_12m = ref_now - timedelta(days=365)

    total_12m = 0.0
    yearly_totals: dict[int, float] = {}
    for ts, amount in dividends.items():  # type: ignore[attr-defined]
        dt = _to_utc_datetime(ts)
        if dt is None:
            continue
        val = _to_float(amount)
        if val is None or val <= 0:
            continue
        if dt >= cutoff_12m:
            total_12m += val
        yearly_totals[dt.year] = yearly_totals.get(dt.year, 0.0) + val

    div_12m = round(total_12m, 4) if total_12m > 0 else None

    window_end = ref_now.year - 1
    window_start = ref_now.year - 5
    past_years = [y for y, v in yearly_totals.items() if v > 0 and y <= window_end]
    div_avg_5y: float | None = None
    if past_years:
        effective_start = max(window_start, min(past_years))
        span = window_end - effective_start + 1
        year_range = range(effective_start, window_end + 1)
        total_5y = sum(yearly_totals.get(y, 0.0) for y in year_range)
        if span > 0 and total_5y > 0:
            div_avg_5y = round(total_5y / span, 4)

    return div_12m, div_avg_5y


def fetch_ticker_snapshot(ticker: str) -> TickerSnapshot:
    """Busca preço, indicadores e dividendos de um único ticker na B3.

    Args:
        ticker: Código do ativo na B3 (sem sufixo ``.SA``).

    Returns:
        Snapshot com preço, indicadores fundamentalistas e proventos.
    """
    import yfinance as yf

    ticker_obj = yf.Ticker(f"{ticker}.SA")
    info = ticker_obj.info or {}
    div_12m, div_avg_5y = _dividend_metrics(ticker_obj.dividends)
    price = _to_float(info.get("currentPrice") or info.get("regularMarketPrice"))
    high_52w = _to_float(info.get("fiftyTwoWeekHigh"))
    drawdown_52w = (
        round((price / high_52w - 1.0) * 100.0, 1)
        if price is not None and high_52w is not None and high_52w > 0
        else None
    )
    return TickerSnapshot(
        ticker=ticker,
        price=round(price, 2) if price is not None and price > 0 else None,
        lpa=_to_float(info.get("trailingEps")),
        vpa=_to_float(info.get("bookValue")),
        pl=_to_float(info.get("trailingPE")),
        pvp=_to_float(info.get("priceToBook")),
        roe=_to_float(info.get("returnOnEquity")),
        payout=_to_float(info.get("payoutRatio")),
        div_12m=div_12m,
        div_avg_5y=div_avg_5y,
        profit_margin=_to_float(info.get("profitMargins")),
        debt_to_equity=_to_float(info.get("debtToEquity")),
        drawdown_52w=drawdown_52w,
    )


def fetch_many_snapshots(
    tickers: list[str],
    on_progress: Callable[[int, int], None] | None = None,
    max_workers: int = MAX_WORKERS,
) -> tuple[dict[str, TickerSnapshot], list[str]]:
    """Coleta snapshots de múltiplos tickers em paralelo.

    Args:
        tickers: Lista de tickers (sem sufixo ``.SA``).
        on_progress: Callback opcional ``(concluidos, total)``.
        max_workers: Número máximo de threads concorrentes.

    Returns:
        Dicionário ``ticker -> TickerSnapshot`` e lista de tickers que falharam.
    """
    total = len(tickers)
    if total == 0:
        return {}, []

    results: dict[str, TickerSnapshot] = {}
    failed: list[str] = []
    done = 0

    pool = ThreadPoolExecutor(max_workers=min(max_workers, total))
    futures = {pool.submit(fetch_ticker_snapshot, t): t for t in tickers}
    try:
        for future in as_completed(futures, timeout=BATCH_TIMEOUT_SECONDS):
            ticker = futures[future]
            try:
                results[ticker] = future.result(timeout=1)
            except _SNAPSHOT_ERRORS as exc:
                logger.warning("Falha ao coletar fundamentos de %s: %s", ticker, exc)
                failed.append(ticker)
            done += 1
            if on_progress is not None:
                on_progress(done, total)
    except FuturesTimeoutError:
        for future, ticker in futures.items():
            if not future.done():
                failed.append(ticker)
                done += 1
        logger.warning(
            "Timeout após %ds; %d tickers não responderam.",
            BATCH_TIMEOUT_SECONDS,
            len(failed),
        )
        if on_progress is not None:
            on_progress(total, total)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    return results, failed


def _normalize_cnpj(raw: str) -> str:
    digits = "".join(ch for ch in raw if ch.isdigit())
    if not digits:
        return ""
    return digits.zfill(14) if len(digits) <= 14 else digits


def _parse_cvm_number(raw: str | None) -> float | None:
    if raw is None:
        return None
    text = raw.strip().replace(",", ".")
    if not text:
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def _parse_cvm_date(raw: str | None) -> date | None:
    if raw is None:
        return None
    text = raw.strip()[:10]
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    try:
        return datetime.strptime(text, "%d/%m/%Y").date()
    except ValueError:
        return None


def parse_cvm_fii_vpa_csv(
    csv_text: str,
    cnpj_to_ticker: dict[str, str],
) -> dict[str, float]:
    """Extrai o VPA oficial mais recente por FII a partir do CSV da CVM.

    Seleciona, por CNPJ, o registro de maior ``(Data_Referencia, int(Versao))``
    usando ``Valor_Patrimonial_Cotas`` (quando > 0) ou o fallback
    ``Patrimonio_Liquido / Numero_Cotas_Emitidas``.

    Args:
        csv_text: Conteúdo CSV ``inf_mensal_fii_complemento_{year}.csv`` (`;`).
        cnpj_to_ticker: Mapa ``cnpj_14_digitos -> ticker``.

    Returns:
        Mapa ``ticker -> VPA`` arredondado em 4 casas decimais.
    """
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")), delimiter=";")
    best_by_ticker: dict[str, tuple[date, int, float]] = {}

    for row in reader:
        raw_cnpj = row.get("CNPJ_Fundo_Classe") or row.get("CNPJ_Fundo") or ""
        cnpj = _normalize_cnpj(raw_cnpj)
        ticker = cnpj_to_ticker.get(cnpj)
        if ticker is None:
            continue

        ref_date = _parse_cvm_date(row.get("Data_Referencia"))
        if ref_date is None:
            continue
        raw_ver = (row.get("Versao") or "0").strip()
        try:
            version = int(raw_ver)
        except ValueError:
            version = 0

        vpa = _parse_cvm_number(row.get("Valor_Patrimonial_Cotas"))
        if vpa is None or vpa <= 0:
            pl_val = _parse_cvm_number(row.get("Patrimonio_Liquido"))
            cotas = _parse_cvm_number(row.get("Numero_Cotas_Emitidas"))
            if pl_val is not None and cotas is not None and pl_val > 0 and cotas > 0:
                vpa = pl_val / cotas
            else:
                continue

        prev = best_by_ticker.get(ticker)
        if prev is None or (ref_date, version) >= (prev[0], prev[1]):
            best_by_ticker[ticker] = (ref_date, version, round(vpa, 4))

    return {tk: val for tk, (_, _, val) in best_by_ticker.items()}


def _cvm_cache_path(year: int) -> Path:
    return config.DATA_DIR / ".cache" / f"inf_mensal_fii_{year}.zip"


def _read_cvm_disk_cache(year: int) -> bytes | None:
    cache_file = _cvm_cache_path(year)
    if not cache_file.is_file():
        return None
    try:
        age = time.time() - cache_file.stat().st_mtime
        if age < CVM_CACHE_TTL_SECONDS:
            return cache_file.read_bytes()
    except OSError as exc:
        logger.warning("Falha ao ler cache CVM (%d): %s", year, exc)
    return None


def _write_cvm_disk_cache(year: int, content: bytes) -> None:
    cache_file = _cvm_cache_path(year)
    tmp_file = cache_file.with_suffix(".zip.tmp")
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_file.write_bytes(content)
        os.replace(tmp_file, cache_file)
    except OSError as exc:
        logger.warning("Falha ao gravar cache CVM (%d): %s", year, exc)


def fetch_cvm_fii_vpa_map(
    year: int | None = None,
    timeout: float = 25.0,
    transport: httpx.BaseTransport | None = None,
    use_disk_cache: bool | None = None,
) -> dict[str, float]:
    """Baixa o Informe Mensal de FIIs da CVM e retorna o mapa oficial ``ticker -> VPA``.

    Consulta o ZIP anual ``inf_mensal_fii_{year}.zip`` com cache TTL em disco
    (12h em ``DATA_DIR/.cache/``, desativado quando ``config.TESTING`` é ``True``),
    retry HTTP exponencial e fallback automático para ``year - 1``.

    Args:
        year: Ano de referência (usa ano UTC atual se omitido).
        timeout: Tempo limite da requisição HTTP em segundos.
        transport: Transporte ``httpx`` opcional para testes isolados.
        use_disk_cache: Sobrescreve cache em disco (padrão: ``not TESTING``).

    Returns:
        Mapa ``ticker -> VPA`` oficial da CVM (vazio em caso de indisponibilidade).
    """
    target_year = year if year is not None else datetime.now(UTC).year
    disk_cache_enabled = (
        (not config.TESTING) if use_disk_cache is None else use_disk_cache
    )
    cnpj_to_ticker = {
        _normalize_cnpj(cnpj): tk.upper() for tk, cnpj in FII_TICKER_CNPJ.items()
    }
    headers = {
        "Accept": "application/zip, application/octet-stream, */*",
        "User-Agent": f"Midas/{config.APP_VERSION}",
    }

    with httpx.Client(
        timeout=timeout,
        headers=headers,
        follow_redirects=True,
        transport=transport,
    ) as client:
        for candidate_year in (target_year, target_year - 1):
            zip_bytes = (
                _read_cvm_disk_cache(candidate_year) if disk_cache_enabled else None
            )
            if zip_bytes is None:
                url = CVM_FII_INF_MENSAL_URL.format(year=candidate_year)
                try:
                    resp = http_client.get_with_retry(client, url)
                except (httpx.HTTPError, TimeoutError) as exc:
                    logger.warning(
                        "Falha ao baixar Informe Mensal FII CVM (%d): %s",
                        candidate_year,
                        exc,
                    )
                    continue

                if resp.status_code >= 400 or not resp.content:
                    logger.warning(
                        "CVM Informe Mensal FII (%d) retornou HTTP %d.",
                        candidate_year,
                        resp.status_code,
                    )
                    continue
                zip_bytes = resp.content
                if disk_cache_enabled and zipfile.is_zipfile(io.BytesIO(zip_bytes)):
                    _write_cvm_disk_cache(candidate_year, zip_bytes)

            expected_csv = f"inf_mensal_fii_complemento_{candidate_year}.csv"
            try:
                with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                    names = zf.namelist()
                    target_member = next(
                        (n for n in names if n.lower().endswith(expected_csv)),
                        next(
                            (
                                n
                                for n in names
                                if "complemento" in n.lower()
                                and n.lower().endswith(".csv")
                            ),
                            None,
                        ),
                    )
                    if target_member is None:
                        continue
                    csv_text = zf.read(target_member).decode(
                        "latin-1", errors="replace"
                    )
            except (zipfile.BadZipFile, OSError) as exc:
                logger.warning(
                    "ZIP inválido no Informe Mensal FII CVM (%d): %s",
                    candidate_year,
                    exc,
                )
                continue

            parsed = parse_cvm_fii_vpa_csv(csv_text, cnpj_to_ticker)
            if parsed:
                return parsed

    return {}


def update_fundamentals(
    session: Session,
    on_progress: Callable[[int, int], None] | None = None,
) -> tuple[int, list[str]]:
    """Coleta fundamentos e dividendos dos ativos da carteira em paralelo.

    Para FIIs sem VPA no ``yfinance``, consulta o VPA oficial do Informe Mensal
    da CVM e recalcula ``pvp = round(price / vpa, 4)``.

    Args:
        session: Sessão do banco.
        on_progress: Callback opcional ``(concluidos, total)``.

    Returns:
        Quantidade de ativos atualizados e lista de tickers com falha.
    """
    assets = [a for a in session.exec(select(Asset)).all() if not a.divisible]
    if not assets:
        return 0, []

    class_names = {
        c.id: c.name for c in session.exec(select(AssetClass)).all() if c.id is not None
    }
    tickers = [a.ticker for a in assets]
    snapshots, failed = fetch_many_snapshots(tickers, on_progress=on_progress)

    fii_tickers_missing_vpa = {
        a.ticker.upper()
        for a in assets
        if classify_asset_class(class_names.get(a.asset_class_id, "")) == "fii"
        and (
            (snap := snapshots.get(a.ticker)) is not None
            and (snap.vpa is None or snap.vpa <= 0)
        )
    }
    cvm_vpa_map: dict[str, float] = {}
    if fii_tickers_missing_vpa:
        cvm_vpa_map = fetch_cvm_fii_vpa_map()

    now = datetime.now(UTC)
    updated = 0

    for asset in assets:
        snap = snapshots.get(asset.ticker)
        if snap is None or asset.id is None:
            continue
        fund = session.exec(
            select(AssetFundamentals).where(AssetFundamentals.asset_id == asset.id)
        ).first()
        if fund is None:
            fund = AssetFundamentals(asset_id=asset.id)

        effective_vpa = snap.vpa
        effective_pvp = snap.pvp
        effective_price = (
            snap.price
            if snap.price is not None and snap.price > 0
            else asset.current_price
        )
        tkr_upper = asset.ticker.upper()
        if (effective_vpa is None or effective_vpa <= 0) and tkr_upper in cvm_vpa_map:
            cvm_vpa = cvm_vpa_map[tkr_upper]
            if cvm_vpa > 0:
                effective_vpa = cvm_vpa
                if effective_price > 0:
                    effective_pvp = round(effective_price / cvm_vpa, 4)

        fund.lpa = snap.lpa
        fund.vpa = effective_vpa
        fund.pl = snap.pl
        fund.pvp = effective_pvp
        fund.roe = snap.roe
        fund.payout = snap.payout
        fund.div_12m = snap.div_12m
        fund.div_avg_5y = snap.div_avg_5y
        fund.updated_at = now
        session.add(fund)

        if snap.price is not None:
            asset.current_price = snap.price
            asset.price_updated_at = now
            session.add(asset)
        updated += 1

    session.commit()
    return updated, failed
