"""Atualização resiliente de cotações B3 (brapi.dev + fallback yfinance)."""

import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.error import URLError
from urllib.request import Request, urlopen

import orjson
import pandas as pd
from sqlmodel import Session, select

from app.core import config
from app.database.models import Asset

logger = logging.getLogger(__name__)

BRAPI_BASE_URL = "https://brapi.dev/api/quote"
BRAPI_AUTH_BATCH_SIZE = 20
BRAPI_FREE_BATCH_SIZE = 1


@dataclass
class QuoteSyncResult:
    """Resultado consolidado da sincronização de cotações B3."""

    updated: int
    failed: list[str]


def _is_valid_price(value: object) -> bool:
    """Retorna True apenas para valores numéricos finitos e estritamente positivos."""
    if not isinstance(value, (int, float, str)):
        return False
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(numeric) and numeric > 0.0


def _fetch_brapi_quotes(tickers: list[str], timeout: float) -> dict[str, float]:
    """Busca cotações atuais na API da brapi.dev em lotes adaptados ao plano.

    Args:
        tickers: Lista de códigos B3 sem sufixo ``.SA``.
        timeout: Tempo limite por requisição em segundos.

    Returns:
        Mapa ``ticker -> preço`` apenas para cotações válidas.
    """
    prices: dict[str, float] = {}
    headers = {"Accept": "application/json", "User-Agent": "Midas/0.6"}
    batch_size = BRAPI_FREE_BATCH_SIZE
    if config.BRAPI_TOKEN:
        headers["Authorization"] = f"Bearer {config.BRAPI_TOKEN}"
        batch_size = BRAPI_AUTH_BATCH_SIZE

    for start in range(0, len(tickers), batch_size):
        batch = tickers[start : start + batch_size]
        joined = ",".join(batch)
        url = f"{BRAPI_BASE_URL}/{joined}"
        req = Request(url, headers=headers)
        try:
            with urlopen(req, timeout=timeout) as resp:  # noqa: S310
                payload = orjson.loads(resp.read())
        except (URLError, TimeoutError, orjson.JSONDecodeError, OSError, ValueError):
            logger.warning("Falha ao consultar brapi.dev para lote %s", batch)
            continue

        results = payload.get("results", []) if isinstance(payload, dict) else []
        if not isinstance(results, list):
            continue
        for item in results:
            if not isinstance(item, dict):
                continue
            symbol = str(item.get("symbol", "")).strip().upper()
            raw_price = item.get("regularMarketPrice")
            if (
                symbol
                and isinstance(raw_price, (int, float, str))
                and _is_valid_price(raw_price)
            ):
                prices[symbol] = round(float(raw_price), 2)
    return prices


def _extract_yfinance_close(
    closes: pd.DataFrame | pd.Series, symbol: str, single: bool
) -> float | None:
    """Extrai o último fechamento válido de uma estrutura retornada pelo yfinance."""
    try:
        if single and isinstance(closes, pd.Series):
            series = closes.dropna()
        elif isinstance(closes, pd.DataFrame) and symbol in closes.columns:
            series = closes[symbol].dropna()
        elif single and isinstance(closes, pd.DataFrame):
            series = closes.iloc[:, 0].dropna()
        else:
            return None
        if len(series) == 0:
            return None
        val = float(series.iloc[-1])
    except (AttributeError, KeyError, IndexError, TypeError, ValueError):
        return None
    return round(val, 2) if _is_valid_price(val) else None


def _fetch_yfinance_quotes(tickers: list[str], timeout: float) -> dict[str, float]:
    """Busca cotações B3 via yfinance usando sufixo ``.SA``.

    Args:
        tickers: Lista de códigos B3 sem sufixo ``.SA``.
        timeout: Tempo limite da chamada em segundos.

    Returns:
        Mapa ``ticker -> preço`` apenas para cotações válidas.
    """
    if not tickers:
        return {}
    import yfinance as yf

    symbols = [f"{ticker}.SA" for ticker in tickers]
    try:
        data = yf.download(
            symbols,
            period="5d",
            progress=False,
            auto_adjust=False,
            timeout=timeout,
        )
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, TimeoutError):
        logger.warning("Falha ao consultar yfinance para %s", tickers)
        return {}

    if data is None or getattr(data, "empty", True):
        return {}
    try:
        closes = data["Close"]
    except (KeyError, TypeError, IndexError):
        return {}

    prices: dict[str, float] = {}
    single = len(tickers) == 1
    for ticker in tickers:
        price = _extract_yfinance_close(closes, f"{ticker}.SA", single=single)
        if price is not None:
            prices[ticker] = price
    return prices


def update_quotes(
    session: Session, timeout: float | None = None
) -> tuple[int, list[str]]:
    """Atualiza o preço atual dos ativos negociados na B3 de forma não destrutiva.

    Consulta ``brapi.dev`` como fonte primária (lote de 20 com ``BRAPI_TOKEN`` ou
    individual no plano gratuito) e recorre ao ``yfinance`` (``.SA``) para os tickers
    restantes. Em caso de erro de rede, timeout ou preço inválido, preserva
    integralmente ``current_price`` e ``price_updated_at`` existentes.

    Args:
        session: Sessão do banco.
        timeout: Tempo limite em segundos por provedor (padrão da configuração).

    Returns:
        Tupla ``(atualizados, falharam)`` com a contagem de ativos atualizados e
        a lista de tickers que não puderam ser atualizados.
    """
    assets = [a for a in session.exec(select(Asset)).all() if not a.divisible]
    if not assets:
        return 0, []

    effective_timeout = config.QUOTE_TIMEOUT_SECONDS if timeout is None else timeout
    tickers = [a.ticker.strip().upper() for a in assets]

    prices = _fetch_brapi_quotes(tickers, timeout=effective_timeout)
    missing = [ticker for ticker in tickers if ticker not in prices]
    if missing:
        prices.update(_fetch_yfinance_quotes(missing, timeout=effective_timeout))

    now = datetime.now(UTC)
    updated = 0
    failed: list[str] = []
    for asset in assets:
        ticker = asset.ticker.strip().upper()
        price = prices.get(ticker)
        if price is None or not _is_valid_price(price):
            logger.error("Sem cotação válida na B3 para %s", asset.ticker)
            failed.append(asset.ticker)
            continue
        asset.current_price = round(price, 2)
        asset.price_updated_at = now
        session.add(asset)
        updated += 1

    if updated:
        session.commit()
    return updated, failed
