"""Engine, sessões e migrações do banco de dados."""

import sqlite3
from collections.abc import Iterator

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.core.config import BASE_DIR, DATA_DIR, DATABASE_URL

SQLITE_BUSY_TIMEOUT_MS = 30_000


def _configure_sqlite_pragmas(dbapi_conn: object, _connection_record: object) -> None:
    """Ativa modo WAL, busy_timeout e chaves estrangeiras em conexões SQLite."""
    if not isinstance(dbapi_conn, sqlite3.Connection):
        return
    cursor = dbapi_conn.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


def _build_engine() -> Engine:
    if DATABASE_URL.startswith("sqlite"):
        if ":memory:" in DATABASE_URL:
            return create_engine(
                DATABASE_URL,
                connect_args={"check_same_thread": False},
                poolclass=StaticPool,
            )
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        eng = create_engine(
            DATABASE_URL,
            connect_args={"check_same_thread": False, "timeout": 30.0},
        )
        event.listen(eng, "connect", _configure_sqlite_pragmas)
        return eng
    return create_engine(DATABASE_URL)


engine = _build_engine()


def create_all() -> None:
    """Cria as tabelas direto pelos modelos (usado nos testes)."""
    from app.database import models  # noqa: F401

    SQLModel.metadata.create_all(engine)


def run_migrations() -> None:
    """Aplica as migrações pendentes do Alembic (``alembic upgrade head``)."""
    from alembic import command
    from alembic.config import Config

    command.upgrade(Config(str(BASE_DIR / "alembic.ini")), "head")


def get_session() -> Iterator[Session]:
    """Dependência do FastAPI que fornece uma sessão por requisição.

    Returns:
        Resultado da operação.
    """
    with Session(engine) as session:
        yield session
