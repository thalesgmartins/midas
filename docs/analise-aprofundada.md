# Análise Aprofundada — Midas (`consolidador`) v0.6.0

> **Snapshot Auditado:** Repositório `/home/thales/projetos/pessoal/consolidador_mvp`, tag `v0.6.0`, commit `HEAD` `e1d20d195fb2f7d8e01e2b9cff1d5e05b163eb6a` (`e1d20d1`), árvore de trabalho limpa no início da auditoria.

---

## 1. Resumo Executivo & Contexto do Projeto

O **Midas** (`consolidador`, pacote `midas` `v0.6.0` em `pyproject.toml:6-7`) é um **copiloto pessoal na tomada de decisão para investimentos** focado em carteira individual na B3 e renda fixa. Em vez de atuar apenas como consolidador passivo de extratos, o sistema combina regras de alocação por classe de ativo com bandas de tolerância, motor de recomendação de aportes por minimização quadrática de déficits, valuation multi-método (Graham, Bazin, Lynch/PEG e P/VP + Yield para FIIs), análise estatística de risco (volatilidade, drawdown, VaR histórico via bootstrap, Beta contra `^BVSP` e correlação), Screener/Watchlist de ativos líquidos da B3 e monitor de documentos oficiais da CVM (IPE) e B3 Fundos.NET.

Na linha de base auditada (`e1d20d1`), o projeto apresenta uma arquitetura enxuta e funcional para uso local ou em instância pessoal única, com os checks padrão passando:

| Verificação de Linha de Base | Comando Executado | Resultado | Observação |
|---|---|---|---|
| Suíte de testes automatizados | `.venv/bin/pytest -q -p no:cacheprovider` | `27 passed, 1 warning` (`1.56s`) | Cobertura concentrada em `rebalance`, `valuation`, `events`, `screener` e fluxo básico web; lacunas críticas em `portfolio`, `importer`, `quotes`, `analytics` e validação de entrada |
| Lint padrão (`pyproject.toml`) | `.venv/bin/ruff check --no-cache .` | `All checks passed!` | Configurado com `line-length = 100` e conjunto reduzido (`E, F, W, I, UP, B, SIM`) |
| Formatação padrão | `.venv/bin/ruff format --no-cache --check .` | `51 files already formatted` (`51` arquivos no snapshot `e1d20d1`; `52` após inclusão do relatório em `docs/`) | Alinhado a 100 colunas, divergindo do limite de 88 colunas de `GEMINI.md` |
| Checagem de tipos padrão | `.venv/bin/mypy --cache-dir=/dev/null app` | `Success: no issues found in 25 source files` | Modo não estrito; falha sob `--strict` em `app/database/session.py:11,24` |

Apesar da base sólida de produto, a auditoria aprofundada identificou **lacunas sistêmicas nos cinco eixos de evolução (`R1`–`R5`)**:

1. **Confiabilidade dos cálculos e fluidez do copiloto (`R2`):** 21 defeitos verificados (`C1`–`C21`), incluindo `ZeroDivisionError` fatal em `portfolio.py:155` com classe de valor zero, classificação invertida de divisibilidade quando `Quant. == 0` em `importer.py:105`, distorção de até 6 anos parciais na média de dividendos de 5 anos em `fundamentals.py:55-73`, absorção silenciosa de renda variável sem histórico em 10,5% de renda fixa em `analytics.py:274-280`, descarte de ações com `payout >= 1.0` em `valuation.py:86`, possibilidade de compra em ativo `weight=0` ou acima de `price_ceiling == 0.0` em `rebalance.py`, ausência de snapshot entre `/aporte/simular` e `/aporte/aplicar`, e parsing numérico frágil causando HTTP 500 em rotas web.
2. **UI/UX, menus dropdown e identidade visual (`R3`):** Todos os 8 elementos `<select>` do sistema renderizam com aparência nativa padrão do Chrome sobre o tema escuro por ausência de `@tailwindcss/forms`, `color-scheme: dark` e `appearance-none`; falta uma marca SVG exclusiva do Midas (usando ícone genérico `mdi-finance` em `base.html:17` e `login.html:60`), as iniciais `"TM"` estão fixas no cabeçalho, o menu lateral mobile não possui backdrop, `/metas` e `/importar` omitem `_base_context`, e o `HX-Refresh: true` em `/jobs/{job_name}` apaga alertas de conclusão e falhas parciais.
3. **Integração com a B3 e resiliência de dados (`R4`):** A sincronização de cotações (`app/services/quotes.py`) depende exclusivamente de `yfinance` sem timeout nem fallback, possui bug de extração `Series`/`DataFrame` em carteira de ativo único ou coluna ausente, e não valida preços finitos `> 0`; o monitor CVM/FNet depende de dicionários estáticos reduzidos (26 ações e 16 FIIs) e falha na virada de janeiro; e o agendador não considera feriados da B3 nem agenda o histórico de 2 anos.
4. **Conformidade com `GEMINI.md` (`R5`):** Regras estritas revelam 111 violações no Ruff em `app/` (104 linhas > 88 colunas, 5 `__init__.py` sem docstring, `BLE001`, `ANN202`) e 44 em `tests/`, 2 erros no `mypy --strict`, `106` símbolos públicos (`75` funções/métodos e `31` classes) sem seções `Args:`/`Returns:`/`Raises:`, uso de `json` e `pandas` em vez de `orjson` e `polars`, ausência de `uv`, dependências não declaradas (`numpy`, `pandas`) ou só em `dev` (`httpx`), função `update_asset` com 6 parâmetros, uso pontual de `.format()` em `app/services/events.py`, e exposição de segredo/e-mail padrão em `app/core/config.py` além de chave da API Gemini na query string em `app/services/events.py:247`.

---

## 2. Análise de Arquitetura & Dependências entre Módulos

### 2.1 Pontos de Entrada e Controle de Acesso

A aplicação possui dois pontos de entrada formais definidos no código:

- **Servidor Web FastAPI (`app/main.py:23-69`):** Instancia `app = FastAPI(title="Midas", lifespan=lifespan)` (`app/main.py:41`). Durante o `lifespan` (`app/main.py:24-38`), quando `config.TESTING` é verdadeiro (`TESTING=1`), executa `create_all()` diretamente; em execução normal, aplica `run_migrations()` (`alembic upgrade head`) e inicia a corrotina de fundo `scheduler_loop()`, cancelando-a no encerramento. O middleware HTTP `require_google_session` (`app/main.py:44-60`) protege todas as rotas fora de `PUBLIC_PREFIXES = ("/login", "/auth/", "/logout", "/static/")` (`app/main.py:20`) quando o OAuth está habilitado (`config.is_auth_enabled()`), devolvendo HTTP `401` com `HX-Redirect: /login` para chamadas HTMX ou `303` para navegação padrão.
- **CLI de Carga Inicial (`app/cli.py:20-53`):** Expõe `python -m app.cli seed [arquivo.csv]` (`main()`, linhas `37-50`), executando `run_migrations()` e `import_portfolio_csv(session, ...)` a partir de `DATA_DIR / "carteira.csv"` ou `DATA_DIR / "carteira_exemplo.csv"`.

### 2.2 Grafo de Dependências entre Módulos

O fluxo de dependências segue uma separação em quatro camadas (API/Web, Núcleo/Configuração, Serviços de Domínio e Persistência):

```text
app/main.py
 ├── app/core/config.py                (env, caminhos, OAuth, Telegram, Gemini)
 ├── app/core/auth.py                  (cookies HMAC-SHA256, OAuth2 Google via urllib) ──> core/config
 ├── app/database/session.py           (_build_engine, create_all, run_migrations, get_session) ──> core/config
 ├── app/api/auth.py                   (/login, /auth/google*, /logout) ──> core/{auth,config}
 ├── app/api/web.py                    (rotas HTML e fragmentos HTMX)
 │    ├── database/{models,session}
 │    ├── services/portfolio.py        ──> database/models, services/{rebalance,valuation}
 │    ├── services/rebalance.py        (motor puro de aporte; sem SQLModel)
 │    ├── services/valuation.py        (motor puro de valuation; sem SQLModel)
 │    ├── services/importer.py         ──> database/models
 │    ├── services/analytics.py        ──> database/models (+ numpy, pandas)
 │    ├── services/events.py           ──> core/config, database/models
 │    ├── services/screener.py         ──> database/models, services/{b3_catalog,fundamentals,valuation}
 │    ├── services/jobs.py             ──> database/session (engine)
 │    └── services/scheduler.py        ──> services/{analytics,events,fundamentals,jobs,quotes,screener}
 └── app/services/scheduler.py         (task asyncio iniciada no lifespan)
      └── services/quotes.py           ──> database/models (+ yfinance)

app/cli.py ──> core/config, database/session, services/importer
```

Um ponto arquitetural positivo é que os módulos `app/services/rebalance.py`, `app/services/valuation.py` e `app/services/b3_catalog.py` não têm acoplamento com `SQLModel`, operando apenas com dataclasses e tipos primitivos, o que favorece testes unitários determinísticos. Em contrapartida, `app/services/analytics.py:8-9` importa diretamente `numpy` e `pandas` — bibliotecas presentes apenas de forma transitiva via `yfinance` e ausentes das dependências declaradas em `pyproject.toml:12-21`.

### 2.3 Esquema de Dados (`SQLModel` + SQLite + Alembic)

A persistência é regida por `app/database/session.py:11-45` e `app/database/models.py:12-162`, conforme registrado no [ADR 001](arquitetura/adrs/001-sqlite-uso-pessoal.md):

- **Configuração do Engine (`app/database/session.py:11-21`):** `_build_engine()` configura SQLite com `check_same_thread=False`, `StaticPool` para bancos em memória (`:memory:`) e criação automática de `DATA_DIR` em arquivo local.
- **Cadeia de 7 Migrações Alembic (`alembic/versions/`):**
  1. `0001_initial_schema.py`: cria `assetclass` (índice único em `name`) e `asset` (índice único em `ticker`, FK para `assetclass.id`).
  2. `0002_add_band_mode.py`: adiciona `assetclass.band_mode` (`server_default="pp"`).
  3. `0003_add_fundamentals.py`: cria `assetfundamentals` (FK única para `asset.id`).
  4. `0004_add_watchlist.py`: cria `watchlistasset` (índice único em `ticker`).
  5. `0005_add_quality_guards.py`: adiciona filtros de qualidade em `watchlistasset` (`profit_margin`, `debt_to_equity`, `drawdown_52w`).
  6. `0006_add_price_history.py`: cria `pricepoint` com restrição única `uq_pricepoint_ticker_date` em `(ticker, ref_date)`.
  7. `0007_add_market_events.py`: cria `marketevent` (índice único em `protocol`, índices em `ticker` e `published_at`).
- **Entidades (`app/database/models.py`):** `AssetStatus` (`ativo`, `em_revisao`), `BandMode` (`pp`, `half_double`), `AssetClass`, `Asset` (com `@property value`, `cost` e `variation_pct`), `AssetFundamentals`, `WatchlistAsset`, `PricePoint` e `MarketEvent`.

### 2.4 Modelo de Jobs em Background, Agendador e Polling HTMX

Conforme o [ADR 002](arquitetura/adrs/002-jobs-background-e-agendador.md), rotinas demoradas de rede não bloqueiam o event loop nem as requisições HTTP:

- **Registro em Memória (`app/services/jobs.py:19-116`):** `_jobs: dict[str, JobState]` protegido por `_lock = threading.Lock()` (`jobs.py:39-40`). `trigger(name, fn, initial_message)` (`jobs.py:66-116`) evita execuções simultâneas do mesmo job (`status == "running"`), cria uma `threading.Thread` daemon com sessão própria do SQLite (`with Session(engine) as session:`) e captura `Exception` (`jobs.py:107`) convertendo em `status = "error"`.
- **Polling HTMX (`app/api/web.py:99-106` e `app/web/templates/partials/job_status.html:1-23`):** As rotas `POST /valuation/atualizar`, `POST /screener/atualizar`, `POST /risco/atualizar`, `POST /eventos/atualizar` e `POST /cotacoes/atualizar` devolvem `partials/job_status.html`. Enquanto `job.status == 'running'`, o fragmento consulta `GET /jobs/{job.name}` a cada `2s` (`hx-trigger="every 2s"`). Quando `state.status == "done"`, `job_status()` (`web.py:103`) envia `HX-Refresh: true`.
- **Agendador (`app/services/scheduler.py:18-114`):** `scheduler_loop()` aguarda 120s no startup e avalia a cada 60s: a cada 15 min durante `is_b3_trading_hours` (segunda a sexta, 10:00–18:30 BRT) dispara `"quotes"`; após 19:00 BRT em dias úteis, agenda 1 vez ao dia `"fundamentals"` (`>= 19:00`), `"screener"` (`>= 19:15`) e `"events"` (`>= 19:30`). O job `"risk"` (`run_risk_job`) não possui agendamento automático.

### 2.5 Arquitetura Frontend (Jinja2 + HTMX + Tailwind CSS)

A interface é composta por um layout mestre (`app/web/templates/base.html`) com barra lateral fixa (`#sidebar`), barra superior sticky e 10 páginas principais (`dashboard.html`, `estatisticas.html`, `valuation.html`, `screener.html`, `risco.html`, `eventos.html`, `aporte.html`, `metas.html`, `importar.html` e `login.html`), além de parciais HTMX em `app/web/templates/partials/` (`plan.html`, `priorities.html`, `goals_table.html`, `job_status.html`). Os ativos estáticos ficam em `app/web/static/` com CSS pré-compilado do Tailwind (`tailwind.min.css`), ícones `materialdesignicons.min.css`, biblioteca `htmx.min.js` e `images/favicon.svg`.

---

## 3. Auditoria Profunda de Confiabilidade dos Cálculos & Copiloto

A revisão linha a linha dos motores de cálculo e das rotas que os alimentam revelou **21 defeitos concretos (`C1`–`C21`)**, classificados abaixo por arquivo, símbolo e impacto direto na tomada de decisão do usuário.

### 3.1 Consolidação, Valuation e Aplicação de Aporte (`portfolio.py`, `fundamentals.py`, `valuation.py`)

| ID | Localização Exata | Símbolo | Defeito Verificado | Impacto no Copiloto de Decisão |
|---|---|---|---|---|
| `C1` | `app/services/portfolio.py:153-159` | `summary` | Calcula `val / sum(values.values()) * 100` sem verificar se `sum(values.values()) > 0`. | **`ZeroDivisionError` fatal em todas as telas principais** que chamam `_base_context()` (`app/api/web.py:48`) sempre que existir uma classe cujo valor de mercado total seja `0.0` (ex.: ativos recém-importados com preço ou quantidade zero). |
| `C2` | `app/services/portfolio.py:199-205` e `app/services/valuation.py:121-122` | `valuation_report`, `evaluate_asset` | Reconhecimento de classe usa apenas `lower.startswith("aç") / startswith("ac")` e `lower.startswith("fii")`. | Classes nomeadas como `"Fundo Imobiliário"`, `"Fundos Imobiliários"`, `"Stock"` ou `"BDR"` caem em `others` e ficam **sem nenhum preço teto** (nem Graham/Bazin/Lynch, nem P/VP/Yield de FII). |
| `C3` | `app/services/portfolio.py:293-294` | `apply_contribution_plan` | Ao aplicar compras com `buy.price > 0`, sobrescreve `asset.current_price = buy.price` sem atualizar `asset.price_updated_at`. | Gera divergência de metadados de atualização de cotação no cabeçalho e nos relatórios após registrar um aporte. |
| `C4` | `app/services/fundamentals.py:55-73` | `_dividend_metrics` | Define `cutoff_5y = now - timedelta(days=365 * 5)` (cobrindo até **6 anos-calendário**, com ano inicial e ano corrente incompletos) e agrega `by_year` apenas para anos com `val > 0`, dividindo por `len(by_year)`. | **Dupla distorção oposta:** (a) diluir proventos entre 6 anos-calendário (2 parciais) reduz artificialmente `div_avg_5y`; (b) ignorar anos sem proventos no denominador `len(by_year)` infla a média de empresas pagadoras irregulares. Como `_conservative_dividend` (`valuation.py:61-64`) usa `min(div_12m, div_avg_5y)`, o erro contamina diretamente o teto Bazin (`valuation.py:73-79`) e o teto de Yield dos FIIs (`valuation.py:143`). |
| `C5` | `app/services/fundamentals.py:136-154` | `fetch_many_snapshots` | Usa `except Exception:` (`:137`) e `pool.shutdown(wait=False, cancel_futures=True)` (`:154`) sem timeout individual por chamada `yf.Ticker`. | Viola `GEMINI.md` (`BLE001`) e permite que sockets HTTP travados no Yahoo Finance permaneçam presos em threads de background após o timeout do lote (90s). |
| `C6` | `app/services/valuation.py:86-93` | `_lynch_metrics` | Exige estritamente `0 <= payout < 1` (`:86`), retornando `(None, None, None)` se `payout >= 1.0`. | Empresas brasileiras maduras com distribuição pontual acima de 100% do lucro (reservas ou JCP) perdem integralmente o indicador de crescimento, PEG e preço justo de Lynch, mutilando a mediana de consenso. |

### 3.2 Análise de Risco, Correlação e Metas (`analytics.py`)

| ID | Localização Exata | Símbolo | Defeito Verificado | Impacto no Copiloto de Decisão |
|---|---|---|---|---|
| `C7` | `app/services/analytics.py:111-127` | `update_price_history` | `yf.download(...)` (`:111`) não possui `try/except` nem timeout; na linha `:121`, o fallback `closes[sym].dropna() if isinstance(closes, pd.DataFrame) else closes.dropna()` reutiliza a mesma `pd.Series` para todos os tickers em `symbol_map` caso `closes` seja uma `Series`. | Falhas de rede derrubam o job `"risk"`, e uma resposta em `Series` pode gravar o mesmo histórico de preços em múltiplos tickers distintos em `PricePoint`. |
| `C8` | `app/services/analytics.py:274-280` | `build_risk_report` | Calcula `weights = {a.ticker: a.value / total_value for a in available}` e `rf_weight = max(0.0, 1.0 - sum(weights.values()))` (`:274-275`). Ativos de renda variável com `< 20` pontos em `PricePoint` ficam fora de `available` (`:263-265`), logo **seu peso é somado a `rf_weight`**, recebendo retorno diário equivalente a 10,5% ao ano (`rf_daily`, `:276`) e volatilidade zero. | Ativos de renda variável recém-adicionados ou sem histórico **reduzem artificialmente a volatilidade da carteira**, distorcem o drawdown máximo e o VaR 95% de 30 dias, e simulam rentabilidade livre de risco inexistente. |
| `C9` | `app/services/analytics.py:278-280,285-286` | `build_risk_report` | Preenche retornos ausentes na série consolidada com `fillna(0.0)` (`:278`) para calcular `port_daily`, enquanto a volatilidade individual `AssetRisk.annual_vol_pct` (`:285-286`) descarta `NaN` com `.dropna()`. | Preencher dias sem negociação/IPOs recentes com retorno `0.0%` reduz artificialmente `portfolio_vol_pct` em comparação à `weighted_avg_vol_pct`, **inflando `diversification_benefit_pct`**. |
| `C10` | `app/services/analytics.py:270,294-298,316-323` | `build_risk_report` | Verifica `bench_var > 0` na série completa do `^BVSP` (`:270`), mas calcula o Beta dividindo por `float(aligned.iloc[:, 1].var())` sobre a interseção `inner` (`:298`, `:321`). | Se o `^BVSP` tiver variância zero apenas nas datas alinhadas com determinado ativo (ou com `port_daily`), ocorre **`ZeroDivisionError`** não tratado. |
| `C11` | `app/services/analytics.py:161-163` e `app/api/web.py:193-197` | `project_goals`, `risco_simular_metas` | `project_goals` silencia valores negativos com `max(..., 0.0)`; `risco_simular_metas` repassa `_parse_number(...)` sem validar `< 0` ou finitude (`math.isfinite`). | Aportes ou taxas negativas são convertidos silenciosamente em `0` sem aviso na interface, e strings `"nan"` ou `"inf"` propagam até `math.log`, gerando falha ou projeções inválidas. |

### 3.3 Motor de Aporte, Importador CSV, Cotações e Rotas Web (`rebalance.py`, `importer.py`, `quotes.py`, `web.py`)

| ID | Localização Exata | Símbolo | Defeito Verificado | Impacto no Copiloto de Decisão |
|---|---|---|---|---|
| `C12` | `app/services/rebalance.py:196` | `_exclusion_reason` | Testa `if asset.price_ceiling and asset.price > asset.price_ceiling:` por truthiness em vez de `is not None`. | Um teto explícito igual a `0.0` avalia como falso e é **ignorado**, permitindo que o algoritmo sugira compra acima do teto zero. |
| `C13` | `app/services/rebalance.py:225,262,329` | `plan_contribution` | Não valida `amount <= 0` nem valores não finitos. Com `amount < 0`, o laço `while cash > 0.009` não executa e o retorno traz `total_after < total_before` e `leftover` negativo. | Aportes zerados ou negativos produzem planos incoerentes com sobra negativa em caixa. |
| `C14` | `app/services/rebalance.py:252-279` | `plan_contribution` | Distribui `reports[a.class_name].target_value_after` proporcionalmente apenas entre `candidates` (`:252-255`) e não limita `deficit` (`:257`) ao déficit da classe (`reports[c].deficit_after`). | Quando há ativos congelados, com `weight = 0`, acima do preço teto ou já sobrealocados na mesma classe, o déficit dos candidatos restantes soma **mais do que o déficit da classe**, gerando compra excessiva naquela classe. |
| `C15` | `app/services/rebalance.py:296-316` | `plan_contribution` | Seleciona a reserva de caixa via `next((a for a in assets if a.divisible and not a.frozen), None)` sem checar `a.weight > 0` (nem elegibilidade da classe). | Mesmo que o usuário zere o peso da Renda Fixa (`weight = 0`) para interromper aportes nela, toda sobra de arredondamento de cotas é **direcionada para essa reserva**, e `reserve.ticker` ainda é removido da lista de excluídos (`:315`). |
| `C16` | `app/services/importer.py:87-95,103-105` | `import_portfolio_csv` | Define `asset.divisible = quantity == 0` (`:105`); não normaliza `class_name` (`"Acoes"`, `"FII"`, etc.); e `parse_brl` (`:54`) remove todos os pontos antes de trocar vírgula (`"10.50"` vira `1050.0`). | Qualquer ação ou FII importado com quantidade `0` (posição zerada ou recém-cadastrada) é marcado como `divisible = True` (Renda Fixa), sendo **excluído de cotações B3, fundamentos, histórico de risco e valuation**. |
| `C17` | `app/services/quotes.py:28-39` | `update_quotes` | `yf.download` (`:28`) sem `try/except`, timeout ou fallback; `closes = data["Close"]` (`:29`) quebra se vazio; linha `:34` (`closes[symbol].dropna() if symbol in closes else closes.dropna()`) retorna `DataFrame` (gerando `TypeError` em `float(...)`) se `symbol` faltar nas colunas, e repete a mesma `Series` para múltiplos ativos se `closes` for `Series`; linha `:35` não valida `math.isfinite(price) and price > 0`. | Quebra o job de cotações em carteira com 1 ativo, falha silenciosamente ou gera `TypeError` com ticker sem coluna, e pode gravar `0.0` ou `NaN` sobre `Asset.current_price` válido. |
| `C18` | `app/api/web.py:41-43` | `_parse_number` | Implementado apenas como `return parse_brl(raw) if "," in raw else float(raw)`. | (a) `"1.500"` (milhar pt-BR sem vírgula) é interpretado como `1.5`; (b) `"R$ 400"` sem vírgula lança `ValueError` (**HTTP 500**); (c) `""` ou texto inválido geram **HTTP 500**; (d) `"nan"` e `"inf"` são aceitos por `float()`. |
| `C19` | `app/api/web.py:260-281` e `app/web/templates/partials/plan.html:85-92` | `aporte_simular`, `aporte_aplicar` | `partials/plan.html:87` envia somente `<input type="hidden" name="valor" value="{{ plan.amount }}">`. `aporte_aplicar` (`web.py:275-276`) recalcula `plan_contribution` do zero contra o banco atual. | **Drift silencioso de execução:** se uma cotação de 15 min atualizar ou o usuário editar um ativo entre a simulação e o clique em *"Registrar compras na carteira"*, as quantidades/preços aplicados divergem do plano exibido na tela. Além disso, `valor <= 0` não é barrado com HTTP 422. |
| `C20` | `app/api/web.py:284-307` | `update_asset` | `AssetStatus(status)` (`:298`) e `_parse_number` (`:300,302`) disparam `ValueError` sem tratamento (**HTTP 500**); aceita `weight < 0` e `price_ceiling < 0`; função possui **6 parâmetros** (acima do limite de 5 de `GEMINI.md`). | Entradas inválidas derrubam o salvamento inline na tabela de carteira e valores negativos corrompem o balanceamento. |
| `C21` | `app/api/web.py:325-341` | `metas_save` | `BandMode(mode)` (`:338`) e `_parse_number` (`:334,336`) causam **HTTP 500** em entradas inválidas; aceita metas/bandas negativas; **não verifica nem alerta quando a soma de `target_pct != 100%`**. | Metas que não somam 100% distorcem `target_value_after` em todo o motor de rebalanceamento sem feedback ao usuário. |

### 3.4 Lacunas de Cobertura na Suíte `tests/`

Atualmente `tests/` contém 11 arquivos (`27` testes). A auditoria identificou lacunas críticas de cobertura justamente nos pontos onde residem os defeitos `C1`–`C21`:

- `app/services/portfolio.py`: **zero testes unitários** (nenhum teste para `summary` com classe zerada, `valuation_report` para variantes de classe ou `apply_contribution_plan`).
- `app/services/importer.py`: **zero testes unitários** (sem cobertura para `quantity == 0` em ações/FIIs, normalização de classes ou `parse_brl`).
- `app/services/quotes.py`: `tests/test_quotes.py` cobre apenas um caso feliz com `DataFrame` multi-coluna (`TAEE11.SA`); não testa `Series` de ativo único, coluna ausente, exceções de rede, preços `<= 0` ou `NaN`, nem fallback entre provedores.
- `app/services/fundamentals.py`: `tests/test_fundamentals.py` testa apenas dois proventos no mesmo ano; não testa a janela de 5 anos-calendário, anos com dividendo zero nem timeouts/falhas por worker.
- `app/services/rebalance.py`: faltam testes para aporte negativo/zero, reserva com `weight == 0`, `price_ceiling == 0.0` e teto de déficit por classe.
- `app/services/analytics.py`: faltam testes para exclusão de RV sem histórico da fatia RF, ausência de diluição `fillna(0.0)` na volatilidade, `aligned_var == 0` no `^BVSP` e entradas negativas em metas.
- `app/api/web.py`: faltam testes para casos de borda em `_parse_number`, retorno HTTP `422` em entradas inválidas, integridade do snapshot entre `/aporte/simular` e `/aporte/aplicar`, e preservação de mensagens após término de jobs.

---

## 4. Auditoria de UI/UX, Dropdowns & Identidade Visual

### 4.1 Causa Raiz dos Dropdowns com Aparência Nativa do Chrome

A verificação direta em `app/web/templates/` confirmou exatamente **8 elementos `<select>`** distribuídos em quatro telas, todos renderizados com a aparência padrão do sistema operacional/Chrome em vez da estética escura do Midas:

| # | Arquivo e Linha | Atributo `name` / `id` | Opções / Contexto | Comportamento de Formulário / HTMX |
|---|---|---|---|---|
| 1 | `app/web/templates/screener.html:69` | `name="classe"` | `todos` ("Todas"), `Ações`, `FIIs` | Dentro de `<form id="screener-filters" hx-get="/screener" hx-target="#screener-results" hx-select="#screener-results" hx-push-url="true" hx-trigger="change">` (`:64-65`), com `onchange` inline zerando `#filter-segmento`. |
| 2 | `app/web/templates/screener.html:79` | `name="escopo"` | `todos`, `qualidade`, `fora`, `watchlist`, `besst` | Dentro de `#screener-filters` (`hx-trigger="change"`). |
| 3 | `app/web/templates/screener.html:91` | `id="filter-segmento"` `name="segmento"` | `""` ("Todos") + `sc.segments` | Dentro de `#screener-filters` (`hx-trigger="change"`). |
| 4 | `app/web/templates/screener.html:111` | `name="class_name"` | `Ações`, `FIIs` | Formulário padrão `POST /screener/adicionar` (`:105`). |
| 5 | `app/web/templates/metas.html:27` | `name="mode_{{ c.id }}"` | `pp` ("Fixa (± p.p.)"), `half_double` ("Metade / Dobro (½× a 2×)") | Formulário padrão `POST /metas` (`:15`). |
| 6 | `app/web/templates/eventos.html:73` | `name="ticker"` | `""` ("Todos") + `ev.tickers` | Dentro de `<form hx-get="/eventos" hx-target="#eventos-feed" hx-select="#eventos-feed" hx-push-url="true" hx-trigger="change">` (`:68-69`). |
| 7 | `app/web/templates/eventos.html:84` | `name="categoria"` | `""` ("Todas"), `Fato Relevante`, `Relatório Gerencial`, `Aviso aos Acionistas`, `Comunicado ao Mercado` | Dentro do mesmo formulário HTMX de `/eventos` (`:68-69`). |
| 8 | `app/web/templates/estatisticas.html:172` | `name="status"` | `ativo` ("Ativo"), `em_revisao` ("Em revisão") | Disparo HTMX direto no `<select>`: `hx-post="/ativos/{{ a.id }}" hx-trigger="change"`. |

**Diagnóstico técnico da causa raiz:**

1. `tailwind.config.js:27` declara `plugins: []`, sem `@tailwindcss/forms`.
2. `app/web/static/css/input.css:1-17` define apenas diretivas Tailwind, `.htmx-indicator` e `.num`, sem `color-scheme: dark`, `appearance: none` nem estilização para `<select>`/`<option>`.
3. `app/web/static/css/tailwind.min.css` (`23.506` bytes, `tailwindcss v3.4.19`) contém apenas o Preflight padrão (`select{text-transform:none}`), sem classes `appearance-none` ou `color-scheme` em nenhum arquivo de `app/web/`.
4. Nenhum dos 8 `<select>` usa wrapper customizado nem `appearance-none`. Por isso, o Blink/Chrome desenha o chevron nativo e o popup claro/acinzentado do SO sobre a paleta escura do Midas (`#01161c` / `#062933` / `#092e3b`).
5. Observação operacional de build: o ambiente possui `node v20.20.2` e `npm 10.8.2`, mas não possui `package.json`, `node_modules/` nem CLI `tailwindcss` instalado; logo, qualquer componente customizado deve atualizar `tailwind.min.css` ou incluir uma folha CSS dedicada carregada em `base.html` e `login.html`.

### 4.2 Identidade Visual, Marca, Tipografia e Estrutura Chrome

A paleta definida em `tailwind.config.js:10-24` é consistente (`ink` `#021f27`, `deep` `#01161c`, `surface` `#062933`, `hero`/`evergreen` `#092e3b`, `marine` `#2174c4`, `sage` `#719a72`, `offwhite` `#f0f4f5`, `muted` `#94a8b0`), com fontes `Inter` e `JetBrains Mono` (classe `.num` com `tabular-nums`). Entretanto, há lacunas claras de identidade e acabamento:

- **Ausência de logo SVG exclusiva:** tanto a barra lateral em `app/web/templates/base.html:16-22` quanto o card de autenticação em `app/web/templates/login.html:59-67` exibem o ícone genérico `<i class="mdi mdi-finance text-sage ...">` dentro de uma caixa arredondada. O único SVG exclusivo existente é `app/web/static/images/favicon.svg:1-5` (seta ascendente simples em `#719a72` dentro de retângulo `#092e3b`).
- **Iniciais fixas no avatar (`base.html:112-115`):** o círculo de perfil exibe `"TM"` hardcoded para qualquer usuário autenticado ou local, ignorando `current_user.name` ou `current_user.email`.
- **Sidebar mobile sem backdrop (`base.html:14,84-87`):** o menu lateral alterna `-translate-x-full` apenas no botão de menu, sem camada de fundo clicável para fechar ao tocar fora em telas pequenas.
- **Fontes sem auto-hospedagem:** `base.html` e `login.html` carregam localmente apenas `materialdesignicons.min.css`, dependendo de `Inter` e `JetBrains Mono` instaladas no sistema operacional cliente.

### 4.3 Fricções de UX, Contexto Inconsistente e Fluxos HTMX

1. **Omissão de `_base_context` em `/metas` e `/importar` (`app/api/web.py:310-322,344-367`):** `metas_page`, `importar_page` e `importar` montam dicionários ad-hoc em vez de chamar `_base_context()` (`web.py:46-57`). Consequentemente, `unread_events`, `auth_enabled` e `current_user` faltam nessas telas, ocultando o contador de eventos não lidos (`base.html:29`), o botão de logout (`base.html:106`) e o tooltip do usuário (`base.html:113`).
2. **`HX-Refresh: true` destrutivo (`app/api/web.py:103,164,241,249,280,307`):** Quando `GET /jobs/{job_name}` detecta `state.status == "done"`, retorna `HX-Refresh: true` (`web.py:103`), forçando recarregamento completo da página e **apagando imediatamente `#quote-msg`, `#fund-msg`, `#sc-msg`, `#risk-msg` e `#ev-msg`**, inclusive avisos críticos como `"10 cotações atualizadas. Falharam: 2"`. O mesmo padrão em edições inline (`update_asset`, `screener_toggle_watchlist`, `eventos_toggle_lido`, `eventos_resumir`, `aporte_aplicar`) perde posição de rolagem e foco sem toast de confirmação.
3. **Rota `/aporte` órfã (`app/api/web.py:252-257` e `app/web/templates/aporte.html`):** Duplica o simulador já presente na página inicial (`dashboard.html:61-81`) sem constar no menu lateral (`base.html:26-41`).
4. **Filtro fixo de classes em `estatisticas.html:95`:** A expressão `{% for cname, segs in s.segments.items() if cname in ['Ações', 'FIIs'] %}` oculta silenciosamente segmentos de `ETFs`, `BDRs` ou classes personalizadas.
5. **Ausência de ação em lote em `/eventos` (`app/web/templates/eventos.html`):** Só existe marcação individual (`/eventos/{event_id}/lido` em `:151`), sem botão `"Marcar todos como lidos"`.
6. **Condição de corrida e cadastro sem enriquecimento no Screener (`screener.html:64-97`, `web.py:145-155`):** Em `screener.html:69`, `classe` altera `#filter-segmento` via `onchange` inline ao mesmo tempo em que o `<form hx-trigger="change">` dispara `GET /screener`, e `#screener-results` (`:126`) não atualiza a lista de opções `sc.segments` dentro do formulário. Além disso, `POST /screener/adicionar` (`screener.py:333-360`) grava o ticker com preço e fundamentos `None`, exibindo `"—"` até uma execução manual posterior de `"Atualizar Screener"`.

---

## 5. Auditoria de Integração com a B3 & Resiliência de Dados

A confiabilidade contínua do Midas depende da atualização automática e resiliente de preços, fundamentos, histórico de 2 anos e eventos oficiais da B3/CVM. A tabela a seguir sintetiza os achados em cada componente:

| Componente | Arquivo e Linhas | Mecanismo Atual | Lacunas de Resiliência e Cobertura Verificadas |
|---|---|---|---|
| **Cotações da Carteira** | `app/services/quotes.py:13-44` | Chamada única `yf.download(list(by_symbol), period="5d", progress=False, auto_adjust=False)` para ativos `not a.divisible` com sufixo `.SA`. | (1) Provedor único (`yfinance`) sem fallback (como `brapi.dev`); (2) ausência de `try/except` em `yf.download` e `data["Close"]` (`:28-29`); (3) sem timeout de rede; (4) bug `Series`/`DataFrame` na linha `:34` para carteira de 1 ativo ou ticker ausente; (5) ausência de validação `math.isfinite(price) and price > 0` antes de gravar `current_price`; (6) sem callback `on_progress` durante a coleta. |
| **Catálogo Líquido B3** | `app/services/b3_catalog.py:11,50-87` | Consulta `https://brapi.dev/api/quote/list?sortBy=volume&sortOrder=desc&limit=400` (`timeout=15`), filtra giro `>= 500_000` e limita `MAX_STOCKS = 50`, `MAX_FIIS = 25`. | (1) Usa `urllib` + `json` padrão em vez de `httpx` + `orjson`; (2) não suporta `BRAPI_TOKEN` opcional para evitar rate-limit; (3) descarta os preços `close` já retornados pela listagem (`:76-85`), que poderiam apoiar a camada de cotações. |
| **Fundamentos e Dividendos** | `app/services/fundamentals.py:16-17,76-208` | `ThreadPoolExecutor(max_workers=3)` com `BATCH_TIMEOUT_SECONDS = 90`, `yf.Ticker(f"{ticker}.SA")`; também atualiza `Asset.current_price` (`:201-204`). | (1) `yf.Ticker` sem timeout por requisição HTTP (sockets pendurados sobrevivem a `pool.shutdown(wait=False, cancel_futures=True)` na linha `:154`); (2) captura genérica `except Exception:` (`:137`); (3) distorção na janela de 5 anos de dividendos (`C4`); (4) ausência de fallback quando `.info` retorna incompleto. |
| **Eventos Oficiais CVM / B3** | `app/services/events.py:22-82,178-380` | Baixa `ipe_cia_aberta_{year}.zip` da CVM (`timeout=30`) e consulta JSON em `fnet.bmfbovespa.com.br` (`timeout=12`, pool de 3 workers); plugins opcionais de Telegram (`timeout=10`) e Gemini (`timeout=20`). | (1) **Cobertura estática:** `TICKER_COMPANY_HINTS` (`:55-82`) lista apenas **26 ações** e `FII_TICKER_CNPJ` (`:27-44`) apenas **16 FIIs** (até `XPCA11`, presente em `importer.py:31`, está fora) — qualquer outro ativo da B3 na carteira recebe zero eventos; (2) `_download_cvm_ipe_csv` baixa somente `date.today().year` (`:367`), perdendo documentos de dezembro no início de janeiro (`days_back=90`); (3) `as_completed(futures)` (`:378`) não define timeout global nem isola exceções individuais em `fut.result()`; (4) `GEMINI_API_KEY` vai na query string (`:247`). |
| **Agendador e Pregão** | `app/services/scheduler.py:18-114` | `is_b3_trading_hours` checa seg–sex `10:00`–`18:30` BRT; agenda cotações a cada 15 min e rotina diária >= 19:00 BRT. | (1) Não considera feriados nacionais/da B3, disparando coletas de pregão em dias sem negociação; (2) **não agenda o download de histórico de 2 anos (`run_risk_job`)**, deixando `/risco` dependente de clique manual; (3) `except Exception:` na linha `:111`. |
| **Retorno Visual de Sync** | `app/api/web.py:99-106`, `partials/job_status.html` | `HX-Refresh: true` ao concluir job (`status == "done"`). | Apaga imediatamente o resumo `#quote-msg` (inclusive contagem de tickers que falharam) e impede diagnóstico claro de indisponibilidade parcial ou total de provedor B3. |

---

## 6. Auditoria Completa de Conformidade com `GEMINI.md`

A auditoria contra as diretrizes de `/home/thales/projetos/pessoal/consolidador_mvp/GEMINI.md` (172 linhas) combinou inspeção estática via AST, revisão manual de configuração/segurança e execução direta das ferramentas em modo estrito.

### 6.1 Métricas de Ferramentas e Análise Estática (Linha de Base `e1d20d1`)

| Verificação Estrita (`GEMINI.md`) | Resultado | Detalhamento Quantitativo |
|---|---|---|
| `ruff check --no-cache --line-length 88 --select E501,D10,ANN,T20,BLE,E722 --statistics app/` | **Reprovado (111 erros)** | `104` `E501` (> 88 caracteres), `5` `D104` (pacotes `__init__.py` sem docstring), `1` `BLE001` (`app/services/fundamentals.py:137`), `1` `ANN202` (`app/database/session.py:11`). |
| `ruff check --no-cache --line-length 88 --select E501,D10,ANN,T20,BLE,E722 --statistics tests/` | **Reprovado (44 erros)** | `27` `D103` (funções de teste sem docstring), `15` `E501` (> 88 caracteres), `2` `ANN001` (`tests/test_jobs_and_scheduler.py:29` em `fake_job`). |
| `mypy --cache-dir=/dev/null --strict app` | **Reprovado (2 erros em 1 arquivo)** | `app/database/session.py:11` (`_build_engine` sem anotação de retorno) e `app/database/session.py:24` (`Call to untyped function "_build_engine"`). Além disso, há `10` comentários `# type: ignore` no repositório (`6` em `app/` e `4` em `tests/`). |
| Inspeção AST de docstrings e assinaturas | **Lacunas mapeadas** | Em `app/`: `111` linhas físicas > 88 caracteres, `5` `__init__.py` vazios, `126` símbolos públicos (`106` sem seções `Args:`/`Returns:`/`Raises:`, sendo `75` funções/métodos e `31` classes; `20` com seções) e `1` função com > 5 parâmetros (`update_asset` em `app/api/web.py:285`). Em `tests/`: `28` de `31` definições públicas sem docstring. |

### 6.2 Matriz de Conformidade Item a Item (`GEMINI.md`)

| Diretriz em `GEMINI.md` | Situação | Evidência Verificada no Codebase |
|---|---|---|
| **Comprimento de linha <= 88 caracteres** (`GEMINI.md:44`) | **Não conforme** | `pyproject.toml:34` define `line-length = 100`. Sob 88 caracteres existem `104` erros `E501` em `app/` e `15` em `tests/`. |
| **Ferramentas no `pyproject.toml` e CI** (`GEMINI.md:156-168`) | **Não conforme** | `pyproject.toml:38` seleciona apenas `["E","F","W","I","UP","B","SIM"]`, omitindo regras de docstrings (`D`), anotações (`ANN`) e exceções cegas (`BLE`); `.github/workflows/ci.yml` e `.pre-commit-config.yaml` executam `mypy app` sem `--strict`. |
| **Gerenciador `uv`** (`GEMINI.md:21,119,158`) | **Não conforme (Ambiente/CI)** | `uv` não está instalado no ambiente; `.venv` e CI utilizam `pip` (`README.md:30`, `.github/workflows/ci.yml:20-21`). |
| **Usar `orjson` em vez de `json`** (`GEMINI.md:24`) | **Não conforme** | `orjson` não consta no `pyproject.toml`. O módulo padrão `import json` é usado em `app/core/auth.py:6`, `app/services/b3_catalog.py:3`, `app/services/events.py:5` e `tests/test_jobs_and_scheduler.py:4`. |
| **Usar `polars` em vez de `pandas`** (`GEMINI.md:28`) | **Não conforme** | `polars` não consta no `pyproject.toml`. `pandas` e `numpy` são importados em `app/services/analytics.py:8-9`, `tests/test_quotes.py:6` e `tests/test_fundamentals.py:7` (como `yfinance` retorna `pandas.DataFrame`, recomenda-se adaptador fino na borda de entrada para `polars`). |
| **Declarar todas as dependências no `pyproject.toml`** (`GEMINI.md:118`) | **Não conforme** | `numpy` e `pandas` são importados diretamente em `app/services/analytics.py:8-9` sem constar em `dependencies` (`pyproject.toml:12-21`); `httpx` aparece somente em `optional-dependencies.dev` (`:24`). |
| **Sem segredos ou PII padrão em código** (`GEMINI.md:141,144-145`) | **Não conforme** | `app/core/config.py:16` define fallback `SECRET_KEY = os.getenv("SECRET_KEY", "midas-dev-secret-change-in-production")`, e `app/core/config.py:26` fixa o e-mail pessoal `"thalesdiniz30@gmail.com"` como valor padrão de `ALLOWED_EMAILS`. |
| **Sem chave de API em URL** (`GEMINI.md:143`) | **Não conforme** | `app/services/events.py:247` passa `GEMINI_API_KEY` na query string (`?key={GEMINI_API_KEY}`) em vez de usar o cabeçalho HTTP `x-goog-api-key`. |
| **Máximo de 5 parâmetros por função** (`GEMINI.md:92`) | **Não conforme** | `app/api/web.py:285` (`update_asset`) recebe **6 parâmetros** (`asset_id`, `session`, `status`, `weight`, `price_ceiling`, `segment`). |
| **Assinaturas 100% tipadas e `mypy` sem erros** (`GEMINI.md:75-78`) | **Não conforme** | `_build_engine()` (`app/database/session.py:11`) sem tipo de retorno; `fake_job` (`tests/test_jobs_and_scheduler.py:29`) sem tipagem dos parâmetros (`2 ANN001`). |
| **Exceções específicas (sem `except Exception` amplo)** (`GEMINI.md:82-86`) | **Não conforme** | Zero cláusulas `except:` nuas, porém 3 `except Exception`: `app/services/fundamentals.py:137` (`BLE001`), `app/services/jobs.py:107` e `app/services/scheduler.py:111`. |
| **Docstrings completas (`Args`/`Returns`/`Raises`)** (`GEMINI.md:50-53`) | **Não conforme** | `5` `__init__.py` sem docstring; `106` de `126` símbolos públicos em `app/` (`75` funções/métodos e `31` classes) sem seções `Args:`/`Returns:`/`Raises:`; `28/31` funções públicas em `tests/` sem docstring. |
| **Uso de f-strings para formatação** (`GEMINI.md:128`) | **Não conforme (pontual)** | `app/services/events.py:179` (`CVM_IPE_URL.format(year=year)`) e `app/services/events.py:301` (`FNET_DOC_URL.format(doc_id=doc_id)`) usam `.format()` em templates de URL em vez de f-strings. |
| **Itens já em conformidade verificada** | **Conforme** | Zero emojis em código, templates e `docs/`; zero `print()` em `app/` e `tests/`; zero comparações `== None`/`== True`/`== False`; zero argumentos mutáveis padrão; zero `breakpoint()`/`pdb`; `.env` listado em `.gitignore` e `.dockerignore`. |

---

## 7. Recomendações Priorizadas & Mapa de Melhorias Planejadas e Aplicadas

### 7.1 Matriz de Priorização (`P0`, `P1`, `P2`)

#### Prioridade `P0` — Crítico (Risco de Crash, Erro Matemático, Perda de Dados ou Segurança)

1. **Estabilidade do motor de carteira e importação (M2 / `R2`):**
   - Proteger divisão por zero em `app/services/portfolio.py:153-159` quando `sum(values.values()) <= 0`.
   - Corrigir `importer.py:105` para determinar `divisible` pela classe normalizada (`Renda Fixa`) / presença de saldo, nunca por `quantity == 0`; normalizar nomes comuns de classe (`Ações`, `FIIs`, `ETFs`, `Renda Fixa`).
   - Corrigir `_dividend_metrics` (`fundamentals.py:55-73`) para média sobre os últimos **5 anos-calendário completos** (contabilizando anos zerados sem misturar 6 anos parciais) e tratar `payout >= 1.0` em `valuation.py:86` + classes ampliadas (`Fundo Imobiliário`, `Stock`, `BDR`).
2. **Confiabilidade do módulo de risco e do rebalanceamento (M2 / `R2`):**
   - Em `analytics.py:274-280`, impedir que ativos de RV sem histórico de 20 pregões sejam somados a `rf_weight` (10,5% CDI), eliminar a diluição de volatilidade por `fillna(0.0)` e proteger `aligned.iloc[:, 1].var() <= 0` antes de calcular Beta (`:298`, `:321`).
   - Em `rebalance.py`, rejeitar `amount <= 0` ou não finito (`:225`), corrigir `price_ceiling == 0.0` usando `is not None` (`:196`), exigir `a.weight > 0` para a reserva receber sobras (`:296`) e limitar o déficit dos ativos ao déficit remanescente da classe (`:252-279`).
   - Reescrever `_parse_number` (`web.py:41-43`) para aceitar formatos pt-BR (`"1.500,25"`, `"1.500"`, `"R$ 1.200,00"`) e en-US (`"1500.25"`), devolver **HTTP 422** em entradas inválidas/negativas nas rotas `/risco/metas`, `/aporte/*`, `/ativos/{id}` e `/metas` (com alerta se soma != 100%), e persistir o snapshot da simulação entre `/aporte/simular` e `/aporte/aplicar`.
3. **Pipeline resiliente de cotações B3 (M3 / `R4`):**
   - Evoluir `quotes.py` para pipeline multi-provedor (`brapi.dev` em lote com `BRAPI_TOKEN` opcional + fallback `yfinance` `.SA`) com timeouts explícitos, correção do tratamento de `Series`/`DataFrame` em carteira de 1 ativo, validação estrita `math.isfinite(price) and price > 0`, preservação não destrutiva de `Asset.current_price` / `price_updated_at` em falhas e atualização de `price_updated_at` em `apply_contribution_plan`.
4. **Segurança imediata em configuração e API externa (M5 / `R5`):**
   - Remover os valores padrão de `SECRET_KEY` e `ALLOWED_EMAILS` (`thalesdiniz30@gmail.com`) em `app/core/config.py:16,26` e mover `GEMINI_API_KEY` da URL para o cabeçalho `x-goog-api-key` em `app/services/events.py:247`.

#### Prioridade `P1` — Alto (UI/UX, Identidade Visual, Visibilidade Operacional B3 e Cobertura de Testes)

1. **Identidade visual e marca Midas (M4 / `R3`):** Criar logotipo SVG exclusivo + wordmark do Midas, atualizar `favicon.svg`, aplicar consistentemente em `base.html` e `login.html`, substituir iniciais `"TM"` por iniciais dinâmicas de `current_user` e adicionar backdrop ao menu lateral mobile.
2. **Substituição dos 8 dropdowns nativos do Chrome (M4 / `R3`):** Criar componente/macro dropdown acessível na paleta escura do Midas (`#01161c`/`#062933`/`#092e3b`, foco `#2174c4`, chevron SVG próprio) mantendo `<input type="hidden">` ou sincronização com emissão de evento `change` para preservação integral do comportamento HTMX e formulários em `screener.html` (4), `metas.html` (1), `eventos.html` (2) e `estatisticas.html` (1), com CSS devidamente compilado/carregado.
3. **Resiliência operacional de jobs, agendador e UX do copiloto (M3 e M4 / `R2`, `R3`, `R4`):**
   - Eliminar o `HX-Refresh: true` destrutivo no término dos jobs (`web.py:103`) preservando `#quote-msg` e avisos de falha parcial; unificar `_base_context` em `/metas` e `/importar`; adicionar `"Marcar todos como lidos"` em `/eventos`; exibir todos os segmentos em `estatisticas.html:95`; eliminar a condição de corrida nos filtros e enriquecer tickers recém-adicionados no Screener; e avaliar consolidação da rota `/aporte`.
   - Agendar `run_risk_job` (histórico 2 anos) em `scheduler.py`, considerar feriados da B3 em `is_b3_trading_hours`, corrigir virada de ano na CVM e timeout de `as_completed` em `events.py`, e tornar `fundamentals.py` resiliente a travamentos por ticker.
4. **Expansão de testes (`tests/`, M2 e M3):** Cobrir todos os casos de cálculo (`portfolio`, `importer`, `fundamentals`, `valuation`, `analytics`, `rebalance`, `web` 422/snapshot) e a integração B3 mockada (sucesso primário, fallback, falha total não destrutiva, ativo único e `0`/`NaN`).

#### Prioridade `P2` — Médio (Conformidade Integral com `GEMINI.md` e Manutenibilidade — M5 / `R5`)

1. **Padronização de toolchain e bibliotecas:** Ajustar `pyproject.toml` para `line-length = 88`, declarar dependências faltantes (`orjson`, `polars`, `httpx`, `numpy` se mantido na borda) e adotar `orjson` no lugar de `json` e `polars` no lugar de `pandas` em `analytics.py` (com adaptador fino para o retorno de `yfinance`).
2. **Higiene de código e tipagem estrita:** Reduzir `update_asset` (`app/api/web.py:285`) para `<= 5` parâmetros via objeto de formulário/esquema, tipar `_build_engine` (`session.py:11`) e `fake_job`, substituir capturas amplas `except Exception` por exceções específicas/justificadas com logging, completar docstrings (`__init__.py` e seções `Args`/`Returns`/`Raises` em `app/` e `tests/`) e alinhar `.github/workflows/ci.yml` e `.pre-commit-config.yaml` para exigir `ruff` + `mypy --strict` + `pytest` com zero erros.

---

### 7.2 Mapa de Melhorias Planejadas e Aplicadas

A tabela abaixo consolida a rastreabilidade entre os requisitos `R1`–`R5`, os achados desta auditoria, os milestones de execução `M1`–`M5` e os registros de verificação final.

| ID | Requisito | Milestone | Área / Arquivos-Alvo | Achado / Problema | Melhoria Planejada / Aplicada | Status | Evidência (Commit / Testes / Verificação) |
|---|---|---|---|---|---|---|---|
| `IMP-01` | `R1` | `M1` / `M5` | `docs/analise-aprofundada.md`, `docs/README.md` | Ausência de relatório técnico consolidado e mapa de rastreabilidade | Análise aprofundada publicada e mapa de melhorias atualizado com evidências | `Aplicado` | `docs/analise-aprofundada.md` + `docs/README.md` |
| `IMP-02` | `R2` | `M2` | `app/services/portfolio.py`, `app/services/importer.py` | `ZeroDivisionError` em classe com valor zero (`portfolio.py:155`); `divisible = quantity == 0` (`importer.py:105`); classes não normalizadas; `price_updated_at` ausente em `apply_contribution_plan` | Proteção de divisão por zero, divisibilidade normalizada, atualização de `price_updated_at` e testes | `Aplicado` | `tests/test_portfolio.py`, `tests/test_importer.py` |
| `IMP-03` | `R2` | `M2` | `app/services/fundamentals.py`, `app/services/valuation.py` | Média de dividendos 5a distorcida por anos parciais e omissão de anos zerados; `payout >= 1.0` descartado e match restrito de classes | Média em 5 anos-calendário completos, tratamento de `payout >= 1.0` e match ampliado | `Aplicado` | `tests/test_fundamentals.py`, `tests/test_valuation.py` |
| `IMP-04` | `R2` | `M2` | `app/services/analytics.py` | RV sem histórico absorvida em RF + `fillna(0.0)` diluindo volatilidade; `ZeroDivisionError` no Beta; `Series` única; metas negativas | Pesos normalizados sem diluição, guarda `var == 0`, suporte a `Series` e validação de metas | `Aplicado` | `tests/test_analytics.py` |
| `IMP-05` | `R2` | `M2` | `app/services/rebalance.py`, `app/api/web.py`, `app/web/templates/partials/plan.html` | Reserva `weight=0` recebe sobras, `price_ceiling == 0.0` ignorado, drift entre `/aporte/simular` e `/aporte/aplicar`, HTTP 500 em `_parse_number` | Exigência de `weight > 0`, comparação `is not None`, snapshot JSON confirmado no form, `_parse_number` pt-BR/en-US e HTTP 422 | `Aplicado` | `tests/test_rebalance.py`, `tests/test_web_validation.py` |
| `IMP-06` | `R4` | `M3` | `app/services/quotes.py`, `app/services/b3_catalog.py`, `app/core/config.py`, `.env.example` | Provedor único `yfinance` sem timeout/fallback/validação e bug `Series`/`DataFrame` | Pipeline multi-provedor B3 (`brapi.dev` com lote adaptativo por `BRAPI_TOKEN` + fallback `yfinance`), `BRAPI_TOKEN` em `b3_catalog.py`, timeouts explícitos, validação finita `> 0` e preservação não destrutiva | `Aplicado` | `tests/test_quotes.py`, `e2e_tests/test_acceptance_e2e.py` |
| `IMP-07` | `R4` | `M3` | `app/services/scheduler.py`, `app/api/web.py`, `app/services/events.py` | `HX-Refresh` apaga feedback de jobs; histórico 2a e feriados B3 ausentes no agendador; chave Gemini na URL | `recent_jobs` preservado para todos os 5 jobs, calendário de feriados B3 + `run_risk_job` diário no scheduler, e `x-goog-api-key` no header | `Aplicado` | `tests/test_jobs_and_scheduler.py`, `tests/test_quotes.py` |
| `IMP-08` | `R3` | `M4` | `app/web/static/images/*`, `app/web/templates/base.html`, `app/web/templates/login.html` | Ausência de logo SVG exclusiva, iniciais `"TM"` fixas, sidebar mobile sem backdrop | Logo SVG (`midas-logo.svg`) + `favicon.svg`, iniciais dinâmicas e backdrop mobile | `Aplicado` | Inspeção real em Chromium/Playwright (`0` erros de página) |
| `IMP-09` | `R3` | `M4` | `screener.html`, `metas.html`, `eventos.html`, `estatisticas.html`, `midas.css`, `midas.js` | Os 8 `<select>` exibiam estilo nativo do Chrome e dropdown em tabela sofria clipping | Componente acessível Midas (`midas-dropdown`) montado em portal `position: fixed` no `body` com flip automático, navegação por teclado e evento `change` | `Aplicado` | Inspeção visual + DOM em Chromium/Playwright (`position: fixed`, `parent: BODY`) |
| `IMP-10` | `R2` / `R3` | `M4` | `app/api/web.py`, `estatisticas.html`, `metas.html`, `eventos.html`, `screener.html`, `midas.js` | `/metas` e `/importar` sem `_base_context`; segmentos restritos; edição inline com reload; HTMX 422 oculto; falta "Marcar todos como lidos" e enriquecimento no Screener | `_base_context` unificado, todos os segmentos exibidos, toast sem reload em `/ativos/{id}`, `htmx:beforeSwap` para 422, alerta de soma em `/metas`, "Marcar todos como lidos" e enriquecimento ao adicionar ticker | `Aplicado` | Inspeção em Chromium/Playwright + `e2e_tests/` |
| `IMP-11` | `R5` | `M5` | `pyproject.toml`, `.github/workflows/ci.yml`, `.env.example`, `app/**`, `tests/**` | `line-length = 100`, `json`/`pandas`, defaults sensíveis, `.format()`, `update_asset` 6 params, `mypy --strict` e docstrings incompletas | `line-length = 88`, `orjson` em todo o projeto, `polars` em `analytics.py`, sem segredos/PII hardcoded, 0 `.format()`, `update_asset <= 5` params, 0 lacunas de docstrings/tipos, `mypy --strict app` + `ruff` + `pytest` com 0 erros | `Aplicado` | `ruff`, `mypy --strict app`, `mypy tests`, `pytest` (`61 passed`), `e2e_tests` (`17 passed`) |
