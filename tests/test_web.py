"""Testes de integração das rotas web e importação CSV."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app

SAMPLE_CSV = Path(__file__).resolve().parent.parent / "data" / "carteira_exemplo.csv"


def test_rotas_principais_respondem_200() -> None:
    """Valida: Rotas principais respondem 200."""
    with TestClient(app) as client:
        for url in (
            "/",
            "/estatisticas",
            "/risco",
            "/valuation",
            "/screener",
            "/eventos",
            "/aporte",
            "/metas",
            "/importar",
        ):
            response = client.get(url)
            assert response.status_code == 200


def test_importar_e_simular_aporte() -> None:
    """Valida: Importar e simular aporte."""
    with TestClient(app) as client:
        content = SAMPLE_CSV.read_bytes()
        upload = client.post(
            "/importar",
            files={"arquivo": ("carteira_exemplo.csv", content, "text/csv")},
        )
        assert upload.status_code == 200
        assert "7 ativos importados/atualizados." in upload.text

        stats = client.get("/estatisticas")
        assert "TAEE11" in stats.text
        assert "IVVB11" in stats.text

        sim = client.post("/aporte/simular", data={"valor": "400"})
        assert sim.status_code == 200
        assert "R$ 400,00" in sim.text


def test_ui_precision_chiaroscuro_mobile_memory_and_ctas() -> None:
    """Valida header h1, table-fixed/colgroup, pc-memory e CTAs Precision."""
    with TestClient(app) as client:
        content = SAMPLE_CSV.read_bytes()
        upload = client.post(
            "/importar",
            files={"arquivo": ("carteira_exemplo.csv", content, "text/csv")},
        )
        assert upload.status_code == 200

        dash = client.get("/")
        assert dash.status_code == 200
        assert "overflow-x-clip" in dash.text
        assert "h-9 py-0" in dash.text
        assert "h-12 py-0" in dash.text
        assert "R$ 1.500" in dash.text
        assert "pc-memory" in dash.text
        assert "Memória de cálculo" in dash.text
        assert "Dentro</span>" in dash.text

        stats = client.get("/estatisticas")
        assert stats.status_code == 200
        assert ">Minha Carteira</h1>" in stats.text
        assert "table-fixed" in stats.text
        assert "min-w-[980px]" in stats.text
        assert "<colgroup>" in stats.text

        val = client.get("/valuation")
        assert val.status_code == 200
        assert "pc-frame" in val.text
        assert "pc-kicker" in val.text
        assert "pc-memory" in val.text
        assert "Yield Alvo (Tijolo 10% · Papel 12,5%)" in val.text

        evol = client.get("/evolucao")
        assert evol.status_code == 200
        assert "Importar B3 / Conectar Pluggy" in evol.text
        assert "Registrar compras na Central de Aporte" in evol.text
        assert "pc-btn-primary" in evol.text
        assert "Comparativo de Mercado (CDI · IPCA · IBOV · IFIX)" in evol.text
        assert "Rf: Fallback 10,5% a.a." in evol.text
        assert "Memória de cálculo (Sharpe / Sortino &amp; Rf)" in evol.text

        # Painel de parâmetros RF agora fica em /metas?aba=ativos
        metas_ativos = client.get("/metas?aba=ativos")
        assert metas_ativos.status_code == 200
        assert "Parâmetros de Renda Fixa" in metas_ativos.text
        assert 'name="principal_cost"' in metas_ativos.text
        assert 'name="rf_indexer"' in metas_ativos.text
        assert 'name="rf_rate_pct"' in metas_ativos.text
        assert 'name="rf_start_date"' in metas_ativos.text
        assert "Recalcular RF via CDI" in metas_ativos.text


def test_benchmarks_com_cdi_real_renderizados_em_risco_e_evolucao() -> None:
    """Renderiza retornos de benchmarks e badge CDI real (BCB SGS 12) na UI."""
    from datetime import date, timedelta

    from sqlmodel import Session

    from app.database.models import Asset, AssetClass, PricePoint
    from app.database.session import engine

    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        session.add(
            Asset(
                ticker="BBAS3",
                asset_class_id=cls.id,
                quantity=10.0,
                current_price=25.0,
            )
        )
        start = date(2026, 1, 1)
        p_stock = 20.0
        cdi = 100.0
        ibov = 120000.0
        ifix = 3100.0
        for i in range(10):
            d = start + timedelta(days=i)
            p_stock *= 1.01 if i % 2 == 0 else 0.995
            cdi *= 1.0005
            ibov *= 1.002
            ifix *= 1.001
            session.add(PricePoint(ticker="BBAS3", ref_date=d, close=round(p_stock, 4)))
            session.add(PricePoint(ticker="^CDI", ref_date=d, close=round(cdi, 6)))
            session.add(PricePoint(ticker="^BVSP", ref_date=d, close=round(ibov, 2)))
            session.add(PricePoint(ticker="IFIX", ref_date=d, close=round(ifix, 2)))
        session.add(PricePoint(ticker="^IPCA", ref_date=date(2026, 1, 1), close=100.5))
        session.add(PricePoint(ticker="^IPCA", ref_date=date(2026, 2, 1), close=101.0))
        session.commit()

    with TestClient(app) as client:
        for path in ("/risco", "/evolucao"):
            resp = client.get(path)
            assert resp.status_code == 200
            assert "Rf: CDI real (BCB SGS 12)" in resp.text
            assert "bcb_sgs_12_cdi" in resp.text
            assert "CDI" in resp.text
            assert "IPCA" in resp.text
            assert "IBOV" in resp.text
            assert "IFIX" in resp.text


def test_valuation_alertas_screener_precision_e_aria_dropdowns() -> None:
    """Valida badges de alerta (/valuation), UI /screener e ARIA em midas.js."""
    from sqlmodel import Session

    from app.database.models import Asset, AssetClass, AssetFundamentals, WatchlistAsset
    from app.database.session import engine

    with Session(engine) as session:
        cls_fii = AssetClass(name="FIIs", target_pct=100.0)
        session.add(cls_fii)
        session.commit()
        session.refresh(cls_fii)
        assert cls_fii.id is not None

        fii = Asset(
            ticker="VGHF11",
            asset_class_id=cls_fii.id,
            segment="Papel · Multiestratégia",
            quantity=20.0,
            current_price=5.0,
            avg_price=8.0,
        )
        session.add(fii)
        session.commit()
        session.refresh(fii)
        assert fii.id is not None

        session.add(
            AssetFundamentals(
                asset_id=fii.id,
                vpa=9.0,
                pvp=0.56,
                div_12m=1.0,
                div_avg_5y=1.30,
            )
        )
        session.add(
            WatchlistAsset(
                ticker="VGHF11",
                class_name="FIIs",
                segment="Papel · Multiestratégia",
                current_price=5.0,
                vpa=9.0,
                pvp=0.56,
                div_12m=1.0,
                div_avg_5y=1.30,
                drawdown_52w=-35.0,
            )
        )
        session.commit()

    with TestClient(app) as client:
        val_resp = client.get("/valuation")
        assert val_resp.status_code == 200
        assert "alertas · trap" in val_resp.text
        assert "Alerta (trap)" in val_resp.text
        assert "Memória ·" in val_resp.text

        sc_resp = client.get("/screener")
        assert sc_resp.status_code == 200
        assert "pc-btn-primary" in sc_resp.text
        assert "min-w-[960px]" in sc_resp.text
        assert "PEG / PEGY" in sc_resp.text
        assert "FII Papel" in sc_resp.text
        assert "Decomposição" in sc_resp.text

        # Confirma contrato WAI-ARIA no JS estático (sem disparar click em setas)
        js_resp = client.get("/static/js/midas.js")
        assert js_resp.status_code == 200
        assert 'role", "combobox"' in js_resp.text
        assert "aria-activedescendant" in js_resp.text
        assert "commitIndex" in js_resp.text
        assert "items[next].click()" not in js_resp.text

        # API v1 expõe risk_flags como lista e status alerta
        api_dossier = client.get("/api/v1/assets/VGHF11")
        assert api_dossier.status_code == 200
        val_json = api_dossier.json()["valuation"]
        assert isinstance(val_json["risk_flags"], list)
        assert len(val_json["risk_flags"]) >= 2
        assert val_json["status"] == "alerta"

        api_snap = client.get("/api/v1/portfolio/snapshot")
        assert api_snap.status_code == 200
        pos_val = api_snap.json()["classes"][0]["positions"][0]["valuation"]
        assert isinstance(pos_val["risk_flags"], list)
        assert len(pos_val["risk_flags"]) >= 2


def test_importar_ledger_b3_ui_valida_e_invalida() -> None:
    """GET /importar exibe 3 blocos Precision e POST /importar/ledger valida uploads."""
    with TestClient(app) as client:
        page = client.get("/importar")
        assert page.status_code == 200
        assert "Importar &amp; Sincronizar" in page.text
        assert "01 · POSIÇÃO ATUAL (CARTEIRA)" in page.text
        assert "02 · HISTÓRICO &amp; PROVENTOS (LEDGER B3)" in page.text
        assert "03 · OPEN FINANCE (PLUGGY)" in page.text
        assert "Alimenta Evolução, XIRR e TWR" in page.text
        assert 'action="/importar/ledger"' in page.text

        # Arquivo vazio -> HTTP 422 amigável (nunca 500)
        empty = client.post(
            "/importar/ledger",
            files={"arquivo": ("vazio.csv", b"", "text/csv")},
        )
        assert empty.status_code == 422
        assert "Selecione um arquivo" in empty.text

        # Formato inválido -> HTTP 422 amigável
        bad = client.post(
            "/importar/ledger",
            files={"arquivo": ("invalido.csv", b"foo;bar\n1;2\n", "text/csv")},
        )
        assert bad.status_code == 422
        assert "Cabeçalho de extrato B3 não reconhecido" in bad.text

        # Extrato válido -> HTTP 200 com card 3 colunas e link para /evolucao
        csv_rows = [
            [
                "Entrada/Saída",
                "Data",
                "Movimentação",
                "Produto",
                "Quantidade",
                "Preço unitário",
                "Valor da Operação",
            ],
            [
                "Credito",
                "10/01/2026",
                "Transferência - Liquidação",
                "BBAS3 - BANCO DO BRASIL",
                "10",
                "R$ 25,00",
                "R$ 250,00",
            ],
            [
                "Credito",
                "20/01/2026",
                "Dividendo",
                "BBAS3 - BANCO DO BRASIL",
                "10",
                "R$ 0,60",
                "R$ 6,00",
            ],
            [
                "Debito",
                "21/01/2026",
                "Empréstimo",
                "BBAS3 - BANCO DO BRASIL",
                "10",
                "R$ 0,00",
                "R$ 0,00",
            ],
        ]
        csv_b3 = "\n".join(";".join(row) for row in csv_rows).encode("utf-8")

        ok = client.post(
            "/importar/ledger",
            files={"arquivo": ("movimentacao.csv", csv_b3, "text/csv")},
        )
        assert ok.status_code == 200
        assert "Importação concluída" in ok.text
        assert "Transações" in ok.text
        assert "Proventos" in ok.text
        assert "Ignorados/duplicados" in ok.text
        assert 'href="/evolucao"' in ok.text

        # Verifica que /evolucao saiu do estado vazio após o import
        evo = client.get("/evolucao")
        assert evo.status_code == 200
        assert "Ledger ainda sem movimentações" not in evo.text
        assert "BBAS3" in evo.text


def test_sprint3_ui_privacidade_cache_bust_metas_e_evolucao() -> None:
    """Valida cache-bust v2, Modo Privacidade ASCII, /metas assimétrico e /evolucao."""
    with TestClient(app) as client:
        login = client.get("/login")
        assert login.status_code == 200
        assert "midas-logo.svg?v=11" in login.text
        assert "favicon.svg?v=11" in login.text
        assert "midas.css?v=11" in login.text

        # Importa carteira de exemplo para popular / e /estatisticas
        with SAMPLE_CSV.open("rb") as fh:
            assert (
                client.post(
                    "/importar", files={"arquivo": ("carteira.csv", fh, "text/csv")}
                ).status_code
                == 200
            )

        dash = client.get("/")
        assert dash.status_code == 200
        assert "midas-logo-32.svg?v=11" in dash.text
        assert "favicon.svg?v=11" in dash.text
        assert "midas.css?v=11" in dash.text
        assert "midas.js?v=11" in dash.text
        # Script anti-FOUC aparece antes de midas.css
        assert dash.text.index("midas_privacy") < dash.text.index("midas.css?v=11")
        assert 'id="privacy-toggle"' in dash.text
        assert 'aria-pressed="false"' in dash.text
        assert "mdi-eye-outline" in dash.text
        assert "data-sensitive" in dash.text
        assert ">/</kbd>" in dash.text

        # Contrato Chiaroscuro ASCII em JS e CSS
        js_text = client.get("/static/js/midas.js").text
        assert "·:-=+*%#" in js_text
        assert "·:=*=:·" in js_text
        assert "PRIVACY_TICK_MS = 240" in js_text
        assert "PRIVACY_SHUTTER_MS = 220" in js_text
        assert "prefers-reduced-motion: reduce" in js_text
        assert "visibilitychange" in js_text
        assert "htmx:oobAfterSwap" in js_text
        assert "pc-save-flash" in js_text
        assert "Alteração salva" in js_text

        css_text = client.get("/static/css/midas.css").text
        assert "html.pc-privacy [data-sensitive]:not([data-privacy-ready])" in css_text
        assert ".pc-privacy-mask" in css_text
        assert ".pc-save-flash" in css_text

        # /estatisticas sem botão duplicado no topo e com data-sensitive
        est = client.get("/estatisticas")
        assert est.status_code == 200
        assert "data-sensitive" in est.text
        assert "<span>Metas &amp; Bandas</span>" not in est.text

        # /metas com campos Baixo/Alto, preview e badge de soma
        metas = client.get("/metas")
        assert metas.status_code == 200
        assert "max-w-5xl" in metas.text
        assert "whitespace-nowrap" in metas.text
        assert "Baixo (- p.p.)" in metas.text
        assert "Alto (+ p.p.)" in metas.text
        assert 'data-role="preview"' in metas.text
        assert 'id="metas-sum-badge"' in metas.text
        assert "pc-btn-primary" in metas.text

        # /evolucao empty state com microcopy clara da B3
        evo = client.get("/evolucao")
        assert evo.status_code == 200
        assert "Área do Investidor B3" in evo.text
        assert "Bloco 02 — Ledger B3" in evo.text


def test_sprint3_ui_risco_insights_selo_plan_e_eventos_paginados() -> None:
    """Valida cartões/âncoras/legenda em /risco, selo no plano e /eventos paginado."""
    from datetime import UTC, date, datetime, timedelta

    import numpy as np
    from sqlmodel import Session

    from app.database.models import Asset, MarketEvent, PricePoint
    from app.database.session import engine
    from app.services.importer import ensure_classes

    now = datetime.now(UTC)

    rng = np.random.default_rng(seed=11)
    n_days = 60
    fac = rng.normal(0.0005, 0.014, size=n_days)
    series = {
        "AAA3": fac,
        "BBB3": 0.9 * fac + rng.normal(0.0, 0.004, size=n_days),
        "SHLD3": -0.5 * fac + rng.normal(0.0002, 0.008, size=n_days),
    }

    with Session(engine) as session:
        classes = ensure_classes(session)
        for name, c_obj in classes.items():
            c_obj.target_pct = 100.0 if name == "Ações" else 0.0
            session.add(c_obj)
        session.commit()
        cls = classes["Ações"]
        assert cls.id is not None

        start = date(2026, 1, 1)
        for tk, qty in (("AAA3", 50.0), ("BBB3", 50.0), ("SHLD3", 10.0)):
            session.add(
                Asset(
                    ticker=tk,
                    asset_class_id=cls.id,
                    quantity=qty,
                    avg_price=20.0,
                    current_price=20.0,
                    weight=1.0,
                )
            )
            px = 20.0
            for idx, r in enumerate(series[tk]):
                px *= 1.0 + float(r)
                session.add(
                    PricePoint(
                        ticker=tk,
                        ref_date=start + timedelta(days=idx),
                        close=round(px, 4),
                    )
                )

        # 25 eventos CVM para validar paginação 20/página + Carregar mais
        for idx in range(25):
            session.add(
                MarketEvent(
                    protocol=f"CVM-PAG-{idx:03d}",
                    ticker="AAA3" if idx % 2 == 0 else "BBB3",
                    company_name="Empresa Teste",
                    category="Fato Relevante",
                    subject=f"Fato Relevante #{idx + 1}",
                    published_at=date(2026, 2, 1) + timedelta(days=idx),
                    document_url=f"https://example.com/doc/{idx}",
                    is_read=False,
                    created_at=now,
                )
            )
        session.commit()

    with TestClient(app) as client:
        # 1) /risco com âncoras, 3 cartões executivos, N_eff, legenda e data-sensitive
        risco = client.get("/risco")
        assert risco.status_code == 200
        for anchor in (
            'href="#cenarios"',
            'href="#insights-corr"',
            'href="#matriz-corr"',
            'href="#risco-ativos"',
            'href="#projecao-metas"',
        ):
            assert anchor in risco.text
        assert 'id="insights-corr"' in risco.text
        assert "01 · Concentração" in risco.text
        assert "02 · Escudo Real" in risco.text
        assert "03 · Ação Sugerida" in risco.text
        assert "N_eff:" in risco.text
        assert "Proteção" in risco.text
        assert "Crítico" in risco.text
        assert "data-sensitive" in risco.text

        # 2) Simulador exibe selo "Descorrelaciona a carteira" para SHLD3
        sim = client.post("/aporte/simular", data={"valor": "400"})
        assert sim.status_code == 200
        assert "SHLD3" in sim.text
        assert "Descorrelaciona a carteira" in sim.text
        assert "data-sensitive" in sim.text

        # 3) /eventos paginação 20/página + HTMX Carregar mais preservando filtros
        ev_p1 = client.get("/eventos")
        assert ev_p1.status_code == 200
        assert ev_p1.text.count("<article ") == 20
        assert 'Exibindo <strong class="text-offwhite">20</strong> de' in ev_p1.text
        assert 'Carregar mais (<span class="num">5</span> restantes)' in ev_p1.text
        assert 'hx-target="#eventos-more"' in ev_p1.text
        assert 'hx-swap="outerHTML"' in ev_p1.text

        ev_p2 = client.get("/eventos?page=2", headers={"HX-Target": "eventos-more"})
        assert ev_p2.status_code == 200
        assert ev_p2.text.count("<article ") == 5
        assert "Carregar mais" not in ev_p2.text
        assert 'hx-swap-oob="true"' in ev_p2.text
        assert 'Exibindo <strong class="text-offwhite">25</strong> de' in ev_p2.text

        # Filtro preservado no link de paginação
        ev_filt = client.get("/eventos?ticker=AAA3&nao_lidos=1")
        assert ev_filt.status_code == 200
        assert ev_filt.text.count("<article ") == 13
        assert "Carregar mais" not in ev_filt.text


def test_login_chiaroscuro_s4() -> None:
    """Valida a tela /login Chiaroscuro (esfera Fibonacci ASCII e copy limpo)."""
    with TestClient(app) as client:
        resp = client.get("/login")
        assert resp.status_code == 200
        html = resp.text
        assert 'id="pc-dither-canvas"' in html
        assert "pc-login-page" in html
        assert "pc-login-shell" in html
        assert "Precisão e clareza em cada aporte." in html
        assert (
            "Patrimônio consolidado, bandas de risco e auditoria em um único cofre."
            in html
        )
        assert "Acesso ao cofre" in html
        assert "Bem-vindo de volta" not in html
        assert "Continuar com Google" in html
        assert "prefers-reduced-motion: reduce" in html
        assert "ResizeObserver" in html
        # Elementos removidos na S4-T1
        assert "Midas · Carteira Pessoal" not in html
        assert "Acesse sua carteira com sua conta Google autorizada." not in html
        assert "Acesso restrito" not in html
        assert "Cookie assinado HttpOnly" not in html


def test_screener_pagination_htmx_quick_filters_and_progress_bar() -> None:
    """Valida paginação 25/pág em /screener, filtros rápidos e barra HTMX 2px."""
    from sqlmodel import Session

    from app.database.models import WatchlistAsset
    from app.database.session import engine

    with Session(engine) as session:
        for idx in range(30):
            session.add(
                WatchlistAsset(
                    ticker=f"SCR{idx:02d}3",
                    class_name="Ações",
                    segment="Energia",
                    current_price=20.0,
                    lpa=2.5,
                    vpa=18.0,
                    div_12m=1.6,
                    pl=8.0,
                    roe=0.18,
                    payout=0.5,
                    in_watchlist=True,
                )
            )
        session.commit()

    with TestClient(app) as client:
        # Página 1 do screener: 25 itens + botão Carregar mais (5 restantes)
        p1 = client.get("/screener")
        assert p1.status_code == 200
        assert 'id="htmx-progress"' in p1.text
        assert 'id="screener-more"' in p1.text
        assert 'Carregar mais (<span class="num">5</span> restantes)' in p1.text
        assert p1.text.count("/watchlist") == 25

        # Página 2 via HTMX partial
        p2 = client.get("/screener?page=2", headers={"HX-Target": "screener-more"})
        assert p2.status_code == 200
        assert p2.text.count("/watchlist") == 5
        assert "Carregar mais" not in p2.text
        assert 'hx-swap-oob="true"' in p2.text
        assert 'id="screener-counter"' in p2.text

        # Filtros rápidos em /estatisticas e /valuation
        with SAMPLE_CSV.open("rb") as fh:
            assert (
                client.post(
                    "/importar", files={"arquivo": ("carteira.csv", fh, "text/csv")}
                ).status_code
                == 200
            )
        est = client.get("/estatisticas")
        assert est.status_code == 200
        assert 'data-quick-bar="estatisticas"' in est.text
        assert 'class="block w-full h-auto pc-svg-chart"' in est.text

        val = client.get("/valuation")
        assert val.status_code == 200
        assert 'data-quick-bar="valuation"' in val.text


def test_s5_t1_performance_no_commit_on_get_count_star_and_caches() -> None:
    """Valida COUNT(*), zero commit em GET, rotas síncronas e invalidação de caches."""
    import inspect
    from datetime import UTC, date, datetime, timedelta
    from unittest.mock import patch

    from sqlmodel import Session

    from app.api import pluggy as pluggy_api
    from app.api import web as web_api
    from app.database.models import (
        Asset,
        MarketEvent,
        PricePoint,
        Transaction,
        TransactionType,
    )
    from app.database.session import engine
    from app.services import analytics, events, performance, screener
    from app.services.importer import ensure_classes

    # 1) Rotas bloqueantes convertidas para def síncrono
    assert not inspect.iscoroutinefunction(web_api.importar)
    assert not inspect.iscoroutinefunction(web_api.importar_ledger)
    assert not inspect.iscoroutinefunction(web_api.metas_save)
    assert not inspect.iscoroutinefunction(pluggy_api.pluggy_connect_token)

    with Session(engine) as session:
        classes = ensure_classes(session)
        cls_acoes = classes["Ações"]
        assert cls_acoes.id is not None

        # 2) ensure_classes e screener_report não chamam commit sem alterações
        screener.ensure_default_universe(session)
        with patch.object(session, "commit", wraps=session.commit) as spy_commit:
            ensure_classes(session)
            screener.screener_report(session)
            assert spy_commit.call_count == 0

        # 3) events.count_unread usa COUNT(*) sem chamar events_report
        session.add(
            MarketEvent(
                protocol="CNT-001",
                ticker="BBAS3",
                company_name="Banco do Brasil",
                category="Fato Relevante",
                subject="Teste",
                published_at=date(2026, 1, 5),
                document_url="https://cvm.example/1",
                is_read=False,
                created_at=datetime.now(UTC),
            )
        )
        session.commit()
        assert events.count_unread(session) == 1

        # 4) Caches de correlação, série diária e performance invalidam em mutações
        analytics.clear_risk_cache()
        performance.clear_performance_cache()
        for tkr in ("AAA3", "BBB3"):
            session.add(
                Asset(
                    ticker=tkr,
                    asset_class_id=cls_acoes.id,
                    quantity=10.0,
                    avg_price=20.0,
                    current_price=20.0,
                )
            )
        start = date(2026, 1, 1)
        pa, pb = 20.0, 30.0
        for i in range(25):
            pa *= 1.01 if i % 2 == 0 else 0.99
            pb *= 0.99 if i % 2 == 0 else 1.012
            session.add(
                PricePoint(
                    ticker="AAA3",
                    ref_date=start + timedelta(days=i),
                    close=round(pa, 4),
                )
            )
            session.add(
                PricePoint(
                    ticker="BBB3",
                    ref_date=start + timedelta(days=i),
                    close=round(pb, 4),
                )
            )
        session.add(
            Transaction(
                external_id="cache-tx-1",
                ticker="AAA3",
                asset_class="Ações",
                tx_type=TransactionType.BUY,
                trade_date=start,
                quantity=10.0,
                unit_price=20.0,
                total_amount=200.0,
                fees=0.0,
                source="manual",
                created_at=datetime.now(UTC),
            )
        )
        session.commit()

        with (
            patch(
                "app.services.analytics._compute_asset_avg_correlations",
                wraps=analytics._compute_asset_avg_correlations,
            ) as spy_corr,
            patch(
                "app.services.performance._compute_performance_report",
                wraps=performance._compute_performance_report,
            ) as spy_perf,
        ):
            analytics.compute_asset_avg_correlations(session)
            analytics.compute_asset_avg_correlations(session)
            assert spy_corr.call_count == 1

            performance.build_performance_report(session)
            performance.build_performance_report(session)
            assert spy_perf.call_count == 1

            session.add(
                PricePoint(
                    ticker="AAA3",
                    ref_date=start + timedelta(days=30),
                    close=22.0,
                )
            )
            session.commit()
            analytics.compute_asset_avg_correlations(session)
            performance.build_performance_report(session)
            assert spy_corr.call_count == 2
            assert spy_perf.call_count == 2


def test_evolucao_ledger_crud_reconciles_asset_and_renders_forms() -> None:
    """CRUD manual HTMX de transações e proventos reconcilia Asset e TWR."""
    from sqlmodel import Session, select

    from app.database.models import Asset, AssetClass, IncomeEvent, Transaction
    from app.database.session import engine

    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0, sort_order=1)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        session.add(
            Asset(
                ticker="ITSA4",
                asset_class_id=cls.id,
                quantity=0.0,
                avg_price=0.0,
                current_price=10.0,
            )
        )
        session.commit()

    with TestClient(app) as client:
        # Formulário vazio e erro 422
        assert client.get("/evolucao/transacoes/form").status_code == 200
        bad = client.post(
            "/evolucao/transacoes",
            data={"tx_type": "buy", "ticker": "", "trade_date": "2026-05-01"},
        )
        assert bad.status_code == 422

        # Criar BUY ITSA4 100 @ 10,00
        c1 = client.post(
            "/evolucao/transacoes",
            data={
                "tx_type": "buy",
                "ticker": "ITSA4",
                "asset_class": "Ações",
                "trade_date": "2026-05-01",
                "quantity": "100",
                "unit_price": "10.00",
                "fees": "0",
                "total_amount": "1000.00",
            },
        )
        assert c1.status_code == 200
        assert c1.headers.get("hx-refresh") == "true"

        # Criar SPLIT fator 2 -> 200 @ 5,00
        c2 = client.post(
            "/evolucao/transacoes",
            data={
                "tx_type": "split",
                "ticker": "ITSA4",
                "asset_class": "Ações",
                "trade_date": "2026-05-05",
                "unit_price": "2",
            },
        )
        assert c2.status_code == 200

        with Session(engine) as session:
            itsa = session.exec(select(Asset).where(Asset.ticker == "ITSA4")).first()
            txs = list(session.exec(select(Transaction).order_by(Transaction.id)).all())
            assert itsa is not None
            assert itsa.quantity == pytest.approx(200.0)
            assert itsa.avg_price == pytest.approx(5.0)
            assert len(txs) == 2
            buy_id = txs[0].id
            split_id = txs[1].id

        # Página /evolucao?aba=transacoes exibe CRUD, tags Manual e cards mobile
        ev_tx = client.get("/evolucao?aba=transacoes")
        assert ev_tx.status_code == 200
        assert "ITSA4" in ev_tx.text
        assert "Manual" in ev_tx.text
        assert "Desdobro" in ev_tx.text
        assert 'id="ledger-editor-slot"' in ev_tx.text

        # Editar BUY para 50 @ 10,00 -> pós-split 100 @ 5,00
        u1 = client.post(
            f"/evolucao/transacoes/{buy_id}",
            data={
                "tx_type": "buy",
                "ticker": "ITSA4",
                "asset_class": "Ações",
                "trade_date": "2026-05-01",
                "quantity": "50",
                "unit_price": "10.00",
                "fees": "0",
                "total_amount": "500.00",
            },
        )
        assert u1.status_code == 200
        with Session(engine) as session:
            itsa = session.exec(select(Asset).where(Asset.ticker == "ITSA4")).first()
            assert itsa is not None and itsa.quantity == pytest.approx(100.0)

        # CRUD Proventos
        assert client.get("/evolucao/proventos/form").status_code == 200
        p1 = client.post(
            "/evolucao/proventos",
            data={
                "income_type": "dividendo",
                "ticker": "ITSA4",
                "pay_date": "2026-05-10",
                "net_amount": "35.50",
            },
        )
        assert p1.status_code == 200
        with Session(engine) as session:
            inc = session.exec(select(IncomeEvent)).first()
            assert inc is not None and inc.net_amount == pytest.approx(35.50)
            inc_id = inc.id

        p2 = client.post(
            f"/evolucao/proventos/{inc_id}",
            data={
                "income_type": "jcp",
                "ticker": "ITSA4",
                "pay_date": "2026-05-10",
                "net_amount": "42.00",
            },
        )
        assert p2.status_code == 200
        assert client.delete(f"/evolucao/proventos/{inc_id}").status_code == 200
        assert client.delete(f"/evolucao/transacoes/{split_id}").status_code == 200
        assert client.delete(f"/evolucao/transacoes/{buy_id}").status_code == 200


def test_sprint5_provenance_mobile_layout_and_risco_single_fan_chart() -> None:
    """Valida proveniência Ward, layout dual mobile e fan_chart único em /risco."""
    from datetime import date, timedelta

    from sqlmodel import Session

    from app.database.models import Asset, AssetClass, AssetFundamentals, PricePoint
    from app.database.session import engine

    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0, sort_order=1)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        pssa = Asset(
            ticker="PSSA3",
            asset_class_id=cls.id,
            segment="Seguros",
            quantity=10.0,
            avg_price=30.0,
            current_price=34.0,
        )
        session.add(pssa)
        session.commit()
        session.refresh(pssa)
        assert pssa.id is not None
        session.add(
            AssetFundamentals(
                asset_id=pssa.id,
                lpa=4.0,
                vpa=20.0,
                div_12m=1.8,
                div_avg_5y=1.5,
                pl=8.5,
                roe=0.2,
                payout=0.45,
            )
        )
        d0 = date(2026, 1, 2)
        px = 30.0
        ib = 120000.0
        for i in range(45):
            px *= 1.005 if i % 2 == 0 else 0.996
            ib *= 1.003 if i % 3 else 0.998
            session.add(
                PricePoint(ticker="PSSA3", ref_date=d0 + timedelta(days=i), close=px)
            )
            session.add(
                PricePoint(ticker="^BVSP", ref_date=d0 + timedelta(days=i), close=ib)
            )
        session.commit()

    with TestClient(app) as client:
        r_risco = client.get("/risco")
        assert r_risco.status_code == 200
        assert r_risco.text.count("Fan chart do cone de cenários P10, P50 e P90") == 1
        assert "21 pregões" in r_risco.text
        assert "perda máxima esperada em 30 pregões" not in r_risco.text
        assert "pc-provenance" in r_risco.text
        assert "AUDITORIA WARD" in r_risco.text

        r_val = client.get("/valuation")
        assert r_val.status_code == 200
        assert "pc-provenance" in r_val.text
        assert "pc-desktop-only" in r_val.text
        assert "pc-mobile-only" in r_val.text
        assert "PROVENIÊNCIA WARD" in r_val.text
        assert 'data-filter-key="PSSA3"' in r_val.text

        r_est = client.get("/estatisticas")
        assert r_est.status_code == 200
        assert "pc-provenance" in r_est.text
        assert "pc-desktop-only" in r_est.text
        assert "pc-mobile-only" in r_est.text
        assert 'data-filter-key="PSSA3"' in r_est.text

        r_imp = client.get("/importar")
        assert r_imp.status_code == 200
        assert "pc-tap-target" in r_imp.text

        r_met = client.get("/metas")
        assert r_met.status_code == 200
        assert "pc-tap-target" in r_met.text


def test_sprint6_sidebar_subtabs_readonly_estatisticas_drawer_and_metas_tree() -> None:
    """Valida sidebar (5 destinos), sub-abas, /estatisticas e árvore em /metas."""
    from datetime import date, timedelta

    from sqlmodel import Session, select

    from app.database.models import (
        Asset,
        AssetClass,
        AssetStatus,
        AssetType,
        PricePoint,
    )
    from app.database.session import engine

    with Session(engine) as session:
        cls_fiis = AssetClass(
            name="FIIs", target_pct=40.0, band_down_pp=3.0, band_up_pp=3.0
        )
        cls_acoes = AssetClass(
            name="Ações", target_pct=60.0, band_down_pp=3.0, band_up_pp=3.0
        )
        session.add(cls_fiis)
        session.add(cls_acoes)
        session.flush()
        sub_tijolo = AssetClass(
            name="Tijolo",
            parent_id=cls_fiis.id,
            target_pct=100.0,
            band_down_pp=3.0,
            band_up_pp=3.0,
        )
        session.add(sub_tijolo)
        session.flush()
        a1 = Asset(
            ticker="HGLG11",
            asset_class_id=sub_tijolo.id,
            asset_type=AssetType.FII,
            segment="Logística",
            quantity=100.0,
            current_price=150.0,
            avg_price=145.0,
            weight=3.0,
            price_ceiling=165.0,
            status=AssetStatus.ATIVO,
        )
        a2 = Asset(
            ticker="ITUB4",
            asset_class_id=cls_acoes.id,
            asset_type=AssetType.ACAO,
            segment="Bancos",
            quantity=1000.0,
            current_price=35.0,
            avg_price=30.0,
            weight=4.0,
            price_ceiling=40.0,
            status=AssetStatus.ATIVO,
        )
        session.add(a1)
        session.add(a2)
        d0 = date(2026, 1, 2)
        p1, p2, ib = 148.0, 34.0, 120000.0
        for i in range(45):
            p1 *= 1.004 if i % 2 == 0 else 0.997
            p2 *= 1.005 if i % 3 else 0.995
            ib *= 1.003 if i % 2 == 0 else 0.998
            dt = d0 + timedelta(days=i)
            session.add(PricePoint(ticker="HGLG11", ref_date=dt, close=p1))
            session.add(PricePoint(ticker="ITUB4", ref_date=dt, close=p2))
            session.add(PricePoint(ticker="^BVSP", ref_date=dt, close=ib))
        session.commit()
        hglg_id = a1.id
        fiis_id = cls_fiis.id
        tijolo_id = sub_tijolo.id
        acoes_id = cls_acoes.id

    with TestClient(app) as client:
        # 1) Sidebar 5 destinos + sub-abas por grupo
        dash = client.get("/")
        assert dash.status_code == 200
        for label in ("Aportar", "Carteira", "Mercado", "Estratégia", "Dados"):
            assert label in dash.text
        assert "FIIs › Tijolo" in dash.text
        assert "Macros" in dash.text and "Sub-metas" in dash.text

        for url, tab_word in (
            ("/estatisticas", "Evolução &amp; Proventos"),
            ("/evolucao", "Risco &amp; Cenários"),
            ("/risco", "Posições"),
            ("/valuation", "Screener B3"),
            ("/screener", "Eventos CVM"),
            ("/eventos", "Valuation &amp; Teto"),
            ("/metas", "Configurar Ativos"),
        ):
            r = client.get(url)
            assert r.status_code == 200
            assert 'class="pc-subnav' in r.text
            assert 'aria-label="Sub-abas de ' in r.text
            assert tab_word in r.text

        # 2) /estatisticas leitura limpa + drawer HTMX /ativos/{id}/drawer + POST
        est = client.get("/estatisticas")
        assert est.status_code == 200
        assert "Configurar Ativos" in est.text
        assert 'name="weight"' not in est.text
        assert 'name="segment"' not in est.text
        assert f"/ativos/{hglg_id}/drawer" in est.text

        drw = client.get(f"/ativos/{hglg_id}/drawer")
        assert drw.status_code == 200
        assert "HGLG11" in drw.text
        assert 'name="asset_class_id"' in drw.text
        assert 'name="asset_type"' in drw.text

        upd = client.post(
            f"/ativos/{hglg_id}",
            data={
                "refresh": "1",
                "asset_class_id": str(acoes_id),
                "asset_type": "fii",
                "segment": "Galpões",
                "weight": "4.5",
                "status": "ativo",
                "price_ceiling": "170.00",
            },
        )
        assert upd.status_code == 200
        assert upd.headers.get("HX-Refresh") == "true"
        with Session(engine) as session:
            reloaded = session.get(Asset, hglg_id)
            assert reloaded is not None
            assert reloaded.asset_class_id == acoes_id
            assert reloaded.segment == "Galpões"
            assert reloaded.weight == 4.5

        # 3) /metas?aba=ativos e arvore de sub-metas (/metas/submeta)
        ativos_tab = client.get("/metas?aba=ativos")
        assert ativos_tab.status_code == 200
        assert 'data-quick-bar="ativos-config"' in ativos_tab.text
        assert "Configurar Ativos" in ativos_tab.text

        metas_tab = client.get("/metas")
        assert metas_tab.status_code == 200
        assert "Presets Editáveis" in metas_tab.text
        assert "Rascunho não salvo" in metas_tab.text
        assert "pc-tree-branch" in metas_tab.text

        # Excluir sub-meta vazia após mover HGLG11
        del_ok = client.delete(f"/metas/submeta/{tijolo_id}")
        assert del_ok.status_code == 200
        with Session(engine) as session:
            assert session.get(AssetClass, tijolo_id) is None

        # Criar sub-meta e validar bloqueio de exclusao se receber ativo
        add_sub = client.post(
            "/metas/submeta",
            data={"parent_id": str(fiis_id), "name": "Papel CRI", "target_pct": "50"},
        )
        assert add_sub.status_code == 200
        with Session(engine) as session:
            papel = session.exec(
                select(AssetClass).where(AssetClass.name == "Papel CRI")
            ).first()
            assert papel is not None
            papel_id = papel.id
            asset_obj = session.get(Asset, hglg_id)
            assert asset_obj is not None
            asset_obj.asset_class_id = papel_id
            session.add(asset_obj)
            session.commit()

        del_blocked = client.delete(f"/metas/submeta/{papel_id}")
        assert del_blocked.status_code == 422

        # 4) /risco #sharpe-diagnostico (sem R$ dentro da secao)
        risco = client.get("/risco")
        assert risco.status_code == 200
        assert 'id="sharpe-diagnostico"' in risco.text
        assert "Sharpe Atual" in risco.text
        assert "Detratores" in risco.text
        assert "Amortecedores" in risco.text
        assert "Cenários de Regularização via Novo Aporte (+5 p.p.)" in risco.text
        import re

        start_idx = risco.text.index('id="sharpe-diagnostico"')
        end_idx = risco.text.index("</section>", start_idx)
        sharpe_block = risco.text[start_idx:end_idx]
        assert not re.search(r"R\$\s*\d", sharpe_block)


def test_estatisticas_hides_zeroed_and_renders_closed_positions_ward() -> None:
    """Oculta zerados de /estatisticas ativas e renderiza #posicoes-encerradas Ward."""
    from datetime import UTC, date, datetime

    from sqlmodel import Session

    from app.database.models import (
        Asset,
        AssetClass,
        AssetType,
        IncomeEvent,
        IncomeType,
        Transaction,
        TransactionType,
    )
    from app.database.session import engine

    now = datetime.now(UTC)
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None

        session.add_all(
            [
                Asset(
                    ticker="ITUB4",
                    asset_class_id=cls.id,
                    asset_type=AssetType.ACAO,
                    segment="Bancos",
                    quantity=20.0,
                    avg_price=30.0,
                    current_price=35.0,
                    weight=1.0,
                ),
                Asset(
                    ticker="MGLU3",
                    asset_class_id=cls.id,
                    asset_type=AssetType.ACAO,
                    segment="Varejo",
                    quantity=0.0,
                    avg_price=0.0,
                    current_price=10.0,
                    weight=1.0,
                ),
            ]
        )
        session.add_all(
            [
                Transaction(
                    external_id="web-cp-buy",
                    ticker="MGLU3",
                    asset_class="Ações",
                    tx_type=TransactionType.BUY,
                    trade_date=date(2026, 1, 2),
                    quantity=100.0,
                    unit_price=10.0,
                    total_amount=1000.0,
                    fees=0.0,
                    source="manual",
                    created_at=now,
                ),
                Transaction(
                    external_id="web-cp-sell",
                    ticker="MGLU3",
                    asset_class="Ações",
                    tx_type=TransactionType.SELL,
                    trade_date=date(2026, 3, 2),
                    quantity=100.0,
                    unit_price=12.0,
                    total_amount=1200.0,
                    fees=0.0,
                    source="manual",
                    created_at=now,
                ),
                IncomeEvent(
                    external_id="web-cp-div",
                    ticker="MGLU3",
                    income_type=IncomeType.DIVIDENDO,
                    pay_date=date(2026, 2, 1),
                    net_amount=50.0,
                    source="manual",
                    created_at=now,
                ),
            ]
        )
        session.commit()

    with TestClient(app) as client:
        est = client.get("/estatisticas")
        assert est.status_code == 200
        # MGLU3 zerado NÃO aparece na tabela/cards de posições ativas
        assert 'data-filter-key="ITUB4"' in est.text
        assert 'data-filter-key="MGLU3"' not in est.text

        # Seção Posições Encerradas presente, fechada por padrão e com cards/tabela Ward
        assert 'id="posicoes-encerradas"' in est.text
        sec_idx = est.text.index('id="posicoes-encerradas"')
        sec_html = est.text[sec_idx:]
        assert '<details class="group">' in sec_html
        assert "POSIÇÕES ENCERRADAS" in sec_html
        assert "1 ativo encerrado" in sec_html
        assert "xl:grid-cols-6" in sec_html
        assert "MGLU3" in sec_html
        assert "02/03/2026" in sec_html
        assert "+25,0%" in sec_html
        assert "MEMÓRIA DE CÁLCULO WARD" in sec_html
        assert "Fonte: Ledger" in sec_html

        # MGLU3 continua editável/reativável em /metas?aba=ativos
        metas_ativos = client.get("/metas?aba=ativos")
        assert metas_ativos.status_code == 200
        assert "MGLU3" in metas_ativos.text


def test_sprint7_visual_branding_tokens_e_mobile_ui() -> None:
    """Valida polimento Sprint 7 (tokens Chiaroscuro, branding, drawer e mobile)."""
    from sqlmodel import Session, select

    from app.api.web import ASSET_VERSION
    from app.database.models import Asset
    from app.database.session import engine

    with TestClient(app) as client:
        with SAMPLE_CSV.open("rb") as fh:
            assert (
                client.post(
                    "/importar", files={"arquivo": ("carteira.csv", fh, "text/csv")}
                ).status_code
                == 200
            )

        # 1) CSS e JS estáticos: .pc-dot usa --pc-accent; drawer tem Escape + 422
        css_text = client.get("/static/css/midas.css").text
        assert "--pc-positive" not in css_text
        assert "var(--pc-accent)" in css_text
        assert ".pc-alert-danger" in css_text

        js_text = client.get("/static/js/midas.js").text
        assert "sidebar-close-btn" in js_text
        assert "asset-drawer-error" in js_text
        assert '"Escape"' in js_text

        # 2) SVGs sem comentários em inglês e variante 32px limpa
        fav_svg = client.get("/static/images/favicon.svg").text
        logo_svg = client.get("/static/images/midas-logo.svg").text
        logo32_svg = client.get("/static/images/midas-logo-32.svg").text
        for svg in (fav_svg, logo_svg, logo32_svg):
            assert "<!--" not in svg
        assert 'stroke-width="3"' in fav_svg
        assert 'id="midas-ring-mask-32"' in logo32_svg

        # 3) Login e sidebar: voz editorial sobria + asset_url versionado
        login = client.get("/login").text
        assert "Auditoria de Patrimônio" in login
        assert "Copiloto de Carteira" not in login
        assert 'style="border-radius' not in login
        assert f"midas-logo.svg?v={ASSET_VERSION}" in login

        dash = client.get("/").text
        assert "Auditoria de Patrimônio" in dash
        assert "Copiloto de Carteira" not in dash
        assert 'id="sidebar-close-btn"' in dash
        assert f"midas-logo-32.svg?v={ASSET_VERSION}" in dash
        assert 'hx-trigger="click once"' in dash

        # 4) /estatisticas: busca global sincronizada desktop + mobile
        est = client.get("/estatisticas?q=ITUB").text
        assert 'data-quick-text="estatisticas"' in est
        assert ".pc-mobile-only article" in est

        # 5) Drawer com container de erro 422 dedicado
        with Session(engine) as session:
            asset = session.exec(select(Asset)).first()
            assert asset is not None and asset.id is not None
            asset_id = asset.id
        drawer = client.get(f"/ativos/{asset_id}/drawer").text
        assert 'id="asset-drawer-error"' in drawer
        assert 'data-drawer-form="1"' in drawer

        # 6) /eventos e /screener com faixa .pc-provenance e indicador HTMX
        eventos = client.get("/eventos").text
        assert "pc-provenance" in eventos
        assert 'hx-indicator="#ev-spin"' in eventos
        screener = client.get("/screener").text
        assert "pc-provenance" in screener
