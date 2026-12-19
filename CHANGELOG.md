# Changelog

Todas as mudanças relevantes deste projeto são documentadas neste arquivo.

## [0.18.3](https://github.com/thalesgmartins/midas/compare/v0.18.2...v0.18.3) (2026-12-19)


### Bug Fixes

* **ai:** enviar header Host 127.0.0.1 no túnel Ollama para evitar 403 no Docker Swarm ([998747f](https://github.com/thalesgmartins/midas/commit/998747f851b183122cdde4c7c3c4c6ac242358f7))
* **ai:** enviar header Host 127.0.0.1 no túnel Ollama para evitar 403… ([a59b93e](https://github.com/thalesgmartins/midas/commit/a59b93e3de366f2ae85196ec3bf61243e0ad78c6))

## [0.18.2](https://github.com/thalesgmartins/midas/compare/v0.18.1...v0.18.2) (2026-12-19)


### Bug Fixes

* **ai:** alinhar ai_provider ao contrato colab-manager v0.3.0 (ollama-l4-batch, reused, auth isolada) ([a01719d](https://github.com/thalesgmartins/midas/commit/a01719dae927e1def5ee25e29d229538fdcb0d2c))
* **ai:** alinhar ai_provider ao contrato colab-manager v0.3.0 (ollama… ([cb612f3](https://github.com/thalesgmartins/midas/commit/cb612f3a2087769ef3209d791e2f2cfe7be84982))

## [0.18.1](https://github.com/thalesgmartins/midas/compare/v0.18.0...v0.18.1) (2026-12-17)


### Bug Fixes

* **pluggy:** respeitar saldo do Ledger em RV quando Pluggy envia TOTA… ([7bbaf8e](https://github.com/thalesgmartins/midas/commit/7bbaf8e4e070291232219123cc9e690f3d3c132d))
* **pluggy:** respeitar saldo do Ledger em RV quando Pluggy envia TOTAL_WITHDRAWAL ([54f53e9](https://github.com/thalesgmartins/midas/commit/54f53e98e7f21c648d2d4d05e5f8279cbd5cc02b))

## [0.18.0](https://github.com/thalesgmartins/midas/compare/v0.17.3...v0.18.0) (2026-12-17)


### Features

* **carteira:** adicionar seção Posições Encerradas estilo Ward no rodapé de /estatisticas e API v1 ([7df2a50](https://github.com/thalesgmartins/midas/commit/7df2a505d7185aafebccae80f6c362f531a42d6f))
* **sprint-7:** correções de cálculo/concorrência, polimento visual/branding e integração IA via colab-manager ([26c1f77](https://github.com/thalesgmartins/midas/commit/26c1f77f1646aab529618b414bcd17bdbb0f9499))

## [0.17.3](https://github.com/thalesgmartins/midas/compare/v0.17.2...v0.17.3) (2026-12-16)


### Bug Fixes

* **importer:** reset_dimensions em .xlsx B3, filtrar empréstimo sem p… ([6fcf274](https://github.com/thalesgmartins/midas/commit/6fcf274561c8442bd9dad7ea19bfec1df6ed3763))
* **importer:** reset_dimensions em .xlsx B3, filtrar empréstimo sem preço e criar/reconciliar Asset RV ([675f247](https://github.com/thalesgmartins/midas/commit/675f2472c3d5f516e5bd3f2d93ed4c9d73176302))

## [0.17.2](https://github.com/thalesgmartins/midas/compare/v0.17.1...v0.17.2) (2026-12-16)


### Bug Fixes

* **eventos:** servir documentos CVM inline com Content-Type corrigido (PDF/ZIP/XML) ([becd665](https://github.com/thalesgmartins/midas/commit/becd665b0f0bdc48cc00ed630a86f760c717b4d5))
* **eventos:** servir documentos CVM inline com Content-Type corrigido… ([37a79ec](https://github.com/thalesgmartins/midas/commit/37a79ec474f32458b8f55590dea850ae4bccb055))

## [0.17.1](https://github.com/thalesgmartins/midas/compare/v0.17.0...v0.17.1) (2026-12-16)


### Bug Fixes

* **css:** recompilar tailwind.min.css para Sprints 5-6 e bumpar cache-bust ?v=3 ([459507f](https://github.com/thalesgmartins/midas/commit/459507f3c928cde2f3a3f28d60de741dd1d1a265))
* **css:** recompilar tailwind.min.css para Sprints 5-6 e bumpar cache… ([b0f40fe](https://github.com/thalesgmartins/midas/commit/b0f40feef12e332bfe86938fd56628fbfd16a16c))

## [0.17.0](https://github.com/thalesgmartins/midas/compare/v0.16.0...v0.17.0) (2026-12-14)


### Features

* **sprint-6:** alocação hierárquica, sidebar 5 destinos, Configurar … ([b9808aa](https://github.com/thalesgmartins/midas/commit/b9808aa95fdfb9b252d675355b49b1ed10bc07b8))
* **sprint-6:** alocação hierárquica, sidebar 5 destinos, Configurar Ativos, diagnóstico Sharpe e DecisionSnapshot ([f6afa9a](https://github.com/thalesgmartins/midas/commit/f6afa9aea49dff133464be44d1605f1084017518))

## [0.16.0](https://github.com/thalesgmartins/midas/compare/v0.15.1...v0.16.0) (2026-12-14)


### Features

* **sprint-5:** performance web, auditabilidade Ward, mobile 390px, C… ([e55f244](https://github.com/thalesgmartins/midas/commit/e55f244a80c7f2fa811e28fbaf3fc11f19e114a9))
* **sprint-5:** performance web, auditabilidade Ward, mobile 390px, CRUD Ledger e blindagem MCP/v1 ([9c5fefb](https://github.com/thalesgmartins/midas/commit/9c5fefbb79c152a2514614b74e6f8be7344c89c8))

## [0.15.1](https://github.com/thalesgmartins/midas/compare/v0.15.0...v0.15.1) (2026-12-07)


### Bug Fixes

* **pluggy:** priorizar quantidade do ledger em RV para evitar duplicação por aluguel ([562005b](https://github.com/thalesgmartins/midas/commit/562005b6480d597ca6fb64b83a4e3bb560f365ff))
* **pluggy:** priorizar quantidade do ledger em RV para evitar duplicação por aluguel ([4630f7b](https://github.com/thalesgmartins/midas/commit/4630f7bd37a29f1776f41f0852fe67a41dd0fd44))

## [0.15.0](https://github.com/thalesgmartins/midas/compare/v0.14.0...v0.15.0) (2026-12-07)


### Features

* **charts:** adicionar módulo puro charts.py com 4 gráficos SVG Precision Chiaroscuro ([d8c638e](https://github.com/thalesgmartins/midas/commit/d8c638ef6ed66310d73fdb7f71866875e69350f9))
* **login:** redesign /login Chiaroscuro com esfera Fibonacci ASCII e layout centralizado ([5769ac7](https://github.com/thalesgmartins/midas/commit/5769ac7ff74eb05d60e7435a745d4883ed9e67c8))
* **risk:** adicionar Risk Parity (%RC_i por ativo/classe) e guardrails de concentração ([7aaec79](https://github.com/thalesgmartins/midas/commit/7aaec794af8b0375cb9e04369e47d1d721b0f18e))
* Sprint 4 — Login Chiaroscuro, Gráficos SVG, Hover Tooltips, Paridade CSS e Risk Parity ([f8b5b5a](https://github.com/thalesgmartins/midas/commit/f8b5b5ab93eced3afbe0a912e338c218de4b563a))
* **ui:** adicionar hover/focus tooltips .pc-tip nos 8 KPIs, alertas e matriz de correlação ([68545ec](https://github.com/thalesgmartins/midas/commit/68545ecbfd729c70beac498dbfd10615fd50b56a))
* **ux:** paginar /screener via HTMX (25/pág), filtros rápidos e barra linear HTMX 2px ([d62728a](https://github.com/thalesgmartins/midas/commit/d62728a6f668aeaf72c8c4e52e3341334b17793b))


### Bug Fixes

* **css:** adicionar .pc-metas-grid, shims lg:grid-cols-4/5 e teste de paridade CSS ([9927e15](https://github.com/thalesgmartins/midas/commit/9927e15b83dd8b187ab626b7fb54e1a1e6932cd2))
* **css:** recompilar tailwind.min.css, corrigir faixa em /metas e ampliar paridade CSS ([152963d](https://github.com/thalesgmartins/midas/commit/152963d49a71070742a07dacdd6ca50175393d7d))
* **css:** recompilar tailwind.min.css, corrigir faixa em /metas e ampliar paridade CSS ([4d5ef3b](https://github.com/thalesgmartins/midas/commit/4d5ef3b8dcb42b1137db95bec3b8202659009017))

## [0.14.0](https://github.com/thalesgmartins/midas/compare/v0.13.0...v0.14.0) (2026-12-07)


### Features

* **brand:** substituir logo e favicon pelo símbolo Cunho Eclipse ([98ef4e7](https://github.com/thalesgmartins/midas/commit/98ef4e7f8d51f61e9ab868a82c5b81e85189a2bb))
* **eng,security:** migrar risco para Polars com cache, retry/TTL CVM, headers/CSRF e health jobs ([8ac70e0](https://github.com/thalesgmartins/midas/commit/8ac70e05a750c3e70efc199d08daa09902b7eef0))
* marca Cunho Eclipse, Modo Privacidade Chiaroscuro ASCII, bandas assimétricas e insights de correlação (Sprint 3) ([03b2006](https://github.com/thalesgmartins/midas/commit/03b2006caf6e91e4235106eca98b196dbc2c50a5))
* **rebalance,risk,screener:** adicionar bandas assimétricas, insights N_eff e higiene catálogo B3 ([841dfd9](https://github.com/thalesgmartins/midas/commit/841dfd91ffb2c7ae92c198b20ef785035e61158a))
* **ui,privacy:** adicionar modo privacidade Chiaroscuro ASCII, UI de bandas/insights e paginação em eventos ([9774b1b](https://github.com/thalesgmartins/midas/commit/9774b1ba8425ad8db36afccc3a4aafc8cb0d3bbd))

## [0.13.0](https://github.com/thalesgmartins/midas/compare/v0.12.0...v0.13.0) (2026-12-06)


### Features

* paridade Ward, CDI real, VPA CVM, Screener calibrado, Ledger B3 e Precision Chiaroscuro (Sprints 1 & 2) ([d08a70d](https://github.com/thalesgmartins/midas/commit/d08a70d437888f973989a608a17cf30551050921))
* **rf,benchmarks,ledger:** adicionar RF CDI (BCB SGS 12), benchmarks, importador B3 e snapshots TWR ([a6607fc](https://github.com/thalesgmartins/midas/commit/a6607fcae28e408bdf30503fc9ad71276902771d))
* **ui,a11y:** aplicar Precision Chiaroscuro, fix mobile, edição RF, extrato B3 e dropdowns WAI-ARIA ([e4b227d](https://github.com/thalesgmartins/midas/commit/e4b227d89be56ed655afe8c25f58d0e3f6a3f46a))
* **valuation,screener,rebalance:** calibrar PEGY, VPA FIIs CVM, anti-value-trap e API v1 ([a333a7f](https://github.com/thalesgmartins/midas/commit/a333a7fe05f1a6309f77c59c10cbcb943fd834cd))


### Bug Fixes

* **quotes,pluggy:** otimizar cotações B3 e corrigir paginação e sync Pluggy ([0188cb7](https://github.com/thalesgmartins/midas/commit/0188cb75e25b79c87d87342ccd04cd990320d539))


### Documentation

* atualizar README, contrato API v1, GEMINI.md e gitignore ([a25c35c](https://github.com/thalesgmartins/midas/commit/a25c35c7723cc9fd469c4758628e49aefb0d33b4))

## [0.12.0](https://github.com/thalesgmartins/midas/compare/v0.11.0...v0.12.0) (2026-12-03)


### Features

* **ui:** aplicar estética Precision Chiaroscuro com contraste legível ([628f34e](https://github.com/thalesgmartins/midas/commit/628f34e920fb5dcd9421d9723fc3fdd32d3840a4))

## [0.11.0](https://github.com/thalesgmartins/midas/compare/v0.10.0...v0.11.0) (2026-12-02)


### Features

* **ui:** adicionar tela Evolucao & Proventos com graficos, memoria Ward e extrato do ledger ([3dce615](https://github.com/thalesgmartins/midas/commit/3dce615b48db8c47787a2330d60cfa5003cd2929))

## [0.10.0](https://github.com/thalesgmartins/midas/compare/v0.9.2...v0.10.0) (2026-12-02)


### Features

* **ledger:** implementar ledger de transacoes, sync automatico Pluggy e performance estilo Ward ([052072e](https://github.com/thalesgmartins/midas/commit/052072e2997ea7ebc3dcc3099b4ac9a7139b2b20))

## [0.9.2](https://github.com/thalesgmartins/midas/compare/v0.9.1...v0.9.2) (2026-12-02)


### Bug Fixes

* **pluggy:** corrigir URL CDN do pluggy-connect.js com fallback hosted ([7d87f08](https://github.com/thalesgmartins/midas/commit/7d87f087388784580cd8020ac2b22a686f2aec91))

## [0.9.1](https://github.com/thalesgmartins/midas/compare/v0.9.0...v0.9.1) (2026-12-02)


### Bug Fixes

* **db:** ativar SQLite WAL, serializar jobs diarios e adicionar diagnostico Pluggy ([bf42931](https://github.com/thalesgmartins/midas/commit/bf42931940c4e07bec70e601e4b651c537502048))

## [0.9.0](https://github.com/thalesgmartins/midas/compare/v0.8.0...v0.9.0) (2026-12-02)


### Features

* **api:** implementar API JSON v1, servidor MCP e integracao Open Finance Pluggy ([3db38b1](https://github.com/thalesgmartins/midas/commit/3db38b1249529b2efccdf89938a83b80d2a421b9))


### Documentation

* **arquitetura:** refinar GEMINI.md e adicionar padroes, ADR 004 e contrato API v1 ([2c89a3e](https://github.com/thalesgmartins/midas/commit/2c89a3ea1936b666b8756e0c0067ba567cb66c7b))

## [0.8.0](https://github.com/thalesgmartins/midas/compare/v0.7.0...v0.8.0) (2026-11-29)


### Features

* **b3:** adicionar pipeline resiliente de cotacoes, feriados e importador xlsx da B3 ([f47ec42](https://github.com/thalesgmartins/midas/commit/f47ec42c11e92724e3e625bc3b12cd7dc025013a))
* **ui:** renovar identidade visual, dropdowns em portal e fluxo web HTMX ([b9b6b42](https://github.com/thalesgmartins/midas/commit/b9b6b428923ef65150b8d6900841b98c142dedbf))


### Bug Fixes

* **calculos:** endurecer motor de aportes, risco, valuation e portfolio ([551ee38](https://github.com/thalesgmartins/midas/commit/551ee3872d2ecc8eed2f8b23932d2c8fab621e59))


### Documentation

* **analise:** adicionar relatorio aprofundado e mapa de melhorias ([3199069](https://github.com/thalesgmartins/midas/commit/31990694a5ba5c5f706a51ccf31d487c42d8dbd9))

## [0.7.0](https://github.com/thalesgmartins/midas/compare/v0.6.0...v0.7.0) (2026-11-25)


### Features

* **ui:** adicionar favicon SVG na paleta do Midas ([e1d20d1](https://github.com/thalesgmartins/midas/commit/e1d20d195fb2f7d8e01e2b9cff1d5e05b163eb6a))
* **ui:** alinhar tela de login ao layout do ParseApp com paleta Midas ([ef279c7](https://github.com/thalesgmartins/midas/commit/ef279c7740b3f5ffe51ecebc7972bc37adfde149))

## [0.6.0](https://github.com/thalesgmartins/midas/compare/v0.5.0...v0.6.0) (2026-11-25)


### Features

* **auth:** implementar autenticacao exclusiva via Google OAuth 2.0 com allowlist ([ec27914](https://github.com/thalesgmartins/midas/commit/ec279148474285d8c36af82e2c86513da0468f78))
* **portfolio:** permitir registrar compras do plano de aporte direto na carteira ([dc467bf](https://github.com/thalesgmartins/midas/commit/dc467bf12ee6854ca543f6650f19e37912bc3d79))
* **ui:** refinar paleta Dark Mode, agrupar navegacao, central de decisao e guias inline ([684c68d](https://github.com/thalesgmartins/midas/commit/684c68dd93258af71eb8e784a7bf9431abc9e9d6))

## [0.5.0](https://github.com/thalesgmartins/midas/compare/v0.4.0...v0.5.0) (2026-11-25)


### Features

* **analytics:** implementar risco, correlacao, cenarios bootstrap e metas ([e9d66ab](https://github.com/thalesgmartins/midas/commit/e9d66abe0ebb2b7f4be5e4302b59c8391604fe38))
* **db:** adicionar tabela marketevent e configuracoes opcionais de alertas/IA ([f141687](https://github.com/thalesgmartins/midas/commit/f14168753f0d842ddb9dbe94a47c756ac2f7c386))
* **db:** adicionar tabela pricepoint para historico de fechamentos ([914c779](https://github.com/thalesgmartins/midas/commit/914c7793efd239b64661ccbe172e6c4605779cd9))
* **events:** implementar monitor CVM (IPE), Fundos.NET (FIIs), Telegram e Gemini opcional ([c472a92](https://github.com/thalesgmartins/midas/commit/c472a9234dc679f3d88a1d073ca687c4372055a7))
* **ui:** adicionar tela de Eventos CVM & FIIs com filtros HTMX ([c2122cd](https://github.com/thalesgmartins/midas/commit/c2122cd2e82e4253b2187282242676627254482c))
* **ui:** adicionar tela de Risco & Cenarios com projecao interativa de metas ([7285f38](https://github.com/thalesgmartins/midas/commit/7285f38af02392961099dfac943a4f92402f4b26))


### Documentation

* atualizar README e adicionar ADR 002 sobre jobs e agendador ([baa0225](https://github.com/thalesgmartins/midas/commit/baa0225060b3ce005de20a7d08a6a304b08758da))
* atualizar README para todas as 4 fases e adicionar ADR 003 ([b4fcf79](https://github.com/thalesgmartins/midas/commit/b4fcf799fc8363b3603968bbea8d5aa81050d9eb))

## [0.4.0](https://github.com/thalesgmartins/midas/compare/v0.3.0...v0.4.0) (2026-11-25)


### Features

* **db:** adicionar tabela watchlistasset com metricas de qualidade ([5b10ef7](https://github.com/thalesgmartins/midas/commit/5b10ef74fa674b700d19e54b0bc3bb38a9218595))
* **jobs:** paralelizar coleta, jobs em background e agendador automatico ([c099299](https://github.com/thalesgmartins/midas/commit/c099299d247ba0889af5918d9e60f45ae560b661))
* **screener:** implementar screener B3 com filtros anti-value-trap e watchlist ([2043317](https://github.com/thalesgmartins/midas/commit/2043317a056398b9ccf5f53a79c7649bddd9177c))
* **ui:** adicionar tela de Screener, progresso HTMX e horario em BRT ([cd42ac4](https://github.com/thalesgmartins/midas/commit/cd42ac4b38aceaa876f28d9c891f458409e237af))

## [0.3.0](https://github.com/thalesgmartins/midas/compare/v0.2.0...v0.3.0) (2026-11-24)


### Features

* **db:** adicionar tabela assetfundamentals e migracao 0003 ([8e21ddc](https://github.com/thalesgmartins/midas/commit/8e21ddc12b325d742828cf34d8d9a23677545e84))
* **ui:** adicionar tela de Valuation & Proventos ([6d02aa6](https://github.com/thalesgmartins/midas/commit/6d02aa6f219a7b5c408672cb5a06e438bf5b5501))
* **ui:** tornar prioridades dinamicas via HTMX OOB e melhorar leitura do plano de aporte ([685943e](https://github.com/thalesgmartins/midas/commit/685943e5d7ff48635f2df755165ec159e7439d89))
* **valuation:** implementar motor multi-metodo, coleta de fundamentos e integracao no aporte ([0361c2b](https://github.com/thalesgmartins/midas/commit/0361c2bafbdddcfc168993a9ef7ea5de691d3f81))


### Bug Fixes

* **db:** persistir valores do enum band_mode e preservar logs do uvicorn ([01dd316](https://github.com/thalesgmartins/midas/commit/01dd3169b53a08ac5998578be84f2e209e9888f6))

## [0.2.0](https://github.com/thalesgmartins/midas/compare/v0.1.0...v0.2.0) (2026-11-24)


### Features

* **rebalance:** adicionar modo de banda metade/dobro por classe ([fc8d60f](https://github.com/thalesgmartins/midas/commit/fc8d60feb6c13f725f1f41c798b82ab7d4ab1096))
* **ui:** redesenhar interface em Dark Mode com sidebar e visao analitica ([d8a9294](https://github.com/thalesgmartins/midas/commit/d8a9294bbba8d5eb447cba863daa1ca2675a76b6))


### Bug Fixes

* **quotes:** usar datetime com timezone UTC ao salvar cotacoes ([cd91ccf](https://github.com/thalesgmartins/midas/commit/cd91ccf6e43880f9947d9d4730af41f1aeecc752))

## 0.1.0 (2026-11-24)


### Features

* estrutura inicial do Midas (Fase 1) ([7b11f67](https://github.com/thalesgmartins/midas/commit/7b11f67a3e55b5de8f043aed3fa82b4eb47f5b89))

## [0.1.0] - 2026-11-24

### Added
- Estrutura inicial FastAPI + Jinja2 + HTMX + Tailwind + SQLite (SQLModel + Alembic).
- Importação de carteira via CSV (`;`, formato pt-BR) e CLI (`python -m app.cli seed`).
- Dashboard por classe, metas com banda de tolerância e diversificação por segmento.
- Motor de aporte com preço teto manual, peso por ativo e status "Em revisão".
- Atualização de cotações via yfinance.
- Workflows de CI (Ruff + Mypy + Pytest), Docker (GHCR) e Release Please.
