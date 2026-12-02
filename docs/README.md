# Documentação Técnica — Midas

Este diretório reúne os padrões de arquitetura, contratos de integração e
decisões técnicas (ADRs) do **Midas**.

## Arquitetura e Padrões
- [Padrões e Convenções Arquiteturais](arquitetura/padroes-e-convencoes.md)
- [Contrato da API v1 (`/api/v1/*`) e Tools MCP](api-v1-contrato.md)

## ADRs
- [ADR 001 — SQLite para uso pessoal](arquitetura/adrs/001-sqlite-uso-pessoal.md)
- [ADR 002 — Jobs em background com ThreadPoolExecutor e agendador in-process](arquitetura/adrs/002-jobs-background-e-agendador.md)
- [ADR 003 — Monitoramento oficial via CVM (IPE) + B3 Fundos.NET com IA opcional](arquitetura/adrs/003-fontes-oficiais-cvm-fnet.md)
- [ADR 004 — API JSON v1 (`/api/v1/*`) e Servidor MCP fino](arquitetura/adrs/004-api-v1-e-mcp.md)

## Análises Técnicas
- [Análise Aprofundada do Projeto Midas — Arquitetura, Cálculos, UI/UX, B3 e Conformidade](analise-aprofundada.md)
