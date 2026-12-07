"""Helper HTTP com retry exponencial curto para integrações externas."""

from __future__ import annotations

import logging
import random
import time

import httpx

from app.core import config

logger = logging.getLogger(__name__)

RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})


def get_with_retry(
    client: httpx.Client,
    url: str,
    params: dict[str, str] | None = None,
    max_retries: int = 2,
    base_delay: float = 0.25,
) -> httpx.Response:
    """Executa ``GET`` com retry exponencial curto para erros transitórios.

    Reexecuta em HTTP 429/500/502/503/504 ou ``httpx.TimeoutException`` /
    ``TimeoutError``. Quando ``config.TESTING`` é ``True`` (ou ``base_delay <= 0``),
    pula o ``time.sleep`` para não atrasar testes unitários.

    Args:
        client: Cliente ``httpx.Client`` ativo.
        url: URL de destino.
        params: Parâmetros opcionais de query string.
        max_retries: Número máximo de novas tentativas após a primeira falha.
        base_delay: Atraso base em segundos para backoff exponencial com jitter.

    Returns:
        Última resposta ``httpx.Response`` recebida.

    Raises:
        httpx.HTTPError: Se todas as tentativas falharem com erro de transporte.
        TimeoutError: Se todas as tentativas estourarem timeout.
    """
    attempts = max(0, max_retries) + 1
    last_response: httpx.Response | None = None

    for attempt in range(attempts):
        try:
            resp = client.get(url, params=params)
        except (httpx.TimeoutException, httpx.TransportError, TimeoutError) as exc:
            if attempt >= attempts - 1:
                raise
            logger.warning(
                "Retry HTTP (%d/%d) após erro transitório em %s: %s",
                attempt + 1,
                max_retries,
                url,
                exc,
            )
            if not config.TESTING and base_delay > 0:
                delay = base_delay * (2**attempt) + random.uniform(
                    0.0, base_delay * 0.5
                )
                time.sleep(delay)
            continue

        last_response = resp
        if resp.status_code not in RETRYABLE_STATUS_CODES or attempt >= attempts - 1:
            return resp

        logger.warning(
            "Retry HTTP (%d/%d) após status %d em %s",
            attempt + 1,
            max_retries,
            resp.status_code,
            url,
        )
        if not config.TESTING and base_delay > 0:
            delay = base_delay * (2**attempt) + random.uniform(0.0, base_delay * 0.5)
            time.sleep(delay)

    assert last_response is not None
    return last_response
