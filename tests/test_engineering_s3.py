"""Testes unitários e de integração de engenharia, performance e segurança (S3-T6)."""

from __future__ import annotations

import io
import os
import time
import zipfile
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import orjson
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core import auth
from app.database.models import Asset, AssetClass, PricePoint
from app.database.session import engine
from app.main import app
from app.services import analytics, benchmarks, fundamentals, http_client, jobs


def _build_cvm_zip_bytes(year: int, cnpj: str, vpa: str) -> bytes:
    csv_body = "\n".join(
        [
            "CNPJ_Fundo_Classe;Data_Referencia;Versao;Valor_Patrimonial_Cotas",
            f"{cnpj};{year}-11-01;1;{vpa}",
        ]
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            f"inf_mensal_fii_complemento_{year}.csv", csv_body.encode("latin-1")
        )
    return buf.getvalue()


def test_risk_report_cache_hit_e_invalidacao_automatica() -> None:
    """Cache em memória evita recomputar bootstrap e invalida após mutação."""
    analytics.clear_risk_cache()

    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0, sort_order=1)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None

        asset = Asset(
            ticker="BBAS3",
            asset_class_id=cls.id,
            quantity=10.0,
            avg_price=20.0,
            current_price=22.0,
        )
        session.add(asset)
        start = date(2026, 1, 1)
        px = 20.0
        for i in range(30):
            px *= 1.01 if i % 2 == 0 else 0.992
            session.add(
                PricePoint(
                    ticker="BBAS3",
                    ref_date=start + timedelta(days=i),
                    close=round(px, 4),
                )
            )
        session.commit()

        with patch(
            "app.services.analytics._compute_risk_report",
            wraps=analytics._compute_risk_report,
        ) as spy_compute:
            r1 = analytics.build_risk_report(session)
            r2 = analytics.build_risk_report(session)
            assert spy_compute.call_count == 1
            assert r1.has_history is True
            assert r2.portfolio_vol_pct == r1.portfolio_vol_pct

            # Mutação no preço do ativo invalida instantaneamente o cache
            asset.current_price = 25.0
            session.add(asset)
            session.commit()
            r3 = analytics.build_risk_report(session)
            assert spy_compute.call_count == 2
            assert r3.total_value == 250.0

            # Novo PricePoint também invalida instantaneamente o cache
            session.add(
                PricePoint(
                    ticker="BBAS3",
                    ref_date=start + timedelta(days=35),
                    close=24.0,
                )
            )
            session.commit()
            analytics.build_risk_report(session)
            assert spy_compute.call_count == 3


def test_http_get_with_retry_recupera_erros_transitorios_e_nao_reexecuta_404() -> None:
    """Retry recupera 503/429/Timeout e não repete 404."""
    calls = {"n": 0}

    def transient_handler(_req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503)
        if calls["n"] == 2:
            raise httpx.ReadTimeout("timeout simulado")
        return httpx.Response(200, content=b"ok")

    with httpx.Client(transport=httpx.MockTransport(transient_handler)) as client:
        resp = http_client.get_with_retry(
            client, "https://example.test/api", max_retries=2, base_delay=0.0
        )
    assert resp.status_code == 200
    assert calls["n"] == 3

    calls_404 = {"n": 0}

    def not_found_handler(_req: httpx.Request) -> httpx.Response:
        calls_404["n"] += 1
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(not_found_handler)) as client:
        resp404 = http_client.get_with_retry(
            client, "https://example.test/missing", max_retries=2, base_delay=0.0
        )
    assert resp404.status_code == 404
    assert calls_404["n"] == 1

    # BCB SGS recupera de 502 transitório
    bcb_calls = {"n": 0}

    def bcb_flaky(_req: httpx.Request) -> httpx.Response:
        bcb_calls["n"] += 1
        if bcb_calls["n"] == 1:
            return httpx.Response(502)
        return httpx.Response(
            200,
            content=orjson.dumps([{"data": "02/01/2026", "valor": "0.05"}]),
        )

    pts = benchmarks.fetch_bcb_series(
        benchmarks.BCB_SGS_CDI,
        date(2026, 1, 1),
        date(2026, 1, 5),
        transport=httpx.MockTransport(bcb_flaky),
    )
    assert len(pts) == 1
    assert bcb_calls["n"] == 2


def test_cvm_fii_vpa_disk_cache_ttl_hit_e_expiracao(tmp_path: Path) -> None:
    """Cache TTL em disco evita re-download dentro de 12h e renova após expirar."""
    from app.services.events import FII_TICKER_CNPJ

    gare_cnpj = FII_TICKER_CNPJ["GARE11"]
    zip_v1 = _build_cvm_zip_bytes(2026, gare_cnpj, "9.15")
    zip_v2 = _build_cvm_zip_bytes(2026, gare_cnpj, "9.45")
    http_calls = {"n": 0}

    def cvm_handler(req: httpx.Request) -> httpx.Response:
        if "inf_mensal_fii_2026.zip" in str(req.url):
            http_calls["n"] += 1
            return httpx.Response(
                200, content=zip_v1 if http_calls["n"] == 1 else zip_v2
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(cvm_handler)
    with patch("app.core.config.DATA_DIR", tmp_path):
        # 1ª chamada: baixa da rede e grava no cache em disco
        m1 = fundamentals.fetch_cvm_fii_vpa_map(
            year=2026, transport=transport, use_disk_cache=True
        )
        assert m1["GARE11"] == 9.15
        assert http_calls["n"] == 1
        cache_file = tmp_path / ".cache" / "inf_mensal_fii_2026.zip"
        assert cache_file.is_file()

        # 2ª chamada dentro do TTL: serve direto do disco (0 novos requests)
        m2 = fundamentals.fetch_cvm_fii_vpa_map(
            year=2026, transport=transport, use_disk_cache=True
        )
        assert m2["GARE11"] == 9.15
        assert http_calls["n"] == 1

        # Expira o mtime (> 12h) -> baixa versão atualizada
        expired = time.time() - (fundamentals.CVM_CACHE_TTL_SECONDS + 60)
        os.utime(cache_file, (expired, expired))
        m3 = fundamentals.fetch_cvm_fii_vpa_map(
            year=2026, transport=transport, use_disk_cache=True
        )
        assert m3["GARE11"] == 9.45
        assert http_calls["n"] == 2


def test_security_headers_csrf_origin_e_health_jobs() -> None:
    """Valida headers de segurança, CSRF 403 (OAuth) e jobs em /api/v1/health."""
    jobs.reset_all()
    jobs.trigger("quotes", lambda _s, _p: "16 cotações atualizadas.", "Iniciando...")
    # Aguarda conclusão da thread trivial
    for _ in range(50):
        if jobs.get_state("quotes").status == "done":
            break
        time.sleep(0.01)

    with TestClient(app) as client:
        r_health = client.get("/api/v1/health")
        assert r_health.status_code == 200
        assert r_health.headers["X-Content-Type-Options"] == "nosniff"
        assert r_health.headers["X-Frame-Options"] == "SAMEORIGIN"
        assert r_health.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"

        body = r_health.json()
        assert "jobs" in body
        assert body["jobs"]["quotes"]["status"] == "done"
        assert "16 cotações" in body["jobs"]["quotes"]["message"]
        assert body["jobs"]["quotes"]["finished_at"] is not None

        # Com OAuth ativo, mutações com Origin/Referer externo retornam 403
        with (
            patch("app.core.config.TESTING", False),
            patch("app.core.config.GOOGLE_CLIENT_ID", "gid-test"),
            patch("app.core.config.GOOGLE_CLIENT_SECRET", "gsec-test"),
            patch("app.core.config.SECRET_KEY", "s" * 32),
            patch("app.core.config.ALLOWED_EMAILS", {"dono@example.com"}),
            patch("app.core.config.MIDAS_API_TOKEN", "tok-test-123"),
        ):
            cookie = auth.create_session_token(
                auth.SessionUser(email="dono@example.com", name="Dono")
            )
            client.cookies.set(auth.SESSION_COOKIE_NAME, cookie)

            evil_origin = client.post(
                "/metas",
                data={},
                headers={"Origin": "https://evil.example"},
            )
            assert evil_origin.status_code == 403
            assert evil_origin.headers["X-Content-Type-Options"] == "nosniff"

            evil_referer = client.post(
                "/metas",
                data={},
                headers={"Referer": "https://evil.example/attack"},
            )
            assert evil_referer.status_code == 403

            same_origin = client.post(
                "/metas",
                data={},
                headers={"Origin": "http://testserver"},
                follow_redirects=False,
            )
            assert same_origin.status_code == 303

            # /api/v1/* com Bearer é isento de CSRF Origin/Referer
            api_sim = client.post(
                "/api/v1/contributions/simulate",
                json={"amount": 100.0},
                headers={
                    "Authorization": "Bearer tok-test-123",
                    "Origin": "https://copilot.external",
                },
            )
            assert api_sim.status_code == 200
