"""Testes de validação de entrada e rotas web de cálculos/aportes."""

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.api.web import _parse_number
from app.database.models import Asset, AssetClass
from app.database.session import engine
from app.main import app


def test_parse_number_aceita_ptbr_e_rejeita_invalidos() -> None:
    """Garante conversão pt-BR/en-US e rejeição de vazios ou textos inválidos."""
    assert _parse_number("1.500") == 1500.0
    assert _parse_number("1.234,56") == 1234.56
    assert _parse_number("R$ 400,50") == 400.50
    assert _parse_number("1500.25") == 1500.25
    for invalid in ("", "   ", "abc", "nan", "inf"):
        try:
            _parse_number(invalid)
        except ValueError:
            continue
        raise AssertionError(f"Esperava ValueError para {invalid!r}")


def test_rotas_calculo_retornam_422_para_entradas_invalidas() -> None:
    """Entradas inválidas em rotas de cálculo retornam HTTP 422."""
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        asset = Asset(
            ticker="PETR4",
            asset_class_id=cls.id,
            segment="Energia",
            quantity=10.0,
            avg_price=30.0,
            current_price=35.0,
            weight=1.0,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        asset_id = asset.id

    client = TestClient(app)

    resp = client.post("/aporte/simular", data={"valor": "abc"})
    assert resp.status_code == 422

    resp_zero = client.post("/aporte/simular", data={"valor": "-100"})
    assert resp_zero.status_code == 422

    resp_goals = client.post(
        "/risco/metas",
        data={"aporte_mensal": "-50", "taxa_anual": "10"},
    )
    assert resp_goals.status_code == 422

    resp_asset = client.post(f"/ativos/{asset_id}", data={"weight": "-1"})
    assert resp_asset.status_code == 422


def test_aporte_simular_e_aplicar_com_snapshot() -> None:
    """Simulação gera snapshot e /aporte/aplicar executa o plano confirmado."""
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        asset = Asset(
            ticker="WEGE3",
            asset_class_id=cls.id,
            segment="Bens Industriais",
            quantity=10.0,
            avg_price=40.0,
            current_price=50.0,
            weight=1.0,
        )
        session.add(asset)
        session.commit()

    client = TestClient(app)
    sim = client.post("/aporte/simular", data={"valor": "1.000"})
    assert sim.status_code == 200
    assert 'name="snapshot"' in sim.text

    # Mesmo se o preço mudar no banco antes da confirmação, o snapshot mantém o plano
    with Session(engine) as session:
        stored = session.exec(select(Asset).where(Asset.ticker == "WEGE3")).first()
        assert stored is not None
        stored.current_price = 99.0
        session.add(stored)
        session.commit()

    import re

    match = re.search(r'name="snapshot" value="([^"]+)"', sim.text)
    assert match is not None
    import html

    snapshot_val = html.unescape(match.group(1))
    apply_resp = client.post(
        "/aporte/aplicar",
        data={"valor": "1000.0", "snapshot": snapshot_val},
    )
    assert apply_resp.status_code == 200

    with Session(engine) as session:
        updated = session.exec(select(Asset).where(Asset.ticker == "WEGE3")).first()
        assert updated is not None
        assert updated.quantity == 30.0
