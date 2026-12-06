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
