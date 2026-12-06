"""Testes unitários e de integração para Open Finance (Pluggy e webhooks)."""

import hashlib
import hmac
from collections.abc import Generator
from unittest.mock import patch

import httpx
import orjson
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import pluggy


@pytest.fixture(autouse=True)
def clean_pluggy_state() -> Generator[None, None, None]:
    """Garante isolamento do cache e estado de webhook Pluggy entre testes."""
    pluggy.reset_runtime_state()
    yield
    pluggy.reset_runtime_state()


def _sign_body(raw_body: bytes, secret: str, timestamp: str = "1700000000") -> str:
    sig = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.".encode() + raw_body,
        hashlib.sha256,
    ).hexdigest()
    return f"t={timestamp},v1={sig}"


def test_verify_webhook_signature_valid_and_invalid() -> None:
    """Assinatura HMAC-SHA256 válida passa e corpo adulterado falha."""
    body = b'{"event":"item/updated","itemId":"item-123"}'
    secret = "whsec_teste_123"
    header = _sign_body(body, secret)

    assert pluggy.verify_webhook_signature(body, header, secret) is True
    assert pluggy.verify_webhook_signature(body + b" ", header, secret) is False
    assert pluggy.verify_webhook_signature(body, "t=123,v1=deadbeef", secret) is False
    assert pluggy.verify_webhook_signature(body, None, secret) is False


def test_webhook_endpoint_validates_signature_and_records_item() -> None:
    """POST /api/webhooks/pluggy valida assinatura, grava itemId e retorna 200."""
    secret = "whsec_segredo"
    payload = {
        "event": "item/created",
        "eventId": "evt-001",
        "itemId": "item-uuid-inter",
        "clientId": "cli-123",
    }
    raw_body = orjson.dumps(payload)
    good_sig = _sign_body(raw_body, secret)

    with (
        patch("app.core.config.is_auth_enabled", return_value=True),
        patch("app.core.config.PLUGGY_CLIENT_ID", "cli-123"),
        patch("app.core.config.PLUGGY_CLIENT_SECRET", "sec-123"),
        patch("app.core.config.PLUGGY_WEBHOOK_SECRET", secret),
        TestClient(app, follow_redirects=False) as client,
    ):
        # Sem assinatura -> 401 (nunca redireciona para /login)
        r_no_sig = client.post("/api/webhooks/pluggy", content=raw_body)
        assert r_no_sig.status_code == 401

        # Com assinatura válida -> 200 {"received": true}
        r_ok = client.post(
            "/api/webhooks/pluggy",
            content=raw_body,
            headers={"X-Pluggy-Signature": good_sig},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["received"] is True
        assert pluggy.resolve_item_id() == "item-uuid-inter"

        # clientId divergente -> 401
        bad_payload = orjson.dumps({**payload, "clientId": "outro-client"})
        bad_sig = _sign_body(bad_payload, secret)
        r_wrong_client = client.post(
            "/api/webhooks/pluggy",
            content=bad_payload,
            headers={"X-Pluggy-Signature": bad_sig},
        )
        assert r_wrong_client.status_code == 401


def test_webhook_onboarding_without_secret_accepts_when_configured() -> None:
    """Durante setup inicial sem PLUGGY_WEBHOOK_SECRET, aceita teste da Pluggy."""
    payload = orjson.dumps({"event": "item/updated", "itemId": "item-teste"})

    with (
        patch("app.core.config.PLUGGY_CLIENT_ID", "cli-abc"),
        patch("app.core.config.PLUGGY_CLIENT_SECRET", "sec-abc"),
        patch("app.core.config.PLUGGY_WEBHOOK_SECRET", ""),
        TestClient(app) as client,
    ):
        resp = client.post("/api/webhooks/pluggy", content=payload)
        assert resp.status_code == 200
        assert resp.json()["received"] is True
        status = pluggy.get_webhook_status()
        assert status["active_item_id"] == "item-teste"


def test_pluggy_rest_client_auth_connect_token_and_investments() -> None:
    """Cliente Pluggy autentica, gera connect token e busca investimentos/transações."""
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path == "/auth":
            return httpx.Response(200, content=orjson.dumps({"apiKey": "key-xyz"}))
        if request.url.path == "/connect_token":
            assert request.headers.get("X-API-KEY") == "key-xyz"
            return httpx.Response(
                200, content=orjson.dumps({"accessToken": "connect-tok-1"})
            )
        if request.url.path == "/investments":
            assert request.url.params.get("itemId") == "item-inter"
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "totalPages": 1,
                        "results": [
                            {
                                "id": "inv-1",
                                "type": "EQUITY",
                                "code": "BBAS3",
                                "balance": 2500.0,
                            }
                        ],
                    }
                ),
            )
        if request.url.path == "/investments/inv-1/transactions":
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {"results": [{"id": "tx-1", "type": "BUY", "amount": 2500.0}]}
                ),
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    with (
        patch("app.core.config.PLUGGY_CLIENT_ID", "cli-1"),
        patch("app.core.config.PLUGGY_CLIENT_SECRET", "sec-1"),
    ):
        token = pluggy.create_connect_token(
            client_user_id="thales", transport=transport
        )
        investments = pluggy.fetch_investments(
            "item-inter", include_transactions=True, transport=transport
        )

    assert token == "connect-tok-1"
    assert len(investments) == 1
    assert investments[0]["code"] == "BBAS3"
    txs = investments[0]["transactions"]
    assert isinstance(txs, list) and len(txs) == 1
    # /auth só deve ser chamado uma vez por conta do cache de API key
    assert calls.count(("POST", "/auth")) == 1


def test_pluggy_fetch_investments_paginates_all_transaction_pages() -> None:
    """Paginação de /investments/{id}/transactions percorre todas as totalPages."""
    tx_pages_requested: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth":
            return httpx.Response(200, content=orjson.dumps({"apiKey": "k-page"}))
        if request.url.path == "/investments":
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "totalPages": 1,
                        "results": [
                            {"id": "inv-multi", "type": "EQUITY", "code": "ITSA4"}
                        ],
                    }
                ),
            )
        if request.url.path == "/investments/inv-multi/transactions":
            page = request.url.params.get("page")
            tx_pages_requested.append(page)
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "page": int(page or "1"),
                        "totalPages": 3,
                        "results": [
                            {"id": f"tx-p{page}", "type": "BUY", "amount": 100.0}
                        ],
                    }
                ),
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    with (
        patch("app.core.config.PLUGGY_CLIENT_ID", "cli-1"),
        patch("app.core.config.PLUGGY_CLIENT_SECRET", "sec-1"),
    ):
        investments = pluggy.fetch_investments(
            "item-inter", include_transactions=True, transport=transport
        )

    assert tx_pages_requested == ["1", "2", "3"]
    txs = investments[0]["transactions"]
    assert isinstance(txs, list)
    assert [tx["id"] for tx in txs if isinstance(tx, dict)] == [
        "tx-p1",
        "tx-p2",
        "tx-p3",
    ]


def test_api_connect_token_and_v1_pluggy_endpoints() -> None:
    """Rotas /api/pluggy/connect-token e /api/v1/pluggy/* respondem corretamente."""
    with (
        patch("app.core.config.PLUGGY_CLIENT_ID", "cli-1"),
        patch("app.core.config.PLUGGY_CLIENT_SECRET", "sec-1"),
        patch("app.core.config.PLUGGY_ITEM_ID", "item-env-1"),
        patch("app.services.pluggy.create_connect_token", return_value="tok-widget"),
        patch(
            "app.services.pluggy.fetch_item",
            return_value={
                "id": "item-env-1",
                "status": "UPDATED",
                "connector": {"name": "Inter", "products": ["ACCOUNTS", "INVESTMENTS"]},
            },
        ),
        patch(
            "app.services.pluggy.fetch_investments",
            return_value=[{"id": "inv-1", "code": "WRLD11", "balance": 500.0}],
        ),
        TestClient(app) as client,
    ):
        r_tok = client.post(
            "/api/pluggy/connect-token", json={"clientUserId": "thales"}
        )
        assert r_tok.status_code == 200
        assert r_tok.json()["accessToken"] == "tok-widget"

        r_status = client.get("/api/v1/pluggy/status")
        assert r_status.status_code == 200
        assert r_status.json()["pluggy"]["active_item_id"] == "item-env-1"

        r_item = client.get("/api/v1/pluggy/item")
        assert r_item.status_code == 200
        assert r_item.json()["item"]["status"] == "UPDATED"

        r_inv = client.get("/api/v1/pluggy/investments")
        assert r_inv.status_code == 200
        body = r_inv.json()
        assert body["metadata"]["item_id"] == "item-env-1"
        assert body["investments"][0]["code"] == "WRLD11"
