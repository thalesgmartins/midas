"""Testes de integração das rotas web e importação CSV."""

from pathlib import Path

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

        # Painel de parâmetros RF em /estatisticas
        assert "Parâmetros de Renda Fixa" in stats.text
        assert 'name="principal_cost"' in stats.text
        assert 'name="rf_indexer"' in stats.text
        assert 'name="rf_rate_pct"' in stats.text
        assert 'name="rf_start_date"' in stats.text
        assert "Recalcular RF via CDI" in stats.text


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
        assert "midas-logo.svg?v=2" in login.text
        assert "favicon.svg?v=2" in login.text
        assert "midas.css?v=7" in login.text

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
        assert "midas-logo.svg?v=2" in dash.text
        assert "favicon.svg?v=2" in dash.text
        assert "midas.css?v=7" in dash.text
        assert "midas.js?v=5" in dash.text
        # Script anti-FOUC aparece antes de midas.css
        assert dash.text.index("midas_privacy") < dash.text.index("midas.css?v=7")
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
        assert "Bem-vindo de volta" in html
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
