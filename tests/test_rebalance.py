"""Testes unitários do motor de aporte."""

import pytest

from app.services.rebalance import (
    AssetInput,
    Buy,
    ClassInput,
    Plan,
    plan_contribution,
)

CLASSES = [ClassInput(n, 25.0, 5.0) for n in ("Ações", "FIIs", "ETFs", "Renda Fixa")]


def make_portfolio(
    frozen: set[str] | None = None, ceilings: dict[str, float] | None = None
) -> list[AssetInput]:
    """Monta uma carteira de referência para os testes."""
    frozen = frozen or set()
    ceilings = ceilings or {}
    acoes = {
        "EGIE3": (6, 24.79),
        "BBAS3": (10, 14.20),
        "ITSA3": (10, 13.16),
        "WIZC3": (20, 6.24),
        "BBSE3": (2, 36.51),
    }
    fiis = {
        "GARE11": (62, 7.84, 1),
        "HGLG11": (2, 140.69, 1),
        "MXRF11": (30, 8.32, 1),
        "GGRC11": (30, 8.00, 1),
        "BTCI11": (30, 7.62, 1),
        "XPML11": (2, 83.00, 1),
        "VGHF11": (33, 3.70, 0),
        "PORD11": (16, 7.54, 1),
        "XPCA11": (16, 6.40, 1),
        "KNCR11": (1, 101.71, 0),
    }
    items = [
        AssetInput(
            t,
            "Ações",
            q * p,
            p,
            frozen=t in frozen,
            price_ceiling=ceilings.get(t),
        )
        for t, (q, p) in acoes.items()
    ]
    for t, (q, p, w) in fiis.items():
        items.append(AssetInput(t, "FIIs", q * p, p, weight=w))
    items.append(AssetInput("WRLD11", "ETFs", 159.36, 159.36))
    items.append(AssetInput("CDB", "Renda Fixa", 791.73, 0, divisible=True))
    return items


def by_ticker(plan: Plan) -> dict[str, Buy]:
    """Indexa as compras sugeridas pelo ticker."""
    return {b.ticker: b for b in plan.buys}


def test_aporte_400_carteira_atual() -> None:
    """Valida: Aporte 400 carteira atual."""
    plan = plan_contribution(400, CLASSES, make_portfolio())
    buys = by_ticker(plan)
    assert round(plan.total_before, 2) == 3669.76
    assert buys["WRLD11"].units == 2
    assert buys["BBSE3"].units == 2
    assert not any(b.class_name == "FIIs" for b in plan.buys)
    assert round(sum(b.amount for b in plan.buys), 2) == 400.00


def test_ativo_em_revisao_nao_recebe() -> None:
    """Valida: Ativo em revisao nao recebe."""
    plan = plan_contribution(2000, CLASSES, make_portfolio(frozen={"BBAS3", "WIZC3"}))
    buys = by_ticker(plan)
    assert "BBAS3" not in buys and "WIZC3" not in buys
    assert any(e.ticker == "BBAS3" for e in plan.excluded)


def test_preco_teto_bloqueia() -> None:
    """Valida: Preco teto bloqueia."""
    plan = plan_contribution(400, CLASSES, make_portfolio(ceilings={"BBSE3": 30.0}))
    assert "BBSE3" not in by_ticker(plan)
    assert any(e.ticker == "BBSE3" and "teto" in e.reason for e in plan.excluded)


def test_banda_metade_dobro() -> None:
    """Valida: Banda metade dobro."""
    classes = [
        ClassInput(n, 25.0, 5.0, band_mode="half_double")
        for n in ("Ações", "FIIs", "ETFs", "Renda Fixa")
    ]
    plan = plan_contribution(400, classes, make_portfolio())
    # Meta 25% -> banda 12,5% a 50%: Ações (16,9%) fica dentro; só ETFs (4,3%) abaixo.
    by_class = {c.name: c for c in plan.classes}
    assert by_class["ETFs"].eligible is True
    assert by_class["Ações"].eligible is False
    assert by_class["ETFs"].band_low == 12.5
    assert by_class["ETFs"].band_high == 50.0


def test_aporte_negativo_ou_nao_finito_rejeitado_e_zero_valido() -> None:
    """Rejeita valores negativos ou não finitos e aceita aporte igual a zero."""
    portfolio = make_portfolio()
    with pytest.raises(ValueError, match="finito não negativo"):
        plan_contribution(-100.0, CLASSES, portfolio)
    with pytest.raises(ValueError, match="finito não negativo"):
        plan_contribution(float("nan"), CLASSES, portfolio)
    with pytest.raises(ValueError, match="finito não negativo"):
        plan_contribution(float("inf"), CLASSES, portfolio)

    zero_plan = plan_contribution(0.0, CLASSES, portfolio)
    assert zero_plan.buys == []
    assert zero_plan.leftover == 0.0


def test_sobra_nao_vai_para_reserva_com_peso_zero_ou_congelada() -> None:
    """Impede que sobra de caixa entre em reserva divisível congelada ou peso 0."""
    classes = [ClassInput("Ações", 50.0, 5.0), ClassInput("Renda Fixa", 50.0, 5.0)]
    assets_zero = [
        AssetInput("PETR4", "Ações", 0.0, 30.0, weight=1.0),
        AssetInput("CDB", "Renda Fixa", 100.0, 0.0, weight=0.0, divisible=True),
    ]
    plan_zero = plan_contribution(50.0, classes, assets_zero)
    assert "CDB" not in by_ticker(plan_zero)
    assert any(e.ticker == "CDB" for e in plan_zero.excluded)
    assert plan_zero.leftover == 20.0

    cdb_frozen = AssetInput(
        "CDB",
        "Renda Fixa",
        100.0,
        0.0,
        weight=1.0,
        divisible=True,
        frozen=True,
    )
    assets_frozen = [
        AssetInput("PETR4", "Ações", 0.0, 30.0, weight=1.0),
        cdb_frozen,
    ]
    plan_frozen = plan_contribution(50.0, classes, assets_frozen)
    assert "CDB" not in by_ticker(plan_frozen)
    assert any(e.ticker == "CDB" for e in plan_frozen.excluded)
    assert plan_frozen.leftover == 20.0


def test_deficit_classe_respeita_otimalidade_quadratica_e_excluidos() -> None:
    """Garante erro quadrático ótimo (overshoot < price/2) sem violar classes."""
    # (a) Cotas discretas em ETFs podem ultrapassar deficit_after por < price / 2
    assets_ref = make_portfolio()
    plan_ref = plan_contribution(2000.0, CLASSES, assets_ref)
    rep_ref = {c.name: c for c in plan_ref.classes}
    max_price_by_class: dict[str, float] = {}
    for asset in assets_ref:
        if not asset.divisible:
            max_price_by_class[asset.class_name] = max(
                max_price_by_class.get(asset.class_name, 0.0), asset.price
            )
    for cname, rep in rep_ref.items():
        spent = sum(b.amount for b in plan_ref.buys if b.class_name == cname)
        allowance = max_price_by_class.get(cname, 0.0) / 2.0
        assert spent <= max(0.0, rep.deficit_after) + allowance + 1e-6

    # (b) Classe com ativo congelado e ativo ativo em sobrepeso
    classes = [ClassInput("Ações", 50.0, 5.0), ClassInput("Renda Fixa", 50.0, 5.0)]
    assets = [
        AssetInput("FROZ3", "Ações", 200.0, 20.0, weight=1.0, frozen=True),
        AssetInput("OVER3", "Ações", 150.0, 15.0, weight=1.0),
        AssetInput("UNDER3", "Ações", 50.0, 10.0, weight=1.0),
        AssetInput("CDB", "Renda Fixa", 600.0, 0.0, weight=1.0, divisible=True),
    ]
    plan_mixed = plan_contribution(200.0, classes, assets)
    acoes_rep = next(c for c in plan_mixed.classes if c.name == "Ações")
    acoes_spent = sum(b.amount for b in plan_mixed.buys if b.class_name == "Ações")
    assert acoes_spent <= max(0.0, acoes_rep.deficit_after) + 1e-6


def test_preco_teto_zero_bloqueia_compras() -> None:
    """Garante que price_ceiling == 0.0 bloqueie ativo com preço positivo."""
    plan = plan_contribution(400.0, CLASSES, make_portfolio(ceilings={"BBSE3": 0.0}))
    assert "BBSE3" not in by_ticker(plan)
    assert any(e.ticker == "BBSE3" and "teto" in e.reason for e in plan.excluded)


def test_subcent_divisible_gap_nao_emite_compra_zero() -> None:
    """Evita Buy com valor zero em déficit sub-centavo e conserva caixa."""
    classes = [
        ClassInput("RF0", 40.0, 50.0),
        ClassInput("RF1", 10.0, 50.0),
        ClassInput("Acoes", 50.0, 50.0),
    ]
    assets = [
        AssetInput("CDB0", "RF0", 50.0, 1.0, 1.0, divisible=True),
        AssetInput("CDB1", "RF1", 10.997, 1.0, 1.0, divisible=True),
        AssetInput("PETR4", "Acoes", 39.003, 10.0, 1.0, divisible=False),
    ]
    plan = plan_contribution(10.01, classes, assets)
    assert all(b.amount > 0 for b in plan.buys)
    assert round(sum(b.amount for b in plan.buys) + plan.leftover, 2) == 10.01
    assert "CDB1" not in by_ticker(plan)
    assert by_ticker(plan)["PETR4"].amount == 10.0
    assert by_ticker(plan)["CDB0"].amount == 0.01
    assert plan.leftover == 0.0


def test_rebalance_risk_flags_bloqueia_2_e_avisa_1() -> None:
    """Ativo com >=2 risk_flags é excluído; com 1 flag permanece elegível com aviso."""
    classes = [ClassInput("Ações", 100.0, 5.0)]
    assets = [
        AssetInput(
            "TRAP3",
            "Ações",
            100.0,
            10.0,
            risk_flags=("Queda forte (-40%)", "Alavancagem alta"),
        ),
        AssetInput(
            "WARN3",
            "Ações",
            100.0,
            10.0,
            risk_flags=("Queda forte (-31%)",),
        ),
    ]
    plan = plan_contribution(100.0, classes, assets)
    buys = by_ticker(plan)
    assert "TRAP3" not in buys
    assert any(
        e.ticker == "TRAP3" and e.reason.startswith("Alerta anti-value-trap:")
        for e in plan.excluded
    )
    assert "WARN3" in buys
    assert any("anti-value-trap" in r for r in buys["WARN3"].reasons)


def test_rebalance_sobra_respeita_banda_superior_de_rf_e_motivo_sobrealocada() -> None:
    """Sobra fica em leftover se RF estiver acima da banda ou estourar band_high."""
    classes = [ClassInput("Ações", 70.0, 5.0), ClassInput("Renda Fixa", 30.0, 5.0)]
    # RF em 40% (> band_high 35%): motivo sobrealocada e sobra fica em caixa
    assets = [
        AssetInput("PETR4", "Ações", 600.0, 80.0),
        AssetInput("CDB", "Renda Fixa", 400.0, 0.0, divisible=True),
    ]
    plan = plan_contribution(100.0, classes, assets)
    rf_rep = next(c for c in plan.classes if c.name == "Renda Fixa")
    assert "acima da banda (sobrealocada)" in rf_rep.reason
    assert "CDB" not in by_ticker(plan)
    assert plan.leftover == 20.0  # 100 - 80 (1 cota PETR4) = 20 retidos em caixa

    # Classe acima da meta mas dentro da banda -> motivo "acima da meta"
    assets_in_band = [
        AssetInput("PETR4", "Ações", 670.0, 80.0),
        AssetInput("CDB", "Renda Fixa", 330.0, 0.0, divisible=True),  # 33% <= 35%
    ]
    plan2 = plan_contribution(100.0, classes, assets_in_band)
    rf_rep2 = next(c for c in plan2.classes if c.name == "Renda Fixa")
    assert rf_rep2.reason.endswith("acima da meta")
    # Projeção pós-sobra: (330 + 20) / 1100 = 31.8% <= 35% -> sobra vai para CDB
    assert by_ticker(plan2)["CDB"].amount == 20.0
    assert plan2.leftover == 0.0


def test_excluded_by_category_agrupa_motivos_canonicos_com_detalhe() -> None:
    """Agrupa ativos excluídos pela chave antes de '(' preservando detalhe."""
    plan = plan_contribution(
        400.0,
        CLASSES,
        make_portfolio(
            frozen={"EGIE3"},
            ceilings={"BBSE3": 30.0, "BBAS3": 10.0},
        ),
    )
    cats = dict(plan.excluded_by_category)
    assert "Acima do preço teto" in cats
    teto_items = dict(cats["Acima do preço teto"])
    assert set(teto_items.keys()) == {"BBSE3", "BBAS3"}
    assert ">" in teto_items["BBSE3"]
    assert "Em revisão" in cats
    assert cats["Em revisão"] == [("EGIE3", "tese congelada")]


def test_bandas_assimetricas_bounds_labels_e_elegibilidade() -> None:
    """Valida limites assimétricos, rótulos amigáveis e fallback para band_pp."""
    from app.services.rebalance import band_bounds, format_band_pp_label

    assert band_bounds(25.0, 5.0, "pp") == (20.0, 30.0)
    assert band_bounds(25.0, 5.0, "pp", 3.0, 10.0) == (22.0, 35.0)
    assert band_bounds(25.0, 5.0, "pp", None, 12.0) == (20.0, 37.0)
    assert band_bounds(20.0, 5.0, "half_double", 3.0, 10.0) == (10.0, 40.0)

    assert format_band_pp_label(5.0, 5.0) == "±5 p.p."
    assert format_band_pp_label(5.0, 10.0) == "-5/+10 p.p."

    # Ações: meta 50%, banda -5/+15 (45%..65%) -> em 60% ainda dentro da banda
    # Renda Fixa: meta 50%, banda -2/+5 (48%..55%) -> em 40% abaixo da banda
    classes = [
        ClassInput("Ações", 50.0, 5.0, "pp", band_down_pp=5.0, band_up_pp=15.0),
        ClassInput("Renda Fixa", 50.0, 2.0, "pp", band_down_pp=2.0, band_up_pp=5.0),
    ]
    assets = [
        AssetInput("BBAS3", "Ações", 600.0, 20.0),
        AssetInput("CDB", "Renda Fixa", 400.0, 0.0, divisible=True),
    ]
    plan = plan_contribution(100.0, classes, assets)
    acoes_rep = next(c for c in plan.classes if c.name == "Ações")
    rf_rep = next(c for c in plan.classes if c.name == "Renda Fixa")
    assert acoes_rep.band_low == 45.0
    assert acoes_rep.band_high == 65.0
    assert acoes_rep.resolved_band_down_pp == 5.0
    assert acoes_rep.resolved_band_up_pp == 15.0
    assert "sobrealocada" not in acoes_rep.reason
    assert rf_rep.eligible is True
    assert by_ticker(plan)["CDB"].amount == 100.0


def test_rebalance_buy_decorrelates_selo_e_motivo() -> None:
    """Marca decorrelates=True e adiciona motivo quando avg_portfolio_corr < 0.15."""
    classes = [ClassInput("Ações", 100.0, 5.0)]
    assets = [
        AssetInput("SHLD3", "Ações", 100.0, 20.0, avg_portfolio_corr=0.08),
        AssetInput("CORR3", "Ações", 100.0, 20.0, avg_portfolio_corr=0.42),
    ]
    plan = plan_contribution(100.0, classes, assets)
    buys = by_ticker(plan)
    assert buys["SHLD3"].decorrelates is True
    assert "Descorrelaciona a carteira" in buys["SHLD3"].reasons
    assert buys["CORR3"].decorrelates is False
    assert "Descorrelaciona a carteira" not in buys["CORR3"].reasons


def test_alembic_0010_upgrade_and_downgrade(tmp_path: object) -> None:
    """Valida upgrade e downgrade da migração 0010_add_asymmetric_bands em SQLite."""
    from pathlib import Path
    from unittest.mock import patch

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, inspect

    assert isinstance(tmp_path, Path)
    db_file = tmp_path / "test_0010.db"
    db_url = f"sqlite:///{db_file}"
    cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", db_url)

    with patch("app.core.config.DATABASE_URL", db_url):
        command.upgrade(cfg, "head")
        eng = create_engine(db_url)
        cols_up = {c["name"] for c in inspect(eng).get_columns("assetclass")}
        assert {"band_down_pp", "band_up_pp"}.issubset(cols_up)

        command.downgrade(cfg, "0009_add_rf_fields")
        cols_down = {c["name"] for c in inspect(eng).get_columns("assetclass")}
        assert "band_down_pp" not in cols_down
        assert "band_up_pp" not in cols_down

        command.upgrade(cfg, "head")
        cols_reup = {c["name"] for c in inspect(eng).get_columns("assetclass")}
        assert {"band_down_pp", "band_up_pp"}.issubset(cols_reup)
        eng.dispose()


def test_metas_post_bandas_assimetricas_e_retrocompat_v1() -> None:
    """POST /metas aceita down/up e legado band, rejeita negativos e expõe API v1."""
    from fastapi.testclient import TestClient
    from sqlmodel import Session, select

    from app.database.models import Asset, AssetClass
    from app.database.session import engine
    from app.main import app

    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=50.0, band_pp=5.0, sort_order=1)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None
        cid = cls.id
        session.add(
            Asset(
                ticker="BBAS3",
                asset_class_id=cid,
                quantity=10,
                avg_price=20.0,
                current_price=25.0,
            )
        )
        session.commit()

    with TestClient(app) as client:
        # Envio assimétrico down/up
        resp = client.post(
            "/metas",
            data={
                f"target_{cid}": "50",
                f"down_{cid}": "4",
                f"up_{cid}": "12",
                f"mode_{cid}": "pp",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303

        snap = client.get("/api/v1/portfolio/snapshot")
        assert snap.status_code == 200
        cls_json = snap.json()["classes"][0]
        assert cls_json["band_pp"] == 4.0
        assert cls_json["band_down_pp"] == 4.0
        assert cls_json["band_up_pp"] == 12.0
        assert cls_json["band_low"] == 46.0
        assert cls_json["band_high"] == 62.0

        sim = client.post("/api/v1/contributions/simulate", json={"amount": 100.0})
        assert sim.status_code == 200
        sim_cls = sim.json()["plan"]["classes"][0]
        assert sim_cls["band_down_pp"] == 4.0
        assert sim_cls["band_up_pp"] == 12.0

        # Envio negativo -> HTTP 422
        bad = client.post(
            "/metas",
            data={f"target_{cid}": "50", f"down_{cid}": "-2", f"up_{cid}": "5"},
        )
        assert bad.status_code == 422

        # Envio legado apenas com band_{id} -> retrocompatível
        legacy = client.post(
            "/metas",
            data={f"target_{cid}": "50", f"band_{cid}": "6", f"mode_{cid}": "pp"},
            follow_redirects=False,
        )
        assert legacy.status_code == 303

    with Session(engine) as session:
        updated = session.exec(select(AssetClass).where(AssetClass.id == cid)).first()
        assert updated is not None
        assert updated.band_pp == 6.0
        assert updated.band_down_pp == 6.0
        assert updated.band_up_pp == 6.0


def test_hierarchical_rebalance_3_levels_effective_targets_and_path() -> None:
    """Árvore de 3 níveis calcula meta global efetiva, cascata e hierarchy_path."""
    classes = [
        ClassInput("FIIs", 100.0, 5.0),
        ClassInput("Tijolo", 100.0, 5.0, parent_name="FIIs"),
        ClassInput("Logística", 60.0, 5.0, parent_name="Tijolo"),
        ClassInput("Shoppings", 40.0, 5.0, parent_name="Tijolo"),
    ]
    assets = [
        AssetInput("HGLG11", "Logística", 100.0, 100.0),  # 25% global vs meta 60%
        AssetInput("XPML11", "Shoppings", 300.0, 100.0),  # 75% global vs meta 40%
    ]
    plan = plan_contribution(200.0, classes, assets)
    buys = by_ticker(plan)
    assert "HGLG11" in buys
    assert "XPML11" not in buys
    assert buys["HGLG11"].units == 2
    assert buys["HGLG11"].hierarchy_path == "FIIs › Tijolo › Logística"

    by_cls = {c.name: c for c in plan.classes}
    assert pytest.approx(by_cls["Logística"].target_pct) == 60.0
    assert pytest.approx(by_cls["Shoppings"].target_pct) == 40.0


def test_hierarchical_rebalance_sibling_redistribution_before_parent() -> None:
    """Folha sem ativo elegível redistribui primeiro ao irmão na subárvore."""
    classes = [
        ClassInput("Ações", 50.0, 5.0),
        ClassInput("FIIs", 50.0, 5.0),
        ClassInput("Tijolo", 50.0, 5.0, parent_name="FIIs"),
        ClassInput("Papel", 50.0, 5.0, parent_name="FIIs"),
    ]
    # Total inicial: 1000. Meta após +400 -> Total 1400 (Ações 700, FIIs 700).
    # Ações já tem 700; FIIs tem apenas 300 (deficit 400).
    # Tijolo tem ativo congelado (sem elegível); irmão Papel absorve os 400 de FIIs!
    assets = [
        AssetInput("ITUB4", "Ações", 700.0, 35.0),
        AssetInput("HGLG11", "Tijolo", 200.0, 100.0, frozen=True),
        AssetInput("MXRF11", "Papel", 100.0, 10.0),
    ]
    plan = plan_contribution(400.0, classes, assets)
    buys = by_ticker(plan)
    assert "ITUB4" not in buys
    assert "HGLG11" not in buys
    assert buys["MXRF11"].amount == pytest.approx(400.0)
    assert buys["MXRF11"].hierarchy_path == "FIIs › Papel"
