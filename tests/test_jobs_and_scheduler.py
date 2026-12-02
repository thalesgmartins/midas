"""Testes de jobs em background, agendador de pregão e catálogo B3."""

import io
import sqlite3
import time
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import orjson
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.database.session import SQLITE_BUSY_TIMEOUT_MS, _configure_sqlite_pragmas
from app.main import app
from app.services import jobs
from app.services.b3_catalog import fetch_b3_liquid_universe
from app.services.scheduler import (
    BRT,
    is_b3_holiday,
    is_b3_trading_hours,
    trigger_next_daily_job,
)


def test_is_b3_trading_hours() -> None:
    """Valida horário de pregão, fins de semana e feriados nacionais da B3."""
    assert is_b3_trading_hours(datetime(2026, 11, 24, 11, 30, tzinfo=BRT)) is True
    assert is_b3_trading_hours(datetime(2026, 11, 24, 19, 0, tzinfo=BRT)) is False
    assert is_b3_trading_hours(datetime(2026, 11, 28, 11, 30, tzinfo=BRT)) is False
    # Natal e Sexta-feira Santa (2026-04-03) são feriados sem pregão
    assert is_b3_holiday(date(2026, 12, 25)) is True
    assert is_b3_holiday(date(2026, 4, 3)) is True
    assert is_b3_trading_hours(datetime(2026, 12, 25, 11, 30, tzinfo=BRT)) is False


def test_job_background_e_endpoint_polling() -> None:
    """Executa job em background e verifica progresso via endpoint de polling."""
    jobs.reset_all()

    def fake_job(_session: Session, on_progress: jobs.ProgressCallback) -> str:
        """Simula progresso em duas etapas."""
        on_progress(2, 4)
        time.sleep(0.05)
        on_progress(4, 4)
        return "4 itens concluidos"

    state = jobs.trigger("teste", fake_job, "Rodando...")
    assert state.status == "running"

    deadline = time.time() + 2.0
    while time.time() < deadline and jobs.get_state("teste").status == "running":
        time.sleep(0.02)

    done_state = jobs.get_state("teste")
    assert done_state.status == "done"
    assert done_state.done == 4
    assert done_state.pct == 100
    assert done_state.message == "4 itens concluidos"

    with TestClient(app) as client:
        resp = client.get("/jobs/teste")
        assert resp.status_code == 200
        assert resp.headers.get("HX-Refresh") == "true"
        assert "4 itens concluidos" in resp.text


def test_fetch_b3_liquid_universe_filtra_liquidez() -> None:
    """Valida: Fetch b3 liquid universe filtra liquidez."""
    payload = {
        "stocks": [
            {
                "stock": "PETR4",
                "type": "stock",
                "sector": "Energy Minerals",
                "volume": 1000000,
                "close": 38.0,
            },
            {
                "stock": "HGLG11",
                "type": "fund",
                "sector": None,
                "volume": 50000,
                "close": 140.0,
            },
            {
                "stock": "MICO3",
                "type": "stock",
                "sector": "Retail Trade",
                "volume": 100,
                "close": 1.0,
            },
        ]
    }
    fake_resp = io.BytesIO(orjson.dumps(payload))

    with patch("app.services.b3_catalog.urlopen", return_value=fake_resp):
        items = fetch_b3_liquid_universe()

    tickers = [t for t, *_ in items]
    assert "PETR4" in tickers
    assert "HGLG11" in tickers
    assert "MICO3" not in tickers


def test_trigger_next_daily_job_serializa_disparos_pos_19h() -> None:
    """Mesmo no boot às 23:49 BRT, dispara apenas 1 job diário por vez."""
    jobs.reset_all()
    now = datetime(2026, 12, 1, 23, 49, tzinfo=BRT)
    last_run: dict[str, date] = {}
    triggered: list[str] = []

    def fake_trigger(name: str, _fn: object, _msg: str) -> jobs.JobState:
        triggered.append(name)
        return jobs.JobState(name=name, status="running")

    with patch("app.services.scheduler.jobs.trigger", side_effect=fake_trigger):
        first = trigger_next_daily_job(now, last_run)
        assert first == "fundamentals"
        assert triggered == ["fundamentals"]

        # Enquanto fundamentals estiver rodando, nenhum outro job diário dispara
        with patch(
            "app.services.scheduler.jobs.get_state",
            side_effect=lambda n: jobs.JobState(
                name=n, status="running" if n == "fundamentals" else "idle"
            ),
        ):
            assert trigger_next_daily_job(now, last_run) is None

        # Quando terminar, libera apenas o próximo (screener)
        second = trigger_next_daily_job(now, last_run)
        assert second == "screener"
        assert triggered == ["fundamentals", "screener"]


def test_configure_sqlite_pragmas_ativa_wal_e_busy_timeout(tmp_path: Path) -> None:
    """Conexão SQLite em arquivo deve habilitar WAL, busy_timeout e foreign_keys."""
    db_file = tmp_path / "wal_test.db"
    conn = sqlite3.connect(db_file)
    try:
        _configure_sqlite_pragmas(conn, None)
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    finally:
        conn.close()

    assert str(mode).lower() == "wal"
    assert int(timeout) == SQLITE_BUSY_TIMEOUT_MS
    assert int(fk) == 1
