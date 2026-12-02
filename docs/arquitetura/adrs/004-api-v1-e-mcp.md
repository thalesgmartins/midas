# ADR 004: API JSON v1 (`/api/v1/*`) e Servidor MCP Fino em `app/mcp_server.py`

## Status

Aprovado

## Contexto

O ecossistema do Midas evoluiu para dois repositórios complementares:

1. **`midas`**: plataforma web e banco de dados de carteira rodando em um host
   Linux pessoal (ARM64/Docker).
2. **`midas-copilot`**: workspace de IA com regras (`AGENTS.md`), base de
   conhecimento em Markdown e skills para análise de ativos, aportes e revisões.

Inicialmente, o `midas-copilot` acessava o banco SQLite local diretamente via
`sys.path.insert` (`scripts/midas_bridge.py`). Esse acoplamento apresentou três
problemas práticos:

- Não funciona quando o Midas real está hospedado em outro servidor Linux;
- Quebra silenciosamente quando caminhos locais ou internos do Midas mudam;
- Duplicou cálculos financeiros (`scripts/metrics.py` no copiloto vs.
  `app/services/analytics.py` no Midas).

## Decisão

1. **Consolidar cálculos no Midas:** mover `MetricAudit`, `calculate_twr`,
   `calculate_xirr`, `calculate_sharpe_ratio`, `calculate_sortino_ratio` e
   `calculate_max_drawdown` para `app/services/metrics.py`.
2. **Expor API JSON v1 somente leitura (`/api/v1/*`):** criar `app/api/v1.py`
   reaproveitando os serviços de domínio existentes, com resposta via `orjson`,
   envelope `metadata` padronizado e autenticação via
   `Authorization: Bearer <MIDAS_API_TOKEN>`.
3. **Empacotar servidor MCP fino no próprio repositório `midas`:** criar
   `app/mcp_server.py` (com dependência opcional `.[mcp]`) operando via `stdio`
   e consumindo exclusivamente `/api/v1/*` via HTTP (`MIDAS_API_URL` +
   `MIDAS_API_TOKEN`).
4. **Escopo inicial somente leitura:** a v1 expõe apenas consultas e simulação
   de aporte (sem mutações). Escrita autenticada entrará na fase do Ledger de
   transações.

## Consequências

- **Positivas:**
  - `midas-copilot` consulta dados reais de produção no host Linux sem copiar
    SQLite nem acoplar imports Python;
  - API e MCP ficam sempre sincronizados no mesmo repositório e versão;
  - A API `/api/v1/*` fica pronta para futuros clientes (bot Telegram, scripts
    de reconciliação, integrações Open Finance);
  - Separação limpa de responsabilidades: Midas calcula e serve dados; MCP
    adapta para agentes; `midas-copilot` guarda método, teses e diário.
- **Negativas:**
  - Exige configurar `MIDAS_API_TOKEN` no servidor e `MIDAS_API_URL` +
    `MIDAS_API_TOKEN` na máquina do agente;
  - Pequena sobrecarga de rede HTTP por consulta (irrelevante para uso pessoal).
