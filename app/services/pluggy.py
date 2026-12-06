"""Integração Open Finance com a API REST e Webhooks da Pluggy (Meu Pluggy)."""

from __future__ import annotations

import hashlib
import hmac
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

import httpx
import orjson

from app.core import config

logger = logging.getLogger(__name__)

_API_KEY_TTL_SECONDS = 90 * 60
_HTTP_TIMEOUT_SECONDS = 20.0


class PluggyError(RuntimeError):
    """Erro retornado ao interagir com a API da Pluggy."""


@dataclass(frozen=True)
class PluggyWebhookEvent:
    """Resumo do último evento de webhook recebido da Pluggy."""

    event: str
    event_id: str | None
    item_id: str | None
    client_id: str | None
    received_at_utc: str
    error_message: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Serializa o evento para dicionário JSON.

        Returns:
            Representação em dicionário do evento recebido.
        """
        return asdict(self)


_state_lock = threading.Lock()
_cached_api_key: str | None = None
_cached_api_key_exp: float = 0.0
_last_event: PluggyWebhookEvent | None = None
_last_item_id: str | None = None


def reset_runtime_state() -> None:
    """Limpa cache de API key e estado de webhook em memória (uso em testes)."""
    global _cached_api_key, _cached_api_key_exp, _last_event, _last_item_id
    with _state_lock:
        _cached_api_key = None
        _cached_api_key_exp = 0.0
        _last_event = None
        _last_item_id = None


def set_active_item_id(item_id: str) -> None:
    """Armazena o último ``itemId`` conectado em memória.

    Args:
        item_id: Identificador UUID da conexão Pluggy.
    """
    global _last_item_id
    clean = item_id.strip()
    if not clean:
        return
    with _state_lock:
        _last_item_id = clean


def resolve_item_id(explicit_item_id: str | None = None) -> str | None:
    """Resolve qual ``itemId`` usar (explícito > env > último webhook/connect).

    Args:
        explicit_item_id: ID informado diretamente na chamada.

    Returns:
        ``itemId`` resolvido ou ``None`` se nenhum estiver disponível.
    """
    if explicit_item_id and explicit_item_id.strip():
        return explicit_item_id.strip()
    if config.PLUGGY_ITEM_ID.strip():
        return config.PLUGGY_ITEM_ID.strip()
    with _state_lock:
        return _last_item_id


def record_webhook_event(event: PluggyWebhookEvent) -> None:
    """Guarda o evento de webhook mais recente e atualiza ``_last_item_id``.

    Args:
        event: Evento estruturado recebido da Pluggy.
    """
    global _last_event, _last_item_id
    with _state_lock:
        _last_event = event
        if event.item_id:
            _last_item_id = event.item_id


def get_webhook_status() -> dict[str, object]:
    """Retorna o estado atual da integração Pluggy em memória e configuração.

    Returns:
        Dicionário com flags de configuração, ``item_id`` ativo e último evento.
    """
    with _state_lock:
        last_ev = _last_event.to_dict() if _last_event is not None else None
        cached_item = _last_item_id
    env_item = config.PLUGGY_ITEM_ID.strip() or None
    return {
        "enabled": config.is_pluggy_enabled(),
        "webhook_secret_configured": bool(config.PLUGGY_WEBHOOK_SECRET.strip()),
        "webhook_url": config.PLUGGY_WEBHOOK_URL.strip() or None,
        "active_item_id": env_item or cached_item,
        "last_event": last_ev,
    }


def verify_webhook_signature(
    raw_body: bytes,
    signature_header: str | None,
    secret: str,
) -> bool:
    """Valida a assinatura HMAC-SHA256 do cabeçalho ``X-Pluggy-Signature``.

    Formato esperado pela Pluggy: ``t=<unix-timestamp>,v1=<hex-hmac>``.

    Args:
        raw_body: Corpo bruto em bytes exatamente como recebido na requisição.
        signature_header: Valor do cabeçalho ``X-Pluggy-Signature``.
        secret: Segredo de assinatura configurado na Pluggy.

    Returns:
        ``True`` se a assinatura corresponder ao HMAC esperado.
    """
    clean_secret = secret.strip()
    if not clean_secret or not signature_header:
        return False

    timestamp = ""
    received_sig = ""
    for part in signature_header.split(","):
        key, sep, value = part.strip().partition("=")
        if not sep:
            continue
        if key == "t":
            timestamp = value.strip()
        elif key == "v1":
            received_sig = value.strip().lower()

    if not timestamp or not received_sig:
        return False

    signed_payload = f"{timestamp}.".encode() + raw_body
    expected_sig = hmac.new(
        clean_secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(received_sig, expected_sig)


def verify_webhook_authorization(
    raw_body: bytes,
    signature_header: str | None,
    authorization_header: str | None,
) -> bool:
    """Verifica se uma chamada ao webhook Pluggy está autorizada.

    - Se ``PLUGGY_WEBHOOK_SECRET`` estiver definido, exige assinatura
      ``X-Pluggy-Signature`` válida **ou** ``Authorization: Bearer <secret>``.
    - Se ``PLUGGY_WEBHOOK_SECRET`` estiver vazio mas ``PLUGGY_CLIENT_ID`` e
      ``PLUGGY_CLIENT_SECRET`` estiverem configurados, permite o modo de
      onboarding/teste do dashboard.
    - Caso contrário, rejeita a requisição.

    Args:
        raw_body: Corpo bruto em bytes da requisição HTTP.
        signature_header: Valor opcional de ``X-Pluggy-Signature``.
        authorization_header: Valor opcional de ``Authorization``.

    Returns:
        ``True`` se o webhook puder ser processado.
    """
    secret = config.PLUGGY_WEBHOOK_SECRET.strip()
    if secret:
        if verify_webhook_signature(raw_body, signature_header, secret):
            return True
        if authorization_header:
            scheme, sep, token = authorization_header.strip().partition(" ")
            if sep and scheme.lower() == "bearer" and token.strip():
                return hmac.compare_digest(token.strip(), secret)
        return False

    return config.is_pluggy_enabled()


def _extract_error(resp: httpx.Response) -> str:
    try:
        data = orjson.loads(resp.content)
        if isinstance(data, dict):
            msg = data.get("message") or data.get("detail") or data.get("error")
            if msg:
                return str(msg)
    except orjson.JSONDecodeError:
        pass
    return resp.text[:200] or resp.reason_phrase


def _http_json(
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    params: dict[str, str | int] | None = None,
    json_body: dict[str, object] | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, object]:
    url = f"{config.PLUGGY_API_BASE_URL}{path}"
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    content: bytes | None = None
    if json_body is not None:
        content = orjson.dumps(json_body)
        req_headers["Content-Type"] = "application/json"

    try:
        with httpx.Client(timeout=_HTTP_TIMEOUT_SECONDS, transport=transport) as client:
            resp = client.request(
                method=method,
                url=url,
                headers=req_headers,
                params=params,
                content=content,
            )
    except httpx.HTTPError as exc:
        logger.error("Erro de rede ao chamar API da Pluggy em %s.", path)
        raise PluggyError(f"Falha de comunicação com a Pluggy: {exc}") from exc

    if resp.status_code >= 400:
        detail = _extract_error(resp)
        raise PluggyError(f"Pluggy API HTTP {resp.status_code}: {detail}")

    try:
        parsed = orjson.loads(resp.content)
    except orjson.JSONDecodeError as exc:
        raise PluggyError("Resposta inválida (não JSON) da API Pluggy.") from exc

    if not isinstance(parsed, dict):
        raise PluggyError("Resposta inesperada da API Pluggy (esperado objeto).")
    return parsed


def authenticate(transport: httpx.BaseTransport | None = None) -> str:
    """Autentica na Pluggy via ``POST /auth`` e retorna uma ``apiKey`` válida.

    Faz cache em memória por até 90 minutos (a chave da Pluggy expira em 2h).

    Args:
        transport: Transporte ``httpx`` opcional para testes isolados.

    Returns:
        Chave ``X-API-KEY`` temporária para chamadas autenticadas na Pluggy.

    Raises:
        PluggyError: Se credenciais não estiverem configuradas ou a API falhar.
    """
    global _cached_api_key, _cached_api_key_exp
    if not config.is_pluggy_enabled():
        raise PluggyError("Configure PLUGGY_CLIENT_ID e PLUGGY_CLIENT_SECRET no .env.")

    now = time.monotonic()
    with _state_lock:
        if _cached_api_key and now < _cached_api_key_exp:
            return _cached_api_key

    data = _http_json(
        "POST",
        "/auth",
        json_body={
            "clientId": config.PLUGGY_CLIENT_ID.strip(),
            "clientSecret": config.PLUGGY_CLIENT_SECRET.strip(),
        },
        transport=transport,
    )
    api_key = str(data.get("apiKey") or "").strip()
    if not api_key:
        raise PluggyError("API da Pluggy não retornou apiKey.")

    with _state_lock:
        _cached_api_key = api_key
        _cached_api_key_exp = time.monotonic() + _API_KEY_TTL_SECONDS
    return api_key


def create_connect_token(
    client_user_id: str = "midas-owner",
    webhook_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> str:
    """Gera um ``accessToken`` de sessão para abrir o Pluggy Connect Widget.

    Args:
        client_user_id: Identificador do usuário no Midas.
        webhook_url: URL pública opcional de webhook associada ao item criado.
        transport: Transporte ``httpx`` opcional para testes isolados.

    Returns:
        String ``accessToken`` pronta para o widget ``PluggyConnect``.

    Raises:
        PluggyError: Se a geração do token falhar.
    """
    api_key = authenticate(transport=transport)
    options: dict[str, object] = {"clientUserId": client_user_id.strip() or "midas"}
    effective_webhook = (webhook_url or config.PLUGGY_WEBHOOK_URL).strip()
    if effective_webhook:
        options["webhookUrl"] = effective_webhook

    data = _http_json(
        "POST",
        "/connect_token",
        headers={"X-API-KEY": api_key},
        json_body={"options": options},
        transport=transport,
    )
    token = str(data.get("accessToken") or "").strip()
    if not token:
        raise PluggyError("API da Pluggy não retornou accessToken.")
    return token


def fetch_item(
    item_id: str,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, object]:
    """Consulta os metadados e status detalhado de uma conexão (``GET /items/{id}``).

    Args:
        item_id: Identificador UUID da conexão Open Finance na Pluggy.
        transport: Transporte ``httpx`` opcional para testes isolados.

    Returns:
        Objeto do item com ``status``, ``executionStatus``, ``connector`` e
        ``statusDetail`` (incluindo diagnóstico por produto/investimentos).

    Raises:
        PluggyError: Se ``item_id`` estiver vazio ou a API retornar erro.
    """
    clean_item = item_id.strip()
    if not clean_item:
        raise PluggyError("Informe um itemId válido da Pluggy.")
    api_key = authenticate(transport=transport)
    return _http_json(
        "GET",
        f"/items/{clean_item}",
        headers={"X-API-KEY": api_key},
        transport=transport,
    )


def fetch_investments(
    item_id: str,
    include_transactions: bool = False,
    active_only: bool = False,
    on_progress: Callable[[int, int], None] | None = None,
    transport: httpx.BaseTransport | None = None,
) -> list[dict[str, object]]:
    """Lista os investimentos de um ``itemId`` na Pluggy (com paginação).

    Args:
        item_id: Identificador da conexão Open Finance na Pluggy.
        include_transactions: Se ``True``, busca também as transações de cada
            investimento em paralelo via ``GET /investments/{id}/transactions``.
        active_only: Se ``True``, filtra apenas investimentos com ``status == ACTIVE``.
        on_progress: Callback opcional ``(concluido, total)`` durante coleta.
        transport: Transporte ``httpx`` opcional para testes isolados.

    Returns:
        Lista de investimentos retornados pela Pluggy.

    Raises:
        PluggyError: Em erro de autenticação ou consulta na Pluggy.
    """
    clean_item = item_id.strip()
    if not clean_item:
        raise PluggyError("Informe um itemId válido da Pluggy.")

    api_key = authenticate(transport=transport)
    headers = {"X-API-KEY": api_key}

    results: list[dict[str, object]] = []
    page = 1
    while True:
        data = _http_json(
            "GET",
            "/investments",
            headers=headers,
            params={"itemId": clean_item, "page": page, "pageSize": 500},
            transport=transport,
        )
        raw_items = data.get("results")
        if isinstance(raw_items, list):
            for entry in raw_items:
                if not isinstance(entry, dict):
                    continue
                if active_only and str(entry.get("status") or "").upper() != "ACTIVE":
                    continue
                results.append(dict(entry))
        total_pages_raw = data.get("totalPages")
        total_pages = int(total_pages_raw) if isinstance(total_pages_raw, int) else 1
        if page >= total_pages:
            break
        page += 1

    if include_transactions and results:
        total = len(results)

        def _fetch_one(inv_id: str) -> list[object]:
            all_txs: list[object] = []
            tx_page = 1
            while True:
                tx_data = _http_json(
                    "GET",
                    f"/investments/{inv_id}/transactions",
                    headers=headers,
                    params={"page": tx_page, "pageSize": 500},
                    transport=transport,
                )
                tx_raw = tx_data.get("results")
                if isinstance(tx_raw, list):
                    all_txs.extend(tx_raw)
                total_pages_raw = tx_data.get("totalPages")
                total_tx_pages = (
                    int(total_pages_raw)
                    if isinstance(total_pages_raw, int) and total_pages_raw > 0
                    else 1
                )
                if tx_page >= total_tx_pages:
                    break
                tx_page += 1
            return all_txs

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {}
            for inv in results:
                inv_id = str(inv.get("id") or "").strip()
                if not inv_id:
                    inv["transactions"] = []
                    continue
                futures[pool.submit(_fetch_one, inv_id)] = inv

            for done, fut in enumerate(as_completed(futures), start=1):
                inv = futures[fut]
                inv["transactions"] = fut.result()
                if on_progress is not None:
                    on_progress(done, total)

    return results


def parse_webhook_payload(raw_body: bytes) -> PluggyWebhookEvent:
    """Decodifica o JSON de um webhook da Pluggy em ``PluggyWebhookEvent``.

    Args:
        raw_body: Corpo bruto recebido no ``POST /api/webhooks/pluggy``.

    Returns:
        Evento estruturado com timestamp UTC de recebimento.

    Raises:
        ValueError: Se o corpo não for um objeto JSON válido.
    """
    try:
        parsed = orjson.loads(raw_body)
    except orjson.JSONDecodeError as exc:
        raise ValueError("Payload JSON inválido no webhook da Pluggy.") from exc

    if not isinstance(parsed, dict):
        raise ValueError("Payload do webhook da Pluggy deve ser um objeto JSON.")

    event_name = str(parsed.get("event") or "unknown").strip()
    event_id_raw = parsed.get("eventId") or parsed.get("id")
    item_id_raw = parsed.get("itemId")
    client_id_raw = parsed.get("clientId")
    error_raw = parsed.get("error")
    error_msg: str | None = None
    if isinstance(error_raw, dict):
        error_msg = str(error_raw.get("message") or error_raw.get("code") or error_raw)
    elif error_raw is not None:
        error_msg = str(error_raw)

    return PluggyWebhookEvent(
        event=event_name,
        event_id=str(event_id_raw) if event_id_raw is not None else None,
        item_id=str(item_id_raw) if item_id_raw is not None else None,
        client_id=str(client_id_raw) if client_id_raw is not None else None,
        received_at_utc=datetime.now(UTC).isoformat(),
        error_message=error_msg,
    )
