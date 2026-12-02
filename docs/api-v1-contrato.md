# Contrato da API v1 (`/api/v1/*`) e Tools MCP

Este documento especifica o contrato oficial **somente leitura** do Midas v1,
consumido pelo servidor MCP (`app/mcp_server.py`) e pelo `midas-copilot`.

## 1. Autenticação e Erros

- **Header:** `Authorization: Bearer <MIDAS_API_TOKEN>`
- **Comportamento de segurança (fail-closed):**
  - Se `MIDAS_API_TOKEN` estiver definido no `.env`, todas as rotas `/api/v1/*`
    exigem o token exato (`hmac.compare_digest`).
  - Se `MIDAS_API_TOKEN` estiver vazio e o Google OAuth estiver ativo
    (`is_auth_enabled() is True`), todas as rotas `/api/v1/*` retornam `401`.
  - Apenas em desenvolvimento local sem OAuth e sem `MIDAS_API_TOKEN` a API
    responde sem cabeçalho `Authorization`.
- **Formato de erro JSON:**
  ```json
  { "detail": "Mensagem descritiva do erro." }
  ```
  - `401`: token ausente, inválido ou API bloqueada sem token configurado.
  - `404`: recurso não encontrado (quando aplicável).
  - `422`: parâmetro inválido (ex.: `amount <= 0`, `days <= 0`, `rf` não finito).

## 2. Envelope Padrão

Toda resposta bem-sucedida inclui um objeto `metadata` para rastreabilidade
(memória de cálculo estilo Ward):

```json
{
  "metadata": {
    "source": "midas-api-v1",
    "version": "0.8.0",
    "generated_at_utc": "2026-12-01T21:00:00+00:00"
  }
}
```

## 3. Endpoints v1 (Somente Leitura)

| Endpoint | Método | Parâmetros | Tool MCP correspondente | Resumo do Retorno |
| :--- | :---: | :--- | :--- | :--- |
| `/api/v1/health` | `GET` | — | `midas_health` | Status da API, versão, total de ativos e datas da última cotação/fundamentos. |
| `/api/v1/portfolio/snapshot` | `GET` | — | `midas_portfolio_snapshot` | Resumo consolidado, classes (meta/banda/estado), posições com valuation e segmentos. |
| `/api/v1/contributions/simulate` | `POST` | JSON `{"amount": float}` (`> 0`) | `midas_simulate_contribution` | Plano determinístico de aporte: compras sugeridas, justificativas, excluídos e valuation. |
| `/api/v1/assets/{ticker}` | `GET` | Path `ticker` | `midas_asset_dossier` | Dossiê completo: posição, fundamentos, valuation multi-método, watchlist/screener e últimos 15 eventos CVM/FNet. |
| `/api/v1/portfolio/risk` | `GET` | Query `rf` (default `0.105`) | `midas_portfolio_risk` | Relatório estatístico (`analytics.build_risk_report`) + auditorias estilo Ward (`Sharpe`, `Sortino`, `TWR proxy RV`, `MaxDrawdown`). |
| `/api/v1/events` | `GET` | Query `days=30`, `unread_only=false`, `ticker=None` | `midas_market_events` | Eventos oficiais CVM (IPE) e B3 Fundos.NET filtrados e ordenados do mais recente ao mais antigo. |
| `/api/v1/screener` | `GET` | Query `classe=todos`, `escopo=todos`, `segmento=""` | `midas_screener` | Candidatos avaliados do Screener B3, score, flags anti-value-trap, Watchlist e cobertura BESST. |
| `/api/v1/pluggy/status` | `GET` | — | `midas_pluggy_status` | Estado da integração Open Finance (Pluggy), `active_item_id` e último webhook recebido. |
| `/api/v1/pluggy/item` | `GET` | Query `item_id=None` | `midas_pluggy_item` | Diagnóstico completo do item na Pluggy (`status`, `executionStatus`, `connector`, `statusDetail`). |
| `/api/v1/pluggy/investments` | `GET` | Query `item_id=None`, `include_transactions=false`, `active_only=true` | `midas_pluggy_investments` | Investimentos (e opcionalmente transações) consultados ao vivo via Pluggy / Meu Pluggy. |
| `/api/v1/portfolio/performance` | `GET` | — | `midas_portfolio_performance` | Performance estilo Ward: XIRR real do ledger, TWR por sistema de cotas, curva de cotas e proventos 12m. |
| `/api/v1/ledger/transactions` | `GET` | Query `ticker=None`, `limit=100` | `midas_ledger_transactions` | Movimentações imutáveis do ledger (compras, vendas, aportes/resgates RF e taxas B3). |
| `/api/v1/ledger/income` | `GET` | Query `months=12`, `ticker=None` | `midas_ledger_income` | Proventos líquidos recebidos (mensal, por ticker, por tipo e eventos individuais). |

### Rotas Auxiliares Pluggy (fora de `/api/v1`)
- `POST /api/webhooks/pluggy` — receptor público de eventos da Pluggy (valida `X-Pluggy-Signature` HMAC-SHA256 ou `Authorization: Bearer <PLUGGY_WEBHOOK_SECRET>`, responde `200 {"received": true}` em `< 5s`).
- `POST /api/pluggy/connect-token` — protegido pela sessão web; gera `accessToken` para o Pluggy Connect Widget em `/importar`.
- `POST /api/pluggy/item` — protegido pela sessão web; registra o `itemId` retornado pelo widget em memória.

## 4. Execução do Servidor MCP (`stdio`)

Instale o extra `mcp` na máquina cliente (onde roda seu agente de IA):

```bash
uv pip install -e ".[mcp]"
```

Configure as variáveis de ambiente apontando para o host Linux do Midas:

```bash
export MIDAS_API_URL="https://midas.seu-host.local"
export MIDAS_API_TOKEN="seu-token-secreto"
```

Execute via CLI ou registre na configuração MCP do cliente:

```json
{
  "mcpServers": {
    "midas": {
      "command": "/caminho/para/midas/.venv/bin/python",
      "args": ["-m", "app.mcp_server"],
      "env": {
        "MIDAS_API_URL": "https://midas.seu-host.local",
        "MIDAS_API_TOKEN": "seu-token-secreto"
      }
    }
  }
}
```
