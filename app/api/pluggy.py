"""Rotas de integração Open Finance da Pluggy (webhook e Pluggy Connect)."""

from __future__ import annotations

import hmac
import logging
from typing import Annotated

import orjson
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from app.core import config
from app.services import jobs, pluggy, scheduler

logger = logging.getLogger(__name__)

router = APIRouter(tags=["pluggy"])


class ConnectTokenRequest(BaseModel):
    """Corpo opcional para gerar connect token da Pluggy."""

    clientUserId: str = "midas-owner"


class SaveItemRequest(BaseModel):
    """Corpo JSON enviado pelo widget Pluggy Connect ao concluir conexão."""

    itemId: str


def _json_response(payload: dict[str, object], status_code: int = 200) -> Response:
    return Response(
        content=orjson.dumps(payload),
        media_type="application/json",
        status_code=status_code,
    )


@router.post("/api/webhooks/pluggy")
async def pluggy_webhook(request: Request) -> Response:
    """Recebe eventos de webhook da Pluggy e responde 200 rapidamente (< 5s).

    Valida ``X-Pluggy-Signature`` (HMAC-SHA256 sobre o corpo bruto) ou
    ``Authorization: Bearer`` quando ``PLUGGY_WEBHOOK_SECRET`` está configurado.

    Args:
        request: Requisição HTTP recebida da Pluggy.

    Returns:
        Resposta JSON ``{"received": true}`` em caso de sucesso.
    """
    raw_body = await request.body()
    sig_header = request.headers.get("X-Pluggy-Signature")
    auth_header = request.headers.get("Authorization")

    if not pluggy.verify_webhook_authorization(raw_body, sig_header, auth_header):
        if not config.is_pluggy_enabled() and not config.PLUGGY_WEBHOOK_SECRET.strip():
            return _json_response(
                {"detail": "Integração Pluggy não configurada no servidor."},
                status_code=503,
            )
        return _json_response(
            {"detail": "Assinatura ou autorização de webhook Pluggy inválida."},
            status_code=401,
        )

    try:
        event = pluggy.parse_webhook_payload(raw_body)
    except ValueError as exc:
        return _json_response({"detail": str(exc)}, status_code=400)

    expected_client = config.PLUGGY_CLIENT_ID.strip()
    if (
        expected_client
        and event.client_id
        and not hmac.compare_digest(event.client_id, expected_client)
    ):
        logger.warning("Webhook Pluggy rejeitado: clientId divergente.")
        return _json_response({"detail": "clientId não autorizado."}, status_code=401)

    pluggy.record_webhook_event(event)
    logger.info(
        "Webhook Pluggy recebido: event=%s event_id=%s item_id=%s",
        event.event,
        event.event_id,
        event.item_id,
    )
    sync_triggered = False
    if event.event == "item/error":
        logger.warning(
            "Webhook Pluggy reportou erro no item %s: %s",
            event.item_id,
            event.error_message,
        )
    elif (
        event.event in ("item/created", "item/updated")
        and config.is_pluggy_enabled()
        and pluggy.resolve_item_id(event.item_id) is not None
        and not config.TESTING
    ):
        jobs.trigger(
            "pluggy_sync",
            scheduler.run_pluggy_sync_job,
            "Sincronizando carteira via Pluggy (webhook)...",
        )
        sync_triggered = True

    return _json_response(
        {
            "received": True,
            "event": event.event,
            "eventId": event.event_id,
            "sync_triggered": sync_triggered,
        }
    )


async def _get_raw_body(request: Request) -> bytes:
    """Lê o corpo bruto da requisição sem bloquear o event loop."""
    return await request.body()


@router.post("/api/pluggy/connect-token")
def pluggy_connect_token(raw: Annotated[bytes, Depends(_get_raw_body)]) -> Response:
    """Gera ``accessToken`` para inicializar o Pluggy Connect Widget no browser.

    Args:
        raw: Corpo JSON bruto opcional (com ``clientUserId``).

    Returns:
        Resposta JSON ``{"accessToken": "..."}``.

    Raises:
        HTTPException: 503 se a Pluggy não estiver configurada ou 502 em erro externo.
    """
    if not config.is_pluggy_enabled():
        raise HTTPException(
            status_code=503,
            detail="Configure PLUGGY_CLIENT_ID e PLUGGY_CLIENT_SECRET no .env.",
        )

    client_user_id = "midas-owner"
    if raw.strip():
        try:
            body_data = orjson.loads(raw)
        except orjson.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="JSON inválido.") from exc
        if isinstance(body_data, dict) and body_data.get("clientUserId"):
            client_user_id = str(body_data["clientUserId"]).strip() or "midas-owner"

    try:
        access_token = pluggy.create_connect_token(client_user_id=client_user_id)
    except pluggy.PluggyError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return _json_response({"accessToken": access_token})


@router.post("/api/pluggy/item")
def pluggy_save_item(body: SaveItemRequest) -> Response:
    """Registra o ``itemId`` retornado pelo Pluggy Connect Widget em memória.

    Args:
        body: Payload JSON contendo ``itemId``.

    Returns:
        Confirmação JSON com o ``itemId`` ativo.

    Raises:
        HTTPException: 422 se ``itemId`` estiver vazio.
    """
    clean_id = body.itemId.strip()
    if not clean_id:
        raise HTTPException(status_code=422, detail="Informe um itemId válido.")
    pluggy.set_active_item_id(clean_id)
    logger.info("Conexão Pluggy registrada via widget: item_id=%s", clean_id)
    return _json_response({"saved": True, "itemId": clean_id})
