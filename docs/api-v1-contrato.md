# Contrato da API v1 (`/api/v1/*`) e Tools MCP

Este documento especifica o contrato oficial **somente leitura** do Midas v1,
consumido pelo servidor MCP (`app/mcp_server.py` / `midas-mcp`) e pelo `midas-copilot`.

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
  - `422`: parâmetro inválido (ex.: `amount <= 0`, `days <= 0`, `rf` fora de `[0, 1]` ou sem `item_id` Pluggy).
  - `502`: erro retornado pela API externa da Pluggy (`/api/v1/pluggy/item` e `/api/v1/pluggy/investments`).
  - `503`: integração Pluggy não configurada no servidor (`PLUGGY_CLIENT_ID` / `PLUGGY_CLIENT_SECRET` ausentes).

## 2. Envelope Padrão

Toda resposta bem-sucedida inclui um objeto `metadata` para rastreabilidade
(memória de cálculo estilo Ward):

```json
{
  "metadata": {
    "source": "midas-api-v1",
    "version": "0.12.0",
    "generated_at_utc": "2026-12-06T16:00:00+00:00"
  }
}
```

## 3. Endpoints v1 (Somente Leitura)

| Endpoint | Método | Parâmetros | Tool MCP correspondente | Resumo do Retorno |
| :--- | :---: | :--- | :--- | :--- |
| `/api/v1/health` | `GET` | — | `midas_health` | Status da API, versão, total de ativos e datas da última cotação/fundamentos. |
| `/api/v1/portfolio/snapshot` | `GET` | — | `midas_portfolio_snapshot` | Resumo consolidado, classes hierárquicas (`parent_class_name`, `effective_target_pct`, `hierarchy_path`), posições com `asset_type`, `parent_class_name`, metadados RF + `rf_audit`, `provenance`, `valuation.audit`, segmentos e `concentration_alerts`. |
| `/api/v1/contributions/simulate` | `POST` | JSON `{"amount": float}` (`> 0`) | `midas_simulate_contribution` | Plano determinístico de aporte (flat ou hierárquico): compras sugeridas (`hierarchy_path`), justificativas, excluídos e valuation. |
| `/api/v1/assets/{ticker}` | `GET` | Path `ticker` | `midas_asset_dossier` | Dossiê completo: posição (`asset_type`), fundamentos, valuation multi-método (com `audit`), watchlist/screener e últimos 15 eventos CVM/FNet. |
| `/api/v1/portfolio/risk` | `GET` | Query `rf` opcional (`None` usa `^CDI` real do BCB SGS 12; explícito respeita escalar `[0, 1]`) | `midas_portfolio_risk` | Relatório estatístico (`sharpe_attribution`, `sharpe_regularization_scenarios`, `pulverization_alerts`), `provenance`, auditorias estilo Ward e `benchmarks`. |
| `/api/v1/events` | `GET` | Query `days=30`, `unread_only=false`, `ticker=None` | `midas_market_events` | Eventos oficiais CVM (IPE) e B3 Fundos.NET filtrados e ordenados do mais recente ao mais antigo. |
| `/api/v1/screener` | `GET` | Query `classe=todos`, `escopo=todos`, `segmento=""` | `midas_screener` | Candidatos avaliados do Screener B3, score, flags anti-value-trap (ações e FIIs), Watchlist e cobertura BESST. |
| `/api/v1/pluggy/status` | `GET` | — | `midas_pluggy_status` | Estado da integração Open Finance (Pluggy), `active_item_id` e último webhook recebido. |
| `/api/v1/pluggy/item` | `GET` | Query `item_id=None` | `midas_pluggy_item` | Diagnóstico completo do item na Pluggy (`status`, `executionStatus`, `connector`, `statusDetail`). |
| `/api/v1/pluggy/investments` | `GET` | Query `item_id=None`, `include_transactions=false`, `active_only=true` | `midas_pluggy_investments` | Investimentos (e opcionalmente transações paginadas) consultados ao vivo via Pluggy / Meu Pluggy. |
| `/api/v1/portfolio/performance` | `GET` | — | `midas_portfolio_performance` | Performance estilo Ward: XIRR real do ledger, `total_profit_brl` (`null` quando `has_ledger=false`), TWR por sistema de cotas, curva de cotas, proventos 12m, `closed_positions` (`summary` e `items[]`) e campos aditivos `risk_free_source` e `benchmarks`. |
| `/api/v1/ledger/transactions` | `GET` | Query `ticker=None`, `tx_type=None`, `source=None`, `offset=0`, `limit=100` | `midas_ledger_transactions` | Movimentações imutáveis do ledger (compras, vendas, aportes/resgates RF, aportes aplicados pelo motor e taxas B3). |
| `/api/v1/ledger/reconciliation` | `GET` | — | `midas_ledger_reconciliation` | Reconciliação entre custódia (`Asset`) e posição/PM fiscal calculados do ledger (RV tolerância `1e-4` qtd / `0.02` PM; RF `principal_cost` vs depósitos-resgates). |
| `/api/v1/ledger/income` | `GET` | Query `months=12`, `ticker=None` | `midas_ledger_income` | Proventos líquidos recebidos (mensal, por ticker, por tipo e eventos individuais). |
| `/api/v1/portfolio/briefing` | `GET` | — | `midas_daily_briefing` | Briefing diário da carteira gerado por IA (`summary_md`, `highlights`, `provider`, `model`, `ref_date`, `sent_telegram`). |

### Campos Aditivos em `/api/v1/portfolio/snapshot`, `/api/v1/portfolio/risk` e `/api/v1/portfolio/performance`

- `risk_free_source`: `"bcb_sgs_12_cdi"` (quando `^CDI` está disponível e `?rf` não foi forçado), `"manual_scalar"` (quando `?rf` foi passado na query) ou `"default_fallback_10.5pct"`.
- `benchmarks`: objeto com `CDI`, `IPCA`, `IBOV` e `IFIX`, cada um expondo `ticker`, `return_12m_pct`, `return_since_start_pct`, `last_date` e `points_count`.
- `snapshot.classes[].positions[]`: expõe `asset_type`, `parent_class_name`, metadados RF (`principal_cost`, `rf_indexer`, `rf_rate_pct`, `rf_start_date`), `rf_audit` (auditoria bruto vs líquido IOF/IR RFB quando `divisible=true`), `provenance` (`pm_source`, `price_source`, `price_updated_at`, `ledger_reconciled`, `realized_pnl_brl`) e `valuation.audit` (`bazin_div_source`, `bazin_div_brl`, `graham_excluded_reason`, `methods_used`); `classes[]` inclui `parent_class_name`, `effective_target_pct`, `hierarchy_path` e `is_leaf`; nível raiz inclui `concentration_alerts`.
- `risk.provenance`, `risk.ward_style_audits` & diagnóstico de Sharpe/pulverização: `provenance` detalha `window_start`, `window_end`, `excluded_tickers`, `shrinkage_applied`, `var_horizon_trading_days`, `bootstrap_simulations`, `bootstrap_seed`; `ward_style_audits` inclui `var_95_30d`, `portfolio_vol`, `portfolio_beta` e `risk_parity_rc`; nível raiz (e `risk_report`) expõe `sharpe_attribution`, `sharpe_regularization_scenarios` e `pulverization_alerts`.
- `performance.closed_positions`: objeto `{"summary": {...}, "items": [...]}` com posições totalmente encerradas apuradas do ledger (custo das vendas, valor vendido, resultado líquido, proventos, retorno total em R$ e %, PM compra/venda, dias posicionados e ciclo aberto/fechado ordenado por `closed_at` decrescente).

### Rotas Auxiliares Pluggy (fora de `/api/v1`)
- `POST /api/webhooks/pluggy` — receptor público de eventos da Pluggy (valida `X-Pluggy-Signature` HMAC-SHA256 ou `Authorization: Bearer <PLUGGY_WEBHOOK_SECRET>` quando definido, aceita modo onboarding se sem secret mas credenciais ativas, valida `clientId`, dispara `pluggy_sync` em `item/created`/`item/updated` e responde `200 {"received": true, "sync_triggered": bool}` em `< 5s`).
- `POST /api/pluggy/connect-token` — protegido pela sessão web; gera `accessToken` para o Pluggy Connect Widget em `/importar`.
- `POST /api/pluggy/item` — protegido pela sessão web; registra o `itemId` retornado pelo widget em memória.

## 4. Execução do Servidor MCP (`stdio`)

Instale o extra `mcp` na máquina cliente (onde roda seu agente de IA):

```bash
.venv/bin/pip install -e ".[mcp]"
```

Configure as variáveis de ambiente apontando para o host Linux do Midas:

```bash
export MIDAS_API_URL="https://midas.seu-host.local"
export MIDAS_API_TOKEN="seu-token-secreto"
export MIDAS_API_TIMEOUT="20.0" # opcional (segundos, padrão 20.0)
```

Execute via console script `midas-mcp` (ou `python -m app.mcp_server`) ou registre na configuração MCP do cliente:

```json
{
  "mcpServers": {
    "midas": {
      "command": "/caminho/para/midas/.venv/bin/midas-mcp",
      "env": {
        "MIDAS_API_URL": "https://midas.seu-host.local",
        "MIDAS_API_TOKEN": "seu-token-secreto",
        "MIDAS_API_TIMEOUT": "20.0"
      }
    }
  }
}
```
