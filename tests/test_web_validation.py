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


def test_edicao_inline_renda_fixa_valida_e_rejeita_422() -> None:
    """Permite editar metadados RF (custo, indexador, taxa, data) e valida 422."""
    from datetime import date
    from unittest.mock import patch

    with Session(engine) as session:
        cls_rf = AssetClass(name="Renda Fixa", target_pct=100.0)
        session.add(cls_rf)
        session.commit()
        session.refresh(cls_rf)
        assert cls_rf.id is not None
        cdb = Asset(
            ticker="CDB - Inter - 100% CDI",
            asset_class_id=cls_rf.id,
            segment="Renda Fixa · Pós-fixado",
            divisible=True,
            balance=795.36,
            weight=1.0,
        )
        session.add(cdb)
        session.commit()
        session.refresh(cdb)
        assert cdb.id is not None
        cdb_id = cdb.id

    with TestClient(app) as client:
        ok = client.post(
            f"/ativos/{cdb_id}",
            data={
                "principal_cost": "753,17",
                "rf_indexer": "cdi",
                "rf_rate_pct": "100",
                "rf_start_date": "2026-01-02",
            },
        )
        assert ok.status_code == 204

        with Session(engine) as session:
            stored = session.get(Asset, cdb_id)
            assert stored is not None
            assert stored.principal_cost == 753.17
            assert stored.rf_indexer == "CDI"
            assert stored.rf_rate_pct == 100.0
            assert stored.rf_start_date == date(2026, 1, 2)

        # Validações 422
        assert (
            client.post(f"/ativos/{cdb_id}", data={"principal_cost": "-10"}).status_code
            == 422
        )
        assert (
            client.post(f"/ativos/{cdb_id}", data={"rf_indexer": "SELIC"}).status_code
            == 422
        )
        assert (
            client.post(f"/ativos/{cdb_id}", data={"rf_rate_pct": "nan"}).status_code
            == 422
        )
        assert (
            client.post(
                f"/ativos/{cdb_id}", data={"rf_start_date": "02/01/2026"}
            ).status_code
            == 422
        )

        # Limpeza dos campos opcionais
        clear = client.post(
            f"/ativos/{cdb_id}",
            data={
                "principal_cost": "",
                "rf_indexer": "",
                "rf_rate_pct": "",
                "rf_start_date": "",
            },
        )
        assert clear.status_code == 204
        with Session(engine) as session:
            cleared = session.get(Asset, cdb_id)
            assert cleared is not None
            assert cleared.principal_cost is None
            assert cleared.rf_indexer is None
            assert cleared.rf_rate_pct is None
            assert cleared.rf_start_date is None

        # Botão discreto de recálculo RF via CDI
        with patch(
            "app.services.benchmarks.update_fixed_income_balances", return_value=1
        ):
            recalc = client.post("/renda-fixa/recalcular")
            assert recalc.status_code == 200


def test_metas_aceita_band_down_up_aliases_e_rejeita_invalidos() -> None:
    """POST /metas aceita aliases band_down_/band_up_ e rejeita inválidos (422)."""
    from app.database.models import AssetClass

    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=50.0, band_pp=5.0, sort_order=1)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        cid = cls.id

    with TestClient(app) as client:
        ok = client.post(
            "/metas",
            data={
                f"target_{cid}": "55",
                f"band_down_{cid}": "3",
                f"band_up_{cid}": "10",
                f"mode_{cid}": "pp",
            },
            follow_redirects=False,
        )
        assert ok.status_code == 303

        bad_up = client.post(
            "/metas",
            data={f"target_{cid}": "55", f"down_{cid}": "3", f"up_{cid}": "-1"},
        )
        assert bad_up.status_code == 422

        bad_nan = client.post(
            "/metas",
            data={f"target_{cid}": "55", f"down_{cid}": "nan", f"up_{cid}": "5"},
        )
        assert bad_nan.status_code == 422

    with Session(engine) as session:
        saved = session.get(AssetClass, cid)
        assert saved is not None
        assert saved.target_pct == 55.0
        assert saved.band_down_pp == 3.0
        assert saved.band_up_pp == 10.0
        assert saved.band_pp == 3.0
