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
