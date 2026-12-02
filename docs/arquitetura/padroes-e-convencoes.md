# Padrões e Convenções Arquiteturais — Midas

Este documento consolida os padrões de projeto do **Midas**, complementando as
regras de qualidade Python em [`GEMINI.md`](../../GEMINI.md).

## 1. Premissas do Produto

- **Uso estritamente pessoal (1 usuário):** simplicidade operacional vence
  infraestrutura pesada. O sistema roda em container único (`replicas: 1`) em
  host Linux (ARM64/AMD64) com SQLite local.
- **Fonte única da verdade numérica:** todo cálculo determinístico de carteira,
  valuation, rebalanceamento, risco e performance vive em `app/services/`.
  Clientes externos (como o `midas-copilot`) consomem esses resultados via API
  JSON / MCP e nunca reimplementam regras de cálculo em paralelo.
- **Auditabilidade (estilo Ward):** métricas financeiras relevantes (Sharpe,
  Sortino, TWR, XIRR, Drawdown) carregam fórmula, insumos e notas em
  `MetricAudit` (`app/services/metrics.py`).

## 2. Separação de Camadas

```text
app/
├── main.py          # App FastAPI, lifespan (migrations + scheduler), middleware auth
├── core/            # Configurações (.env) e autenticação (Google OAuth + Bearer token)
├── database/        # Modelos SQLModel e sessão/engine/migrations Alembic
├── services/        # Regras de negócio (puros vs. orquestradores com Session)
├── api/
│   ├── auth.py      # Rotas de login Google OAuth (sessão web)
│   ├── web.py       # Rotas HTML e fragmentos HTMX (UI humana)
│   └── v1.py        # API JSON versionada (/api/v1/*) para MCP e automações
└── mcp_server.py    # Adaptador MCP (stdio) fino sobre /api/v1/* (zero acesso ao DB)
```

### Regra de Ouro em `app/services/`

1. **Motores puros (sem `SQLModel`, sem `Session`, sem rede):**
   - `rebalance.py` (alocação, bandas, plano de aporte)
   - `valuation.py` (Graham, Bazin, Lynch/PEG, P/VP e Yield de FIIs)
   - `metrics.py` (TWR, XIRR, Sharpe, Sortino, Drawdown com `MetricAudit`)
   - Devem operar apenas com dataclasses imutáveis e tipos primitivos.
2. **Serviços de persistência / orquestração (recebem `Session`):**
   - `portfolio.py`, `analytics.py`, `screener.py`, `events.py`, `importer.py`
   - Coordenam leitura/escrita no SQLite e delegam cálculos aos motores puros.
3. **Coleta externa e jobs assíncronos:**
   - `quotes.py`, `fundamentals.py`, `b3_catalog.py`, `jobs.py`, `scheduler.py`
   - Sempre com timeout explícito, validação de finitude (`math.isfinite`) e sem
     bloquear o event loop principal.

## 3. Convenções de Dados, Tempo e Serialização

- **Datas e fusos horários:**
  - Persistir e serializar timestamps em **UTC** (`datetime.now(UTC)` em ISO-8601).
  - Converter para `America/Sao_Paulo` (BRT) somente na camada de apresentação
    web (`_format_brt` em `app/api/web.py`).
- **JSON:** usar `orjson` nas respostas da API v1 e no cliente MCP.
- **Migrações:** toda alteração em `app/database/models.py` exige migração
  Alembic em `alembic/versions/` com upgrade/downgrade testáveis.

## 4. Segurança e Controle de Acesso

- **Web UI (`/`, `/estatisticas`, etc.):** protegida por Google OAuth 2.0 com
  allowlist (`ALLOWED_EMAILS`) e cookie `HttpOnly` assinado via HMAC-SHA256.
- **API JSON (`/api/v1/*`):** protegida por `Authorization: Bearer <MIDAS_API_TOKEN>`
  validado com `hmac.compare_digest`.
  - **Fail-closed:** se o OAuth web estiver ativado e `MIDAS_API_TOKEN` não
    estiver configurado, `/api/v1/*` rejeita todas as requisições com HTTP `401`
    JSON (nunca redireciona para `/login`).
  - Se `MIDAS_API_TOKEN` estiver configurado (mesmo com OAuth desligado), ele é
    exigido em todas as chamadas `/api/v1/*`.

## 5. Contrato com o `midas-copilot`

- O `midas-copilot` não acessa `data/midas.db` diretamente nem importa módulos
  internos do `midas` via `sys.path`.
- Toda integração passa pelo contrato documentado em
  [`docs/api-v1-contrato.md`](../api-v1-contrato.md) e exposto pelo servidor
  MCP em `app/mcp_server.py`.
- Mudanças que quebrem campos existentes em `/api/v1/*` exigem atualização de
  contrato e, se necessário, novo prefixo de versão (`/api/v2/*`).
