"""Atualização resiliente de cotações B3 (brapi.dev + fallback yfinance)."""

import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx
import orjson
import pandas as pd
from sqlmodel import Session, select

from app.core import config
from app.database.models import Asset

logger = logging.getLogger(__name__)

BRAPI_BASE_URL = "https://brapi.dev/api/quote"
BRAPI_AUTH_BATCH_SIZE = 20
_BRAPI_FAIL_FAST_STATUSES = frozenset({401, 403, 429})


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


def _fetch_brapi_quotes(
    tickers: list[str],
    timeout: float,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, float]:
    """Busca cotações atuais na API da brapi.dev quando ``BRAPI_TOKEN`` existe.

    Sem ``BRAPI_TOKEN`` retorna imediatamente ``{}`` para evitar requisições
    sequenciais com HTTP 401. Em respostas HTTP 401, 403 ou 429 interrompe o
    lote imediatamente (fail-fast) para delegar o restante ao ``yfinance``.

    Args:
        tickers: Lista de códigos B3 sem sufixo ``.SA``.
        timeout: Tempo limite por requisição em segundos.
        transport: Transporte ``httpx`` opcional para testes isolados.

    Returns:
        Mapa ``ticker -> preço`` apenas para cotações válidas.
    """
    token = config.BRAPI_TOKEN.strip()
    if not token or not tickers:
        return {}

    headers = {
        "Accept": "application/json",
        "User-Agent": f"Midas/{config.APP_VERSION}",
        "Authorization": f"Bearer {token}",
    }
    prices: dict[str, float] = {}
    with httpx.Client(timeout=timeout, headers=headers, transport=transport) as client:
        for start in range(0, len(tickers), BRAPI_AUTH_BATCH_SIZE):
            batch = tickers[start : start + BRAPI_AUTH_BATCH_SIZE]
            url = f"{BRAPI_BASE_URL}/{','.join(batch)}"
            try:
                resp = client.get(url)
            except httpx.HTTPError:
                logger.warning(
                    "Falha de rede ao consultar brapi.dev para lote %s", batch
                )
                continue

            if resp.status_code in _BRAPI_FAIL_FAST_STATUSES:
                logger.warning(
                    "brapi.dev retornou HTTP %d; abortando lotes restantes.",
                    resp.status_code,
                )
                break
            if resp.status_code >= 400:
                logger.warning(
                    "brapi.dev retornou HTTP %d para lote %s",
                    resp.status_code,
                    batch,
                )
                continue

            try:
                payload = orjson.loads(resp.content)
            except (orjson.JSONDecodeError, ValueError):
                logger.warning("Resposta inválida da brapi.dev para lote %s", batch)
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
    session: Session,
    timeout: float | None = None,
    brapi_transport: httpx.BaseTransport | None = None,
) -> tuple[int, list[str]]:
    """Atualiza o preço atual dos ativos ativos na B3 de forma não destrutiva.

    Consulta apenas posições de renda variável com ``quantity > 0``. Quando
    ``BRAPI_TOKEN`` está configurado, consulta ``brapi.dev`` em lotes de 20 via
    ``httpx.Client`` (com fail-fast em HTTP 401/403/429) e recorre ao
    ``yfinance`` (``.SA``) para os tickers restantes. Sem ``BRAPI_TOKEN``, vai
    direto ao ``yfinance`` em um único lote. Em caso de erro ou preço inválido,
    preserva ``current_price`` e ``price_updated_at`` existentes.

    Args:
        session: Sessão do banco.
        timeout: Tempo limite em segundos por provedor (padrão da configuração).
        brapi_transport: Transporte ``httpx`` opcional para testes isolados.

    Returns:
        Tupla ``(atualizados, falharam)`` com a contagem de ativos atualizados e
        a lista de tickers que não puderam ser atualizados.
    """
    assets = [
        a
        for a in session.exec(select(Asset)).all()
        if not a.divisible and a.quantity > 0
    ]
    if not assets:
        return 0, []

    effective_timeout = config.QUOTE_TIMEOUT_SECONDS if timeout is None else timeout
    tickers = [a.ticker.strip().upper() for a in assets]

    prices: dict[str, float] = {}
    if config.BRAPI_TOKEN.strip():
        prices = _fetch_brapi_quotes(
            tickers,
            timeout=effective_timeout,
            transport=brapi_transport,
        )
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
