"""Testes E2E de aceitação: UI/DOM, logo, dropdowns, B3 e fluxos principais."""

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.database.models import Asset, AssetClass
from e2e_tests.mocks import MockExternalBoundary


def _seed_portfolio(db_session: Session) -> None:
    cls_rv = AssetClass(name="Ações", target_pct=70.0, band_pp=5.0)
    cls_rf = AssetClass(name="Renda Fixa", target_pct=30.0, band_pp=5.0)
    db_session.add(cls_rv)
    db_session.add(cls_rf)
    db_session.commit()
    db_session.refresh(cls_rv)
    db_session.refresh(cls_rf)
    assert cls_rv.id is not None and cls_rf.id is not None

    db_session.add(
        Asset(
            ticker="PETR4",
            asset_class_id=cls_rv.id,
            segment="Energia",
            quantity=10.0,
            avg_price=32.0,
            current_price=38.0,
            weight=1.0,
        )
    )
    db_session.add(
        Asset(
            ticker="CDB",
            asset_class_id=cls_rf.id,
            segment="Reserva",
            divisible=True,
            balance=500.0,
            weight=1.0,
        )
    )
    db_session.commit()


def test_todas_paginas_renderizam_identidade_visual_e_assets_estaticos(
    client: TestClient,
    db_session: Session,
) -> None:
    """Todas as páginas carregam logo SVG, midas.css, midas.js e _base_context."""
    _seed_portfolio(db_session)

    routes = [
        "/",
        "/estatisticas",
        "/valuation",
        "/screener",
        "/risco",
        "/eventos",
        "/metas",
        "/importar",
        "/aporte",
    ]
    for route in routes:
        resp = client.get(route)
        assert resp.status_code == 200, f"Falha em {route}"
        soup = BeautifulSoup(resp.text, "html.parser")
        assert soup.find("img", {"src": "/static/images/midas-logo.svg"}) is not None
        assert soup.find("link", {"href": "/static/css/midas.css"}) is not None
        assert soup.find("script", {"src": "/static/js/midas.js"}) is not None
        avatar = soup.find("div", {"title": "Uso local"})
        assert avatar is not None
        assert avatar.get_text(strip=True) == "MD"

    assert client.get("/static/images/midas-logo.svg").status_code == 200
    assert client.get("/static/images/favicon.svg").status_code == 200
    assert client.get("/static/css/midas.css").status_code == 200
    assert client.get("/static/js/midas.js").status_code == 200

    login_resp = client.get("/login")
    assert login_resp.status_code == 200
    login_soup = BeautifulSoup(login_resp.text, "html.parser")
    assert login_soup.find("img", {"src": "/static/images/midas-logo.svg"}) is not None


def test_oito_dropdowns_presentes_para_aprimoramento_customizado(
    client: TestClient,
    db_session: Session,
) -> None:
    """Confirma os 8 selects nas 4 telas com atributos intactos para midas.js."""
    _seed_portfolio(db_session)

    expected_counts = {
        "/screener": 4,
        "/metas": 1,
        "/eventos": 2,
        "/estatisticas": 1,
    }
    total_selects = 0
    for route, count in expected_counts.items():
        resp = client.get(route)
        assert resp.status_code == 200
        soup = BeautifulSoup(resp.text, "html.parser")
        selects = soup.find_all("select")
        assert len(selects) >= count, f"Esperava >= {count} selects em {route}"
        total_selects += len(selects)
    assert total_selects >= 8


def test_fluxo_b3_atualiza_patrimonio_e_preserva_em_falha(
    client: TestClient,
    db_session: Session,
    external_mocks: MockExternalBoundary,
) -> None:
    """Atualização B3 atualiza patrimônio e preserva dados em falha total."""
    _seed_portfolio(db_session)
    external_mocks.set_quote("PETR4", 42.50)

    from app.services import quotes

    updated, failed = quotes.update_quotes(db_session)
    assert updated == 1
    assert failed == []

    external_mocks.fail_provider("brapi", "timeout")
    external_mocks.fail_provider("yfinance", "network_error")
    updated_fail, failed_fail = quotes.update_quotes(db_session)
    assert updated_fail == 0
    assert failed_fail == ["PETR4"]

    dash = client.get("/")
    assert dash.status_code == 200
    assert "425" in dash.text or "925" in dash.text
