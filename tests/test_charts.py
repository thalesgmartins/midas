"""Testes unitários do módulo puro app/services/charts.py."""

from __future__ import annotations

from datetime import date, timedelta

from app.services import charts


def test_bands_bullet_chart_renders_and_escapes() -> None:
    """Valida Bullet Chart de bandas assimétricas e escape HTML."""
    assert charts.render_bands_bullet_chart([]) is None

    res = charts.render_bands_bullet_chart(
        [
            charts.BandBulletItem("Ações <BR>", 32.5, 35.0, 30.0, 42.0),
            charts.BandBulletItem("FIIs", 18.0, 25.0, 20.0, 30.0),
            charts.BandBulletItem("Renda Fixa", 49.5, 40.0, 35.0, 45.0),
        ]
    )
    assert res is not None
    assert res.items_count == 3
    assert "<svg " in res.svg
    assert 'viewBox="0 0 460 ' in res.svg
    assert "Ações &lt;BR&gt;" in res.svg
    assert "Ações <BR>" not in res.svg
    assert "R$" not in res.svg


def test_valuation_lollipop_orders_caps_flags_traps_and_limits_top30() -> None:
    """Valida ordenação por MoS, cap [-100%, +60%], trap e limite de 30 ativos."""
    assert charts.render_valuation_lollipop_chart([]) is None

    items = [
        charts.LollipopMarginItem("BARATO3", 85.0, "barato", 0),
        charts.LollipopMarginItem("TRAP11", 25.0, "alerta", 2),
        charts.LollipopMarginItem("CARO3", -140.0, "caro", 0),
    ] + [
        charts.LollipopMarginItem(f"TKR{idx:02d}", float(idx - 10), "justo", 0)
        for idx in range(35)
    ]

    res = charts.render_valuation_lollipop_chart(items)
    assert res is not None
    assert res.items_count == 30
    assert res.clipped_count == 1  # BARATO3 (+85% > +60%); CARO3 fica fora do top 30
    assert 'viewBox="0 0 480 ' in res.svg
    assert "BARATO3" in res.svg
    assert "TRAP11 !" in res.svg
    assert 'stroke-dasharray="3 2"' in res.svg
    assert res.svg.index("BARATO3") < res.svg.index("TRAP11")


def test_scenario_fan_chart_enforces_p10_p50_p90_and_no_brl_leak() -> None:
    """Valida invariante P10<=P50<=P90 e ausência de valores em R$ no SVG."""
    assert charts.render_scenario_fan_chart([]) is None

    res = charts.render_scenario_fan_chart(
        [
            charts.FanHorizonPoint("30 dias", -6.0, 1.2, 8.5, 9400, 10120, 10850),
            charts.FanHorizonPoint("90 dias", -11.0, 3.8, 16.2, 8900, 10380, 11620),
            charts.FanHorizonPoint("12 meses", -18.5, 11.4, 34.0, 8150, 11140, 13400),
        ]
    )
    assert res is not None
    assert res.items_count == 3
    assert 'viewBox="0 0 460 ' in res.svg
    assert "<polygon " in res.svg
    assert "P90" in res.svg
    assert "P50" in res.svg
    assert "P10" in res.svg
    assert "R$" not in res.svg


def test_risk_scatter_chart_uses_rc_radius() -> None:
    """Valida Scatter Volatilidade x Peso com raio proporcional a %RC."""
    assert charts.render_risk_scatter_chart([]) is None

    res = charts.render_risk_scatter_chart(
        [
            charts.RiskScatterPoint("PETR4", 18.0, 34.0, 42.0, "Ações"),
            charts.RiskScatterPoint("TAEE11", 12.0, 16.0, 8.0, "Ações"),
        ]
    )
    assert res is not None
    assert res.items_count == 2
    assert 'viewBox="0 0 460 ' in res.svg
    assert "PETR4" in res.svg
    assert "TAEE11" in res.svg
    assert "%RC 42,0%" in res.svg


def test_base100_comparison_omits_missing_benchmarks_and_rebases() -> None:
    """Valida interseção de datas, rebase em 100 e omissão segura de benchmarks."""
    d0 = date(2026, 1, 2)
    port = [(d0 + timedelta(days=i), 1.0 + i * 0.02) for i in range(5)]
    cdi = charts.BenchmarkSeries(
        name="CDI",
        color=charts.ACCENT,
        points=tuple((d0 + timedelta(days=i), 100.0 + i * 0.5) for i in range(5)),
    )
    empty_ibov = charts.BenchmarkSeries(
        name="IBOV",
        color=charts.WARN,
        points=(),
    )

    assert charts.render_base100_comparison_chart([port[0]], [cdi]) is None

    res = charts.render_base100_comparison_chart(port, [cdi, empty_ibov])
    assert res is not None
    assert res.items_count == 5
    assert 'viewBox="0 0 480 ' in res.svg
    names = [item["name"] for item in res.legend]
    assert names == ["Carteira (TWR)", "CDI"]
    assert "IBOV" not in names
    assert res.legend[0]["value"] == "108,0"
    assert res.legend[0]["delta"] == "+8,0%"
