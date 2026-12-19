"""Testes da Onda S7-3: ai_provider (colab-manager + Gemini), batch CVM e briefing."""

from __future__ import annotations

import asyncio
import io
import sqlite3
import zipfile
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import patch

import httpx
import orjson
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.core import config
from app.database.models import (
    Asset,
    AssetClass,
    AssetType,
    DailyBriefing,
    MarketEvent,
)
from app.database.session import engine
from app.main import app
from app.mcp_server import MidasAPIClient, MidasClientConfig, build_mcp_server
from app.services import ai_provider, briefing, events, jobs, scheduler


def test_resolve_llm_base_url_swarm_e_strip_think_tags() -> None:
    """Valida reescrita de localhost para Docker Swarm e limpeza de <think>."""
    # Override explícito vence
    assert (
        ai_provider.resolve_llm_base_url(
            "http://127.0.0.1:11434/v1",
            "http://colab-manager:8000",
            "https://proxy.internal/v1/",
        )
        == "https://proxy.internal/v1"
    )
    # 127.0.0.1 / localhost reescrito para hostname não-local do manager
    assert (
        ai_provider.resolve_llm_base_url(
            "http://127.0.0.1:11434/v1",
            "http://colab-manager:8000",
        )
        == "http://colab-manager:11434/v1"
    )
    assert (
        ai_provider.resolve_llm_base_url(
            "http://localhost:18080/v1",
            "https://colab.interno.lan",
        )
        == "http://colab.interno.lan:18080/v1"
    )
    # Host remoto não é reescrito
    assert (
        ai_provider.resolve_llm_base_url(
            "https://tunnel.trycloudflare.com/v1",
            "http://colab-manager:8000",
        )
        == "https://tunnel.trycloudflare.com/v1"
    )

    raw = "<think>Raciocínio longo...\nlinha 2</think>\n  Resposta final limpa.  "
    assert ai_provider.strip_think_tags(raw) == "Resposta final limpa."
    assert ai_provider.strip_think_tags("Antes <think>cortado") == "Antes"


def test_colab_batch_session_start_chat_e_stop_garantido_em_erro(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Garante start, Bearer auth, strip_think em chat e stop sempre no finally."""
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.url.path == "/api/presets/midas-batch-l4/start":
            assert request.headers.get("Authorization") == "Bearer segredo-colab"
            body = orjson.loads(request.content)
            assert body["wait"] is True
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "session_name": "sess-l4-01",
                        "openai_base_url": "http://127.0.0.1:11434/v1",
                        "model": "qwen3:14b",
                    }
                ),
            )
        if request.url.path == "/v1/chat/completions":
            assert request.url.host == "colab-manager"
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": (
                                        "<think>analisando...</think>\n"
                                        '{"sentiment": "positivo", '
                                        '"summary": "Lucro subiu 12%."}'
                                    )
                                }
                            }
                        ]
                    }
                ),
            )
        if request.url.path == "/api/sessions/sess-l4-01/stop":
            return httpx.Response(200, content=orjson.dumps({"stopped": True}))
        return httpx.Response(404)

    monkeypatch.setattr(config, "COLAB_MANAGER_URL", "http://colab-manager:8000")
    monkeypatch.setattr(config, "COLAB_MANAGER_API_KEY", "segredo-colab")
    monkeypatch.setattr(config, "COLAB_MANAGER_PRESET", "midas-batch-l4")
    monkeypatch.setattr(config, "COLAB_MANAGER_LLM_BASE_URL", "")
    monkeypatch.setattr(config, "COLAB_MANAGER_TIMEOUT_SEC", 300)

    transport = httpx.MockTransport(handler)
    with ai_provider.colab_batch_session(transport=transport) as sess:
        assert sess is not None
        out = sess.chat_json("sys", "user")
        assert out == {"sentiment": "positivo", "summary": "Lucro subiu 12%."}

    assert [u for _, u in calls] == [
        "http://colab-manager:8000/api/presets/midas-batch-l4/start",
        "http://colab-manager:11434/v1/chat/completions",
        "http://colab-manager:8000/api/sessions/sess-l4-01/stop",
    ]

    # Stop deve rodar mesmo se código interno falhar
    calls.clear()
    with (
        pytest.raises(RuntimeError, match="erro interno"),
        ai_provider.colab_batch_session(transport=transport) as sess2,
    ):
        assert sess2 is not None
        raise RuntimeError("erro interno")
    assert calls[-1][1].endswith("/api/sessions/sess-l4-01/stop")


def test_colab_v030_reused_nao_encerra_sessao_e_nao_vaza_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Alinhamento colab-manager v0.3.0: reused=True preserva sessão e separa auth."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/api/presets/ollama-l4-batch/start":
            assert request.headers.get("Authorization") == "Bearer chave-manager"
            body = orjson.loads(request.content)
            assert body["reuse_if_running"] is True
            assert body["stop_on_error"] is True
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "session_name": "l4-batch",
                        "local_port": 11434,
                        "ollama_model": "qwen3:14b",
                        "reused": True,
                    }
                ),
            )
        if request.url.path == "/v1/chat/completions":
            # Não deve vazar COLAB_MANAGER_API_KEY para o proxy Ollama
            assert request.headers.get("Authorization") == "Bearer ollama"
            # Deve enviar Host local para evitar 403 DNS-rebinding do Ollama no Swarm
            assert request.headers.get("Host") == "127.0.0.1:11434"
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {"choices": [{"message": {"content": "Resumo ok."}}]}
                ),
            )
        if request.url.path == "/api/colab/auth":
            assert request.headers.get("Authorization") == "Bearer chave-manager"
            return httpx.Response(
                200,
                content=orjson.dumps(
                    {
                        "status": "authenticated",
                        "auth_mode": "oauth2",
                        "ssh_key_found": True,
                    }
                ),
            )
        return httpx.Response(404)

    monkeypatch.setattr(config, "COLAB_MANAGER_URL", "http://192.168.3.80:8090")
    monkeypatch.setattr(config, "COLAB_MANAGER_API_KEY", "chave-manager")
    monkeypatch.setattr(config, "COLAB_MANAGER_PRESET", "ollama-l4-batch")
    monkeypatch.setattr(config, "COLAB_MANAGER_LLM_BASE_URL", "")
    monkeypatch.setattr(config, "COLAB_MANAGER_TIMEOUT_SEC", 300)

    transport = httpx.MockTransport(handler)
    with ai_provider.colab_batch_session(transport=transport) as sess:
        assert sess is not None
        assert sess.reused is True
        assert sess.model == "qwen3:14b"
        assert sess.llm_base_url == "http://192.168.3.80:11434/v1"
        assert sess.chat_text("sys", "user") == "Resumo ok."

    # Como reused=True, NÃO deve chamar /stop
    assert "/api/sessions/l4-batch/stop" not in calls

    auth_info = ai_provider.check_colab_auth(transport=transport)
    assert auth_info is not None
    assert auth_info["status"] == "authenticated"


def test_ai_provider_fallback_automatico_para_gemini(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Quando colab-manager falha, faz fallback transparente para Gemini REST."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "colab-manager" in str(request.url):
            return httpx.Response(503, content=b"GPU ocupada")
        assert request.headers.get("x-goog-api-key") == "gem-test-key"
        return httpx.Response(
            200,
            content=orjson.dumps(
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": (
                                            '{"sentiment": "neutro", '
                                            '"summary": "Comunicado padrão."}'
                                        )
                                    }
                                ]
                            }
                        }
                    ]
                }
            ),
        )

    monkeypatch.setattr(config, "COLAB_MANAGER_URL", "http://colab-manager:8000")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "gem-test-key")
    monkeypatch.setattr(config, "GEMINI_MODEL", "gemini-2.5-flash-lite")

    transport = httpx.MockTransport(handler)
    res = ai_provider.generate_json_with_meta(
        "sys",
        "user",
        transport=transport,
    )
    assert res is not None
    assert res.provider == "gemini"
    assert res.data["sentiment"] == "neutro"
    assert len(seen) == 2


def test_extract_document_text_xml_html_zip_e_pdf_graceful() -> None:
    """Extrai texto limpo de XML, HTML e ZIP; PDF sem pypdf retorna string vazia."""
    xml_raw = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b"<Doc><Titulo>Fato Relevante</Titulo>"
        b"<Texto>Distribuicao de R$ 1,20 por cota.</Texto></Doc>"
    )
    xml_txt = events.extract_document_text(xml_raw)
    assert "Fato Relevante" in xml_txt
    assert "Distribuicao de R$ 1,20 por cota." in xml_txt

    html_raw = (
        b"<html><head><style>body{color:#000}</style>"
        b"<script>alert(1)</script></head>"
        b"<body><h1>Relatorio Gerencial</h1><p>Vacancia caiu para 3%.</p></body></html>"
    )
    html_txt = events.extract_document_text(html_raw)
    assert "Relatorio Gerencial" in html_txt
    assert "Vacancia caiu para 3%." in html_txt
    assert "alert(1)" not in html_txt

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("relatorio.html", html_raw)
    assert "Vacancia caiu para 3%." in events.extract_document_text(buf.getvalue())

    # PDF sem pypdf instalado não quebra o pipeline
    pdf_txt = events.extract_document_text(b"%PDF-1.7\n1 0 obj\nendobj\n")
    assert isinstance(pdf_txt, str)


def test_summarize_pending_events_batch_sessao_unica_e_scheduler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resume lote priorizando Fato Relevante com 1 sessão colab e notifica Telegram."""
    with Session(engine) as session:
        now = datetime.now(UTC)
        ev_aviso = MarketEvent(
            protocol="CVM-AV-1",
            ticker="BBAS3",
            company_name="Banco do Brasil",
            category="Aviso aos Acionistas",
            subject="JCP trimestral",
            published_at=date(2026, 12, 15),
            document_url="https://rad.cvm.gov.br/ENET/aviso.xml",
            created_at=now,
        )
        ev_fr = MarketEvent(
            protocol="CVM-FR-1",
            ticker="HGLG11",
            company_name="Pátria Log",
            category="Fato Relevante",
            subject="Compra de galpão logístico",
            published_at=date(2026, 12, 16),
            document_url="https://rad.cvm.gov.br/ENET/fr.xml",
            created_at=now,
        )
        session.add(ev_aviso)
        session.add(ev_fr)
        session.commit()

    monkeypatch.setattr(config, "COLAB_MANAGER_URL", "http://colab-manager:8000")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")

    start_calls = 0
    stop_calls = 0
    chat_tickers: list[str] = []

    class _FakeColabSession:
        model = "qwen3:14b"

        def chat_json(
            self,
            _sys: str,
            user_prompt: str,
            *,
            temperature: float = 0.2,
            max_tokens: int = 1200,
        ) -> dict[str, object]:
            _ = (temperature, max_tokens)
            for line in user_prompt.splitlines():
                if line.startswith("Ticker: "):
                    chat_tickers.append(line.split(": ", 1)[1].strip())
            assert "Trecho extraído" in user_prompt
            return {
                "sentiment": "positivo",
                "summary": "Impacto operacional positivo no médio prazo.",
            }

        def chat_text(self, *_args: object, **_kwargs: object) -> str:
            return "{}"

    from contextlib import contextmanager

    @contextmanager
    def _fake_batch_ctx(transport: object = None):  # type: ignore[no-untyped-def]
        nonlocal start_calls, stop_calls
        _ = transport
        start_calls += 1
        try:
            yield _FakeColabSession()  # type: ignore[misc]
        finally:
            stop_calls += 1

    notified_protocols: list[str] = []

    def _fake_notify(ev: MarketEvent) -> bool:
        notified_protocols.append(ev.protocol)
        return True

    with (
        patch.object(ai_provider, "colab_batch_session", _fake_batch_ctx),
        patch.object(
            events,
            "fetch_event_document",
            return_value=b"<Doc><Fato>Expansao de ABL em 15%.</Fato></Doc>",
        ),
        patch.object(events, "notify_telegram", side_effect=_fake_notify),
        Session(engine) as session,
    ):
        stats = events.summarize_pending_events_batch(session, max_events=10)

    assert stats == {"pending": 2, "summarized": 2, "notified": 1, "failed": 0}
    assert start_calls == 1
    assert stop_calls == 1
    assert chat_tickers == ["HGLG11", "BBAS3"]  # Fato Relevante priorizado
    assert notified_protocols == ["CVM-FR-1"]

    # Valida janelas 12h/18h BRT do scheduler
    jobs.reset_all()
    window_runs: dict[str, date] = {}
    triggered: list[str] = []

    def _fake_trigger(name: str, _fn: object, _msg: str) -> jobs.JobState:
        triggered.append(name)
        return jobs.JobState(name=name, status="running")

    with patch("app.services.scheduler.jobs.trigger", side_effect=_fake_trigger):
        dt_12 = datetime(2026, 12, 16, 12, 5, tzinfo=scheduler.BRT)
        assert (
            scheduler.trigger_intraday_ai_batch(dt_12, window_runs) == "events_ai_12h"
        )
        assert scheduler.trigger_intraday_ai_batch(dt_12, window_runs) is None
        dt_18 = datetime(2026, 12, 16, 18, 10, tzinfo=scheduler.BRT)
        assert (
            scheduler.trigger_intraday_ai_batch(dt_18, window_runs) == "events_ai_18h"
        )
        dt_sat = datetime(2026, 12, 19, 12, 5, tzinfo=scheduler.BRT)
        assert scheduler.trigger_intraday_ai_batch(dt_sat, window_runs) is None

    assert triggered == ["events_ai", "events_ai"]


def test_alembic_0012_daily_briefing_upgrade_downgrade(tmp_path: Path) -> None:
    """Migração 0012 cria tabela dailybriefing com índice único e reverte."""
    db_file = tmp_path / "mig_0012.db"
    db_url = f"sqlite:///{db_file}"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)

    with patch("app.core.config.DATABASE_URL", db_url):
        command.upgrade(cfg, "0011_sprint6_hierarchy_and_decision_snapshot")
        command.upgrade(cfg, "0012_sprint7_daily_briefing")

        with sqlite3.connect(db_file) as conn:
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(dailybriefing)").fetchall()
            }
            indexes = {
                row[1]
                for row in conn.execute("PRAGMA index_list(dailybriefing)").fetchall()
            }
        assert {
            "id",
            "ref_date",
            "summary_md",
            "highlights_json",
            "provider",
            "model",
            "sent_telegram",
            "created_at",
        }.issubset(cols)
        assert "ix_dailybriefing_ref_date" in indexes

        command.downgrade(cfg, "0011_sprint6_hierarchy_and_decision_snapshot")
        with sqlite3.connect(db_file) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        assert "dailybriefing" not in tables


def test_daily_briefing_context_geracao_ui_api_v1_e_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Valida DailyBriefing (geração, Telegram, dashboard, /importar, v1 e MCP)."""
    with Session(engine) as session:
        cls = AssetClass(
            name="Ações", target_pct=100.0, band_down_pp=5.0, band_up_pp=5.0
        )
        session.add(cls)
        session.flush()
        assert cls.id is not None
        session.add(
            Asset(
                ticker="ITUB4",
                asset_class_id=cls.id,
                asset_type=AssetType.ACAO,
                segment="Bancos",
                quantity=100.0,
                avg_price=30.0,
                current_price=35.0,
                weight=3.0,
            )
        )
        session.add(
            MarketEvent(
                protocol="CVM-ITUB-1",
                ticker="ITUB4",
                company_name="Itaú Unibanco",
                category="Fato Relevante",
                subject="Pagamento de dividendos",
                published_at=date(2026, 12, 16),
                document_url="https://rad.cvm.gov.br/ENET/itub.xml",
                created_at=datetime.now(UTC),
            )
        )
        session.commit()

        ctx = briefing.build_briefing_context(session, ref_date=date(2026, 12, 16))
        assert ctx["ref_date"] == "2026-12-16"
        assert float(ctx["snapshot"]["total_brl"]) == pytest.approx(3500.0)  # type: ignore[index,arg-type]

        monkeypatch.setattr(config, "GEMINI_API_KEY", "gem-key")
        monkeypatch.setattr(config, "COLAB_MANAGER_URL", "")
        monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "tg-bot")
        monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "123456")

        ai_payload = ai_provider.AIJsonResponse(
            data={
                "summary_md": (
                    "Carteira com aderência de 100% e posição em ITUB4 consolidada."
                ),
                "highlights": [
                    "Aderência em 100,0% sem classes fora da banda.",
                    "Evento relevante recente em ITUB4 monitorado.",
                ],
            },
            provider="colab-manager",
            model="qwen3:14b",
        )
        with (
            patch.object(
                ai_provider, "generate_json_with_meta", return_value=ai_payload
            ),
            patch.object(briefing, "_send_briefing_telegram", return_value=True),
        ):
            row = briefing.generate_daily_briefing(
                session,
                send_telegram=True,
                ref_date=date(2026, 12, 16),
            )
            assert row is not None
            assert row.provider == "colab-manager"
            assert row.model == "qwen3:14b"
            assert row.sent_telegram is True
            assert len(session.exec(select(DailyBriefing)).all()) == 1

    with TestClient(app) as client:
        dash = client.get("/")
        assert dash.status_code == 200
        assert 'id="daily-briefing"' in dash.text
        assert "BRIEFING DIÁRIO" in dash.text
        assert "colab-manager · qwen3:14b" in dash.text
        assert "Carteira com aderência de 100%" in dash.text

        imp = client.get("/importar")
        assert imp.status_code == 200
        assert 'id="briefing-ia"' in imp.text
        assert "Atualizar briefing" in imp.text

        api_resp = client.get("/api/v1/portfolio/briefing")
        assert api_resp.status_code == 200
        body = api_resp.json()
        assert body["has_briefing"] is True
        assert body["briefing"]["ref_date"] == "2026-12-16"
        assert body["briefing"]["provider"] == "colab-manager"
        assert len(body["briefing"]["highlights"]) == 2

        # MCP tool midas_daily_briefing encaminha GET /api/v1/portfolio/briefing
        def mcp_handler(request: httpx.Request) -> httpx.Response:
            r = client.get(request.url.path)
            return httpx.Response(r.status_code, content=r.content)

        mcp_client = MidasAPIClient(
            cfg=MidasClientConfig(base_url="https://midas.test"),
            transport=httpx.MockTransport(mcp_handler),
        )
        from mcp.types import CallToolResult

        server = build_mcp_server(client=mcp_client)
        tool_res = asyncio.run(server.call_tool("midas_daily_briefing", {}))
        assert isinstance(tool_res, CallToolResult)
        assert not tool_res.is_error
        assert tool_res.structured_content is not None
        assert tool_res.structured_content["briefing"]["provider"] == "colab-manager"
