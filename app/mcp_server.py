"""Servidor MCP fino (stdio) que consome a API JSON v1 do Midas."""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from typing import Self
from urllib.parse import quote

import httpx
import orjson
from dotenv import load_dotenv
from mcp.server import MCPServer

logger = logging.getLogger(__name__)

DEFAULT_API_URL = "http://127.0.0.1:8000"
DEFAULT_TIMEOUT_SECONDS = 20.0


class MidasAPIError(RuntimeError):
    """Erro retornado ao consultar a API v1 do Midas."""


@dataclass(frozen=True)
class MidasClientConfig:
    """Configuração de conexão HTTP para a API v1 do Midas."""

    base_url: str
    api_token: str = ""
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    @classmethod
    def from_env(cls) -> MidasClientConfig:
        """Lê ``MIDAS_API_URL``, ``MIDAS_API_TOKEN`` e timeout do ambiente.

        Returns:
            Configuração normalizada do cliente HTTP.
        """
        load_dotenv()
        base_url = os.getenv("MIDAS_API_URL", DEFAULT_API_URL).strip().rstrip("/")
        api_token = os.getenv("MIDAS_API_TOKEN", "").strip()
        raw_timeout = os.getenv("MIDAS_API_TIMEOUT", str(DEFAULT_TIMEOUT_SECONDS))
        try:
            timeout = float(raw_timeout)
        except ValueError:
            timeout = DEFAULT_TIMEOUT_SECONDS
        return cls(
            base_url=base_url or DEFAULT_API_URL,
            api_token=api_token,
            timeout_seconds=max(1.0, timeout),
        )


class MidasAPIClient:
    """Cliente HTTP fino e tipado sobre os endpoints ``/api/v1/*`` do Midas."""

    def __init__(
        self,
        cfg: MidasClientConfig | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        """Inicializa o cliente com configuração e transporte opcional.

        Args:
            cfg: Configuração da URL e token da API (usa ambiente se omitido).
            transport: Transporte ``httpx`` opcional para testes isolados.
        """
        self._cfg = cfg or MidasClientConfig.from_env()
        self._transport = transport
        self._client: httpx.Client | None = None
        self._client_lock = threading.Lock()

    def _get_client(self) -> httpx.Client:
        with self._client_lock:
            if self._client is None or self._client.is_closed:
                self._client = httpx.Client(
                    timeout=self._cfg.timeout_seconds,
                    transport=self._transport,
                )
            return self._client

    def close(self) -> None:
        """Fecha o cliente HTTP persistente quando aberto."""
        with self._client_lock:
            if self._client is not None and not self._client.is_closed:
                self._client.close()
            self._client = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def __del__(self) -> None:
        client = getattr(self, "_client", None)
        if client is not None and not getattr(client, "is_closed", True):
            client.close()

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self._cfg.api_token:
            headers["Authorization"] = f"Bearer {self._cfg.api_token}"
        return headers

    def request_json(
        self,
        method: str,
        path: str,
        params: dict[str, str | int | float | bool] | None = None,
        json_body: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Executa requisição HTTP contra a API v1 e decodifica JSON via orjson.

        Args:
            method: Método HTTP (``GET`` ou ``POST``).
            path: Caminho relativo (ex.: ``/api/v1/portfolio/snapshot``).
            params: Parâmetros de query opcionais.
            json_body: Corpo JSON opcional para requisições POST.

        Returns:
            Dicionário decodificado da resposta JSON.

        Raises:
            MidasAPIError: Em erro de rede, timeout, HTTP >= 400 ou JSON inválido.
        """
        url = f"{self._cfg.base_url}{path}"
        headers = self._headers()
        content: bytes | None = None
        if json_body is not None:
            content = orjson.dumps(json_body)
            headers["Content-Type"] = "application/json"

        try:
            client = self._get_client()
            resp = client.request(
                method=method,
                url=url,
                params=params,
                headers=headers,
                content=content,
            )
        except httpx.HTTPError as exc:
            logger.error("Erro de comunicação com a API do Midas em %s.", path)
            raise MidasAPIError(
                f"Falha ao conectar na API do Midas ({self._cfg.base_url}): {exc}"
            ) from exc

        if resp.status_code >= 400:
            detail = _extract_error_detail(resp)
            raise MidasAPIError(f"Midas API HTTP {resp.status_code}: {detail}")

        try:
            parsed = orjson.loads(resp.content)
        except orjson.JSONDecodeError as exc:
            msg = "Resposta inválida (não JSON) da API do Midas."
            raise MidasAPIError(msg) from exc

        if not isinstance(parsed, dict):
            msg = "Resposta inesperada da API do Midas (esperado objeto)."
            raise MidasAPIError(msg)
        return parsed


def _extract_error_detail(resp: httpx.Response) -> str:
    try:
        data = orjson.loads(resp.content)
        if isinstance(data, dict) and "detail" in data:
            return str(data["detail"])
    except orjson.JSONDecodeError:
        pass
    return resp.text[:200] or resp.reason_phrase


def build_mcp_server(client: MidasAPIClient | None = None) -> MCPServer:
    """Constrói e registra as tools somente leitura do servidor MCP do Midas.

    Args:
        client: Cliente HTTP opcional (usa ``MidasAPIClient()`` se omitido).

    Returns:
        Instância configurada de ``MCPServer``.
    """
    api = client or MidasAPIClient()
    mcp = MCPServer(
        name="midas",
        instructions=(
            "Acesso determinístico somente leitura à carteira de investimentos no "
            "Midas (alocação, metas, valuation multi-método, simulação de aporte, "
            "risco/Sharpe/Sortino, eventos CVM/Fundos.NET e Screener B3)."
        ),
    )

    @mcp.tool()
    def midas_health() -> dict[str, object]:
        """Verifica saúde da API do Midas, versão e carimbos de atualização.

        Returns:
            Status operacional, total de ativos e datas de última cotação/fundamentos.
        """
        return api.request_json("GET", "/api/v1/health")

    @mcp.tool()
    def midas_portfolio_snapshot() -> dict[str, object]:
        """Retorna radiografia completa da carteira, classes, metas e valuation.

        Returns:
            Resumo consolidado, bandas de alocação, posições e distribuição setorial.
        """
        return api.request_json("GET", "/api/v1/portfolio/snapshot")

    @mcp.tool()
    def midas_simulate_contribution(amount: float) -> dict[str, object]:
        """Simula plano determinístico de aporte sem alterar a carteira.

        Args:
            amount: Valor do aporte em reais (deve ser maior que zero).

        Returns:
            Plano de compras sugeridas, justificativas, ativos excluídos e valuation.
        """
        return api.request_json(
            "POST",
            "/api/v1/contributions/simulate",
            json_body={"amount": amount},
        )

    @mcp.tool()
    def midas_asset_dossier(ticker: str) -> dict[str, object]:
        """Retorna dossiê completo de um ativo (posição, valuation, watchlist e CVM).

        Args:
            ticker: Código do ativo na B3 ou nome do ativo (ex.: ``BBAS3``, ``HGLG11``).

        Returns:
            Posição atual, fundamentos, valuation multi-método e eventos recentes.
        """
        encoded = quote(ticker.strip(), safe="")
        return api.request_json("GET", f"/api/v1/assets/{encoded}")

    @mcp.tool()
    def midas_portfolio_risk(
        risk_free_annual: float | None = None,
    ) -> dict[str, object]:
        """Retorna análise de risco, correlação e auditorias Sharpe/Sortino/TWR.

        Args:
            risk_free_annual: Taxa livre de risco anual decimal opcional (ex.:
                0.105 = 10,5%). Quando omitida, usa a série real do CDI (BCB SGS 12).

        Returns:
            Volatilidade, drawdown, VaR 30d, Beta, correlação e métricas auditáveis.
        """
        params: dict[str, str | int | float | bool] | None = (
            {"rf": risk_free_annual} if risk_free_annual is not None else None
        )
        return api.request_json(
            "GET",
            "/api/v1/portfolio/risk",
            params=params,
        )

    @mcp.tool()
    def midas_market_events(
        days: int = 30,
        unread_only: bool = False,
        ticker: str | None = None,
    ) -> dict[str, object]:
        """Lista eventos oficiais da CVM (IPE) e B3 Fundos.NET da carteira.

        Args:
            days: Janela de dias para trás a partir de hoje (1 a 3650).
            unread_only: Se ``True``, retorna apenas eventos não lidos.
            ticker: Código opcional para filtrar eventos de um único ativo.

        Returns:
            Feed de eventos com data, categoria, assunto, resumo IA e link oficial.
        """
        params: dict[str, str | int | float | bool] = {
            "days": days,
            "unread_only": unread_only,
        }
        if ticker and ticker.strip():
            params["ticker"] = ticker.strip().upper()
        return api.request_json("GET", "/api/v1/events", params=params)

    @mcp.tool()
    def midas_screener(
        classe: str = "todos",
        escopo: str = "todos",
        segmento: str = "",
    ) -> dict[str, object]:
        """Consulta o Screener de oportunidades B3, Watchlist e cobertura BESST.

        Args:
            classe: Filtro de classe (``todos``, ``Ações``, ``FIIs``).
            escopo: Filtro de escopo (``todos``, ``qualidade``, ``fora``,
                ``watchlist``, ``besst``).
            segmento: Filtro opcional por segmento.

        Returns:
            Candidatos pontuados, valuation, flags anti-value-trap e setores BESST.
        """
        params: dict[str, str | int | float | bool] = {
            "classe": classe,
            "escopo": escopo,
        }
        if segmento.strip():
            params["segmento"] = segmento.strip()
        return api.request_json("GET", "/api/v1/screener", params=params)

    @mcp.tool()
    def midas_pluggy_status() -> dict[str, object]:
        """Consulta o status da integração Pluggy (Open Finance) e último webhook.

        Returns:
            Flags de configuração, ``active_item_id`` e último evento recebido.
        """
        return api.request_json("GET", "/api/v1/pluggy/status")

    @mcp.tool()
    def midas_pluggy_item(item_id: str | None = None) -> dict[str, object]:
        """Consulta diagnóstico da conexão Pluggy (produtos, statusDetail e erros).

        Args:
            item_id: UUID opcional da conexão Pluggy (usa o padrão do servidor
                se omitido).

        Returns:
            Metadados e ``statusDetail`` do item retornado pela Pluggy.
        """
        params: dict[str, str | int | float | bool] = {}
        if item_id and item_id.strip():
            params["item_id"] = item_id.strip()
        return api.request_json("GET", "/api/v1/pluggy/item", params=params or None)

    @mcp.tool()
    def midas_pluggy_investments(
        item_id: str | None = None,
        include_transactions: bool = False,
        active_only: bool = True,
    ) -> dict[str, object]:
        """Consulta investimentos ao vivo no Open Finance via Pluggy.

        Args:
            item_id: UUID opcional da conexão Pluggy (usa o padrão do servidor
                se omitido).
            include_transactions: Se ``True``, inclui transações por investimento.
            active_only: Se ``True`` (padrão), retorna apenas posições ativas.

        Returns:
            Investimentos retornados pela Pluggy com metadados da consulta.
        """
        params: dict[str, str | int | float | bool] = {
            "include_transactions": include_transactions,
            "active_only": active_only,
        }
        if item_id and item_id.strip():
            params["item_id"] = item_id.strip()
        return api.request_json("GET", "/api/v1/pluggy/investments", params=params)

    @mcp.tool()
    def midas_portfolio_performance() -> dict[str, object]:
        """Retorna performance consolidada estilo Ward (XIRR, TWR, renda e encerradas).

        Inclui o bloco ``closed_positions`` (``summary`` agregado e lista
        ``items`` de posições totalmente liquidadas apuradas pelo ledger).

        Returns:
            Lucro total, aportes líquidos, auditorias XIRR/TWR/Drawdown, cotas e
            posições encerradas.
        """
        return api.request_json("GET", "/api/v1/portfolio/performance")

    @mcp.tool()
    def midas_ledger_transactions(
        ticker: str | None = None,
        tx_type: str | None = None,
        source: str | None = None,
        offset: int = 0,
        limit: int = 100,
    ) -> dict[str, object]:
        """Lista movimentações registradas no ledger (compras, vendas, aportes).

        Args:
            ticker: Filtro opcional por código do ativo.
            tx_type: Filtro opcional por tipo (``buy``, ``sell``, ``deposit``, etc.).
            source: Filtro opcional por origem (``pluggy``, ``b3_extrato``, ``aporte``).
            offset: Deslocamento inicial para paginação.
            limit: Máximo de transações retornadas (1 a 500).

        Returns:
            Lista cronológica reversa de transações com taxas e origem.
        """
        params: dict[str, str | int | float | bool] = {"limit": limit}
        if ticker and ticker.strip():
            params["ticker"] = ticker.strip()
        if tx_type and tx_type.strip():
            params["tx_type"] = tx_type.strip().lower()
        if source and source.strip():
            params["source"] = source.strip()
        if offset > 0:
            params["offset"] = offset
        return api.request_json("GET", "/api/v1/ledger/transactions", params=params)

    @mcp.tool()
    def midas_ledger_reconciliation() -> dict[str, object]:
        """Compara custódia atual da carteira com posição e PM fiscal do ledger.

        Returns:
            Resumo e itens por ativo com divergências de quantidade/PM/principal
            e lucro realizado acumulado.
        """
        return api.request_json("GET", "/api/v1/ledger/reconciliation")

    @mcp.tool()
    def midas_ledger_income(
        months: int = 12,
        ticker: str | None = None,
    ) -> dict[str, object]:
        """Lista e agrega proventos líquidos efetivamente recebidos no ledger.

        Args:
            months: Janela em meses (0 retorna todo o histórico).
            ticker: Filtro opcional por código do ativo.

        Returns:
            Totais líquidos, série mensal, ranking por ativo e eventos.
        """
        params: dict[str, str | int | float | bool] = {"months": months}
        if ticker and ticker.strip():
            params["ticker"] = ticker.strip().upper()
        return api.request_json("GET", "/api/v1/ledger/income", params=params)

    @mcp.tool()
    def midas_daily_briefing() -> dict[str, object]:
        """Retorna o briefing diário mais recente da carteira gerado por IA.

        Returns:
            ``has_briefing`` e os campos ``ref_date``, ``summary_md``,
            ``highlights``, ``provider``, ``model`` e ``sent_telegram``.
        """
        return api.request_json("GET", "/api/v1/portfolio/briefing")

    return mcp


def main() -> None:
    """Inicia o servidor MCP do Midas em modo ``stdio``."""
    server = build_mcp_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
