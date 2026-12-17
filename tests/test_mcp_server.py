"""Testes unitários do cliente HTTP e das tools do servidor MCP do Midas."""

import asyncio

import httpx
import orjson
import pytest
from mcp.types import CallToolResult

from app.mcp_server import (
    MidasAPIClient,
    MidasAPIError,
    MidasClientConfig,
    build_mcp_server,
)


def test_api_client_sends_bearer_token_and_decodes_json() -> None:
    """MidasAPIClient envia Authorization Bearer e decodifica resposta JSON."""
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("Authorization", "")
        captured["path"] = request.url.path
        return httpx.Response(
            200,
            content=orjson.dumps({"status": "ok", "version": "0.8.0"}),
            headers={"content-type": "application/json"},
        )

    client = MidasAPIClient(
        cfg=MidasClientConfig(
            base_url="https://midas.example.test",
            api_token="meu-token",
        ),
        transport=httpx.MockTransport(handler),
    )

    result = client.request_json("GET", "/api/v1/health")

    assert captured["auth"] == "Bearer meu-token"
    assert captured["path"] == "/api/v1/health"
    assert result["status"] == "ok"


def test_api_client_raises_clear_error_on_http_401() -> None:
    """Erro HTTP 401 deve levantar MidasAPIError com detalhe da API."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            content=orjson.dumps({"detail": "Token de API ausente ou inválido."}),
        )

    client = MidasAPIClient(
        cfg=MidasClientConfig(base_url="https://midas.example.test"),
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(MidasAPIError, match="HTTP 401"):
        client.request_json("GET", "/api/v1/portfolio/snapshot")


def test_mcp_server_exposes_all_readonly_tools_and_routes_calls() -> None:
    """FastMCP expõe todas as tools read-only e encaminha parâmetros corretamente."""
    recorded: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append((request.method, str(request.url), request.content))
        return httpx.Response(
            200,
            content=orjson.dumps({"ok": True, "path": request.url.path}),
            headers={"content-type": "application/json"},
        )

    client = MidasAPIClient(
        cfg=MidasClientConfig(
            base_url="https://midas.example.test",
            api_token="tok-123",
        ),
        transport=httpx.MockTransport(handler),
    )
    server = build_mcp_server(client=client)

    async def _exercise() -> tuple[set[str], dict[str, object]]:
        tools = await server.list_tools()
        names = {t.name for t in tools}
        await server.call_tool("midas_portfolio_snapshot", {})
        await server.call_tool("midas_simulate_contribution", {"amount": 800.0})
        await server.call_tool("midas_asset_dossier", {"ticker": "CDB 100% CDI"})
        await server.call_tool(
            "midas_market_events",
            {"days": 14, "unread_only": True, "ticker": "bbas3"},
        )
        await server.call_tool("midas_portfolio_risk", {})
        await server.call_tool("midas_portfolio_risk", {"risk_free_annual": 0.12})
        await server.call_tool("midas_ledger_reconciliation", {})
        await server.call_tool(
            "midas_ledger_transactions",
            {"ticker": "BBAS3", "tx_type": "buy", "source": "pluggy", "offset": 5},
        )
        raw = await server.call_tool("midas_health", {})
        assert isinstance(raw, CallToolResult)
        assert raw.structured_content is not None
        return names, dict(raw.structured_content)

    tool_names, health_out = asyncio.run(_exercise())

    assert tool_names == {
        "midas_health",
        "midas_portfolio_snapshot",
        "midas_simulate_contribution",
        "midas_asset_dossier",
        "midas_portfolio_risk",
        "midas_market_events",
        "midas_screener",
        "midas_pluggy_status",
        "midas_pluggy_item",
        "midas_pluggy_investments",
        "midas_portfolio_performance",
        "midas_ledger_transactions",
        "midas_ledger_reconciliation",
        "midas_ledger_income",
        "midas_daily_briefing",
    }
    assert health_out["ok"] is True
    assert recorded[0][0] == "GET"
    assert recorded[0][1].endswith("/api/v1/portfolio/snapshot")
    assert recorded[1][0] == "POST"
    assert orjson.loads(recorded[1][2]) == {"amount": 800.0}
    assert "/api/v1/assets/CDB%20100%25%20CDI" in recorded[2][1]
    assert "days=14" in recorded[3][1]
    assert "unread_only=true" in recorded[3][1]
    assert "ticker=BBAS3" in recorded[3][1]
    # midas_portfolio_risk() sem rf omite ?rf para usar ^CDI real
    assert recorded[4][1].endswith("/api/v1/portfolio/risk")
    assert "rf=0.12" in recorded[5][1]
    assert recorded[6][1].endswith("/api/v1/ledger/reconciliation")
    assert "tx_type=buy" in recorded[7][1]
    assert "source=pluggy" in recorded[7][1]
    assert "offset=5" in recorded[7][1]
