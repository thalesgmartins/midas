# Midas — Copiloto Pessoal de Carteira

Ferramenta web de uso pessoal para consolidar a carteira de investimentos, acompanhar rentabilidade real estilo Ward (XIRR, TWR e proventos), avaliar ativos por múltiplos métodos, filtrar oportunidades da B3 e apoiar decisões de aporte com regras explícitas e auditáveis.

## Funcionalidades

- **Central de Aporte (`/`):** central de decisão com faixa de sinais do dia (renda mensal, eventos CVM não lidos, patrimônio/equilíbrio), simulador rápido de aporte com atalhos (`R$ 200`, `R$ 400`, `R$ 800`, `R$ 1.500`), 3 cards de prioridade dinâmicos (HTMX OOB), plano de compra com **Memória de cálculo** estilo Ward, agrupamento canônico de ativos fora do aporte e botão **Registrar compras na carteira** (atualiza quantidades, preço médio, principal RF e grava a `Transaction` no ledger).
- **Segurança (`/login`):** autenticação exclusiva via **Google OAuth 2.0** com allowlist de e-mail (`ALLOWED_EMAILS`), cookie assinado `HttpOnly` e proteção CSRF (`state`), ativada automaticamente ao configurar `GOOGLE_CLIENT_ID` e `GOOGLE_CLIENT_SECRET` no `.env`.
- **Minha Carteira (`/estatisticas`):** 4 KPIs (patrimônio total, custo vs. mercado, aderência às metas e ativos monitorados), mapa de alocação vs. meta/banda, diversificação por segmento e tabela completa responsiva com edição inline (segmento, peso, preço teto manual e status *Em revisão*).
- **Evolução & Proventos (`/evolucao`):** painel auditável alimentado pelo ledger imutável (`Transaction`, `IncomeEvent`, `PortfolioSnapshot`): lucro total sem dupla contagem, TIR/XIRR real, curva de cotas base 100 (TWR), crescimento mensal de proventos, ranking de pagadores, benchmarks (`CDI`, `IPCA`, `IBOV`, `IFIX`) e extrato filtrável.
- **Risco & Cenários (`/risco`):** volatilidade anualizada + ganho de diversificação, drawdown máximo histórico (2 anos), VaR 30 dias (95%), Beta vs. Ibovespa, Sharpe e Sortino com **CDI real (BCB SGS 12)**, cone de cenários (bootstrap 30d/90d/12m), matriz de correlação e projeção interativa de metas.
- **Valuation & Renda (`/valuation`):** preço teto multi-método com **Memória de cálculo** por ativo (**Graham**, **Bazin/Barsi 6%**, **Peter Lynch / PEGY** e ajuste *asset-light* para ações; **P/VP = 1** e **Yield alvo por subclasse — Tijolo 10% / Papel 12,5%** para FIIs), consenso (mediana) integrado ao motor de aporte, DY, Yield on Cost e renda mensal estimada.
- **Screener & Watchlist (`/screener`):** catálogo líquido da B3 (`brapi.dev` + universo curado BESST), pontuação objetiva (`0–100`), **filtros anti-armadilha de valor** para ações e FIIs integrados ao motor de aporte, cobertura BESST e Watchlist pessoal.
- **Eventos CVM & FIIs (`/eventos`):** monitor oficial da **CVM (IPE)** para ações e do **Fundos.NET (B3)** para FIIs, com links diretos para os PDFs oficiais, controle de lidos, alertas opcionais via Telegram e resumo opcional por IA (Gemini).
- **Metas (`/metas`) & Importação/Open Finance (`/importar`):** metas por classe com banda **Fixa (`± p.p.`)** ou **Metade / Dobro (`½×` a `2×`)**, importação de **Posição B3 (`.xlsx`)** e **CSV (Investidor10)**, e sincronização automática via **Pluggy / Open Finance** (widget Connect + webhook HMAC-SHA256 + reconciliação de ledger).
- **API JSON v1 (`/api/v1/*`) & Servidor MCP (`midas-mcp`):** contrato somente leitura protegido por Bearer token fail-closed e adaptador MCP `stdio` fino (`app/mcp_server.py`) consumido pelo `midas-copilot`.
- **Atualizações assíncronas e agendadas:** coleta paralela em background com progresso em tempo real via polling HTMX (`GET /jobs/{nome}`), atualização CETIP de Renda Fixa via BCB SGS 12 e agendador automático no startup (cotações a cada 15 min no pregão da B3; fundamentos, Screener, CVM, histórico/benchmarks e sync Pluggy após o fechamento).

## Stack

- **Backend:** Python 3.11+, FastAPI, Jinja2, SQLModel, Alembic, `orjson`, `polars`, `httpx`, `openpyxl`
- **Frontend:** estética **Precision Chiaroscuro** (Dark editorial minimalista) — Tailwind CSS compilado, `midas.css`, Material Design Icons e HTMX
- **Dados:** `brapi.dev` (opcional com `BRAPI_TOKEN` + fail-fast) e `yfinance` (cotações, histórico 2a, IFIX/XFIX11, fundamentos e dividendos), **BCB SGS** (Série 12 CDI e Série 433 IPCA), **Pluggy Open Finance**, **CVM Dados Abertos (IPE)** e **B3 Fundos.NET**
- **Integração IA:** Servidor MCP (`mcp>=2.0`, comando `midas-mcp` / `python -m app.mcp_server`)
- **Banco de dados:** SQLite em modo WAL (`data/midas.db`), configurável via `DATABASE_URL`
- **Qualidade & CI:** Ruff, Mypy (`--strict`), Pytest, pre-commit, GitHub Actions (CI, GHCR multi-arch `amd64/arm64` e Release Please)

## Como executar

### Local (Python)
```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev,mcp]"

# Carrega data/carteira.csv (ou data/carteira_exemplo.csv se não existir)
.venv/bin/python -m app.cli seed

# Sobe a aplicação em http://127.0.0.1:8000
.venv/bin/uvicorn app.main:app --reload
```

### Docker Compose (desenvolvimento local com hot-reload)
```bash
cp .env.example .env
cp docker-compose.yml.example docker-compose.yml
cp docker-compose.override.yml.example docker-compose.override.yml
docker compose up --build
```

### Qualidade e testes
```bash
.venv/bin/pytest -q
.venv/bin/mypy --strict app
.venv/bin/ruff check .
.venv/bin/ruff format --check .
```

## Estrutura do repositório

```text
app/
├── api/          # Rotas web HTML/HTMX (web.py), OAuth (auth.py), Pluggy (pluggy.py) e API JSON v1 (v1.py)
├── core/         # Configurações (.env) e autenticação (Google OAuth + Bearer token)
├── database/     # Modelos SQLModel (9 tabelas) e sessão SQLite WAL / migrações
├── services/     # Motores puros (rebalance, valuation, metrics, ledger) e serviços (portfolio, performance, analytics, benchmarks, quotes, pluggy, pluggy_sync, screener, events, jobs, scheduler)
├── web/          # Templates Jinja2 e estáticos locais (Tailwind, midas.css, MDI, HTMX)
├── cli.py        # Comandos CLI (seed)
├── mcp_server.py # Servidor MCP fino (stdio) sobre /api/v1/* (script midas-mcp)
└── main.py       # Entrypoint FastAPI + lifespan (alembic upgrade + agendador)
alembic/          # Migrações de banco (0001 a 0009)
data/             # Carteira local (ignorado no git, exceto carteira_exemplo.csv)
docs/             # ADRs, padrões arquiteturais e contrato /api/v1/*
tests/            # Testes unitários e de integração
```

## Roadmap

- **Fase 1 (concluída):** Carteira, importação CSV, metas com banda (`± p.p.` e `metade/dobro`), edição inline, simulador de aporte, cotações e interface Dark Mode local.
- **Fase 2 (concluída):** Valuation multi-método (Graham, Bazin, Lynch/PEGY, FIIs por subclasse), dividendos/YoC, Screener B3 com filtros anti-value-trap, Watchlist, jobs em background e agendador automático.
- **Fase 3 (concluída):** Monitor de fatos relevantes (CVM IPE para ações + B3 Fundos.NET para FIIs) com links oficiais, controle de lidos, alertas opcionais no Telegram e resumo opcional por IA (Gemini).
- **Fase 4 (concluída):** Estatística e risco (volatilidade, drawdown, VaR, Beta vs. IBOV, matriz de correlação, cone de cenários bootstrap e projeção de metas).
- **Fase 5 (concluída — v0.6 a v0.12+):** Google OAuth 2.0, importador B3 `.xlsx`, API JSON v1 + servidor MCP (`midas-mcp`), integração Open Finance (Pluggy), ledger imutável com performance estilo Ward (`/evolucao`), Renda Fixa CETIP + benchmarks BCB SGS (CDI/IPCA/IBOV/IFIX) e estética **Precision Chiaroscuro**.
