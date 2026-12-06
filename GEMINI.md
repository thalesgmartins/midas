# Agent Guidelines for Python Code Quality — Midas

This document defines the engineering and Python quality standards for the
**Midas** repository. These rules MUST be followed by all AI coding agents and
contributors.

## Project Architecture & Documentation

Before changing domain logic, database schemas, or API contracts, read the
project documentation under `docs/`:

- `docs/README.md` — index of architecture docs and ADRs
- `docs/arquitetura/padroes-e-convencoes.md` — layering, pure services, HTMX,
  SQLite/Alembic, and Ward-style audit conventions
- `docs/api-v1-contrato.md` — stable JSON contract consumed by the MCP server
  and `midas-copilot` (never make breaking changes to `/api/v1/*` without
  updating the contract and ADR)
- `docs/arquitetura/adrs/` — Architectural Decision Records (personal-use,
  SQLite, in-process jobs, CVM/FNet, API v1 + MCP)

## Core Engineering Principles

All code MUST be clean, maintainable, and well-optimized:

- Maximize algorithmic efficiency (memory and runtime) without sacrificing
  clarity.
- Reuse code cleanly (DRY) and avoid speculative abstractions or technical debt
  beyond what solves the problem for a single-user personal platform.
- Prefer small, well-maintained standard or declared libraries over reinventing
  complex logic from scratch.
- Keep pure financial calculation modules (`rebalance`, `valuation`, `metrics`,
  `ledger`) decoupled from SQLModel/FastAPI so they remain deterministic and
  trivially testable.
- Follow the **Precision Chiaroscuro** UI system on Jinja2/HTMX templates and
  `app/web/static/css/midas.css` (editorial high-contrast dark, `.pc-frame`,
  `.pc-kicker`, `.pc-btn-primary`, `.pc-memory` native disclosures, zero blur,
  zero mobile horizontal overflow).

## Preferred Tools

- Use `.venv/bin/pip` (or `uv` optionally) for Python package and `.venv`
  management.
- Use `orjson` for JSON serialization/deserialization.
- Use `polars` instead of `pandas` for tabular transformations whenever a
  library boundary does not mandate `pandas` (wrap `yfinance` outputs at the
  edge).
- Use `httpx` for external HTTP integrations with explicit timeouts.
- Use `logging` (`logger.error`, `logger.warning`, `logger.info`) instead of
  `print`.
- For SQLite / SQLModel schemas:
  - Keep tables normalized unless explicitly requested otherwise.
  - Use appropriate column types (`date`, `datetime`, `float`, `StrEnum`).
  - Always create an Alembic migration under `alembic/versions/` for schema
    changes.

## Code Style and Formatting

- **MUST** use meaningful, descriptive variable and function names.
- **MUST** follow PEP 8 style guidelines.
- **MUST** use 4 spaces for indentation (never tabs).
- **NEVER** use emoji or unicode that emulates emoji (e.g. checkmarks/crosses)
  in code, except when explicitly testing multibyte characters.
- Use `snake_case` for functions/variables, `PascalCase` for classes, and
  `UPPER_CASE` for constants.
- Limit line length to 88 characters (Ruff formatter standard).
- **MUST** avoid redundant comments that merely restate obvious code.
- **MUST** avoid comments that leak prompt text or instructions.

## Documentation

- **MUST** include Google-style docstrings for all public functions, classes,
  and methods.
- **MUST** document function parameters (`Args:`), return values (`Returns:`),
  and exceptions raised (`Raises:`).
- Keep docstrings and `docs/` up to date when changing behavior or contracts.

Example docstring:

```python
def calculate_total(items: list[dict[str, float]], tax_rate: float = 0.0) -> float:
    """Calculate the total cost of items including tax.

    Args:
        items: List of item dictionaries with 'price' keys.
        tax_rate: Tax rate as decimal (e.g., 0.08 for 8%).

    Returns:
        Total cost including tax.

    Raises:
        ValueError: If items is empty or tax_rate is negative.
    """
```

## Type Hints

- **MUST** use type hints for all function signatures (parameters and return
  values).
- **NEVER** use `Any` unless strictly unavoidable at a third-party boundary.
- **MUST** run `mypy` and resolve all type errors.
- Use modern union syntax (`T | None`).

## Error Handling

- **NEVER** silently swallow exceptions without logging.
- **NEVER** use bare `except:` clauses.
- **MUST** catch specific exception types rather than broad `Exception`.
- **MUST** use context managers (`with` statements) for resource cleanup.
- Provide clear, actionable error messages.

## Function Design

- **MUST** keep functions focused on a single responsibility.
- **NEVER** use mutable objects (lists, dicts) as default argument values.
- Limit function parameters to 5 or fewer (group inputs in a dataclass or
  dependency object when needed).
- Return early to reduce nesting.

## Class Design

- **MUST** keep classes focused on a single responsibility.
- **MUST** keep `__init__` simple; avoid complex logic.
- Use `dataclass` (prefer `frozen=True` for value objects) for simple data
  containers.
- Prefer composition over inheritance.
- Use `@property` for lightweight computed attributes.

## Testing

- **MUST** write unit tests for all new functions, classes, and API endpoints.
- **MUST** mock external dependencies (network APIs, external services, clocks
  when needed).
- **MUST** use `pytest` as the testing framework.
- **NEVER** run generated tests without saving them as discrete files under
  `tests/`.
- Follow the Arrange-Act-Assert pattern.
- Do not commit commented-out tests.

## Imports and Dependencies

- **MUST** avoid wildcard imports (`from module import *`).
- **MUST** declare all direct dependencies in `pyproject.toml` (use optional
  dependency groups like `[dev]` or `[mcp]` for non-core runtimes).
- Organize imports: standard library, third-party, local imports (enforced by
  Ruff rule `I`).

## Python Best Practices

- **NEVER** use mutable default arguments.
- **MUST** use context managers (`with`) for files, DB sessions, and HTTP
  clients.
- **MUST** use `is` / `is not` when comparing with `None`, `True`, or `False`.
- **MUST** use f-strings for string formatting.
- Prefer list comprehensions, generator expressions, and `enumerate()`.

## Security

- **NEVER** store secrets, API keys, tokens, or personal emails in code. Store
  them only in `.env` (documented with placeholders in `.env.example`).
- Ensure `.env` remains in `.gitignore`.
- **NEVER** pass API keys or tokens in URL query strings; use HTTP headers.
- **NEVER** log sensitive information (tokens, passwords, cookies, PII).
- Use `hmac.compare_digest` for secret/token comparisons.

## Version Control

- **MUST** write clear, descriptive commit messages (Conventional Commits).
- **NEVER** commit commented-out code, debug `print` statements, or
  breakpoints.
- **NEVER** commit credentials or personal portfolio data (`data/midas.db`,
  `data/carteira.csv`).

## Quality Tooling

- **MUST** use `ruff check` and `ruff format` (replaces Black, isort, flake8).
- **MUST** use `mypy --strict app` for static type checking.
- Use `.venv/bin/pip` (or `uv` optionally) for package and virtual environment
  management.
- Use `pytest` for unit and integration testing.

## Before Committing

- [ ] All tests pass (`.venv/bin/pytest -q`)
- [ ] Strict type checking passes (`.venv/bin/mypy --strict app`)
- [ ] Linter and formatter pass (`.venv/bin/ruff check .` and `.venv/bin/ruff format --check .`)
- [ ] All new public symbols have Google-style docstrings and type hints
- [ ] No commented-out code, debug statements, or hardcoded credentials
- [ ] Contract/ADR docs in `docs/` updated if public API or schema changed

---

**Remember:** Prioritize clarity, mathematical auditability, and
maintainability over cleverness.
