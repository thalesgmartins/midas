"""Gerador puro de gráficos SVG analíticos Precision Chiaroscuro (zero CDN).

Todas as funções recebem dataclasses imutáveis ou sequências primitivas, sem
dependência de SQLModel, FastAPI ou rede, garantindo determinismo, segurança
XSS via ``html.escape`` e compatibilidade com Modo Privacidade.
"""

from __future__ import annotations

import html
import math
from dataclasses import dataclass
from datetime import date

VOID = "#050505"
SURFACE = "#0e0e10"
RECESSED = "#09090b"
BORDER = "#232328"
BORDER_ACTIVE = "#45454d"
TEXT_PRIMARY = "#f5f5f7"
TEXT_SECONDARY = "#a8a8b2"
TEXT_META = "#8c8c96"
ACCENT = "#22c55e"
WARN = "#e5c07b"
DANGER = "#f08080"

LOLLIPOP_MIN_PCT = -100.0
LOLLIPOP_MAX_PCT = 60.0


@dataclass(frozen=True)
class BandBulletItem:
    """Classe de ativo para o Bullet Chart de alocação e bandas assimétricas."""

    name: str
    current_pct: float
    target_pct: float
    band_low: float
    band_high: float


@dataclass(frozen=True)
class LollipopMarginItem:
    """Ativo para o Lollipop Divergente de margem de segurança vs preço teto."""

    ticker: str
    margin_pct: float
    status: str
    risk_flags_count: int = 0


@dataclass(frozen=True)
class FanHorizonPoint:
    """Horizonte do Cone de Cenários (P10, P50, P90)."""

    label: str
    p10_pct: float
    p50_pct: float
    p90_pct: float
    p10_value: float = 0.0
    p50_value: float = 0.0
    p90_value: float = 0.0


@dataclass(frozen=True)
class RiskScatterPoint:
    """Ponto do Scatter Volatilidade x Peso com raio proporcional a %RC."""

    ticker: str
    weight_pct: float
    annual_vol_pct: float
    risk_contribution_pct: float = 0.0
    class_name: str = ""


@dataclass(frozen=True)
class BenchmarkSeries:
    """Série temporal de benchmark para comparação Base 100."""

    name: str
    color: str
    points: tuple[tuple[date, float], ...]
    dashed: bool = False


@dataclass(frozen=True)
class ChartSvg:
    """Envelope de saída de um gráfico SVG pronto para embutir em template."""

    svg: str
    aria_label: str
    items_count: int
    clipped_count: int = 0
    legend: tuple[dict[str, str], ...] = ()


def _fmt_num(val: float, digits: int = 1, signed: bool = False) -> str:
    fmt = f"{val:+.{digits}f}" if signed else f"{val:.{digits}f}"
    return fmt.replace(".", ",")


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _svg_wrap(
    width: int,
    height: int,
    aria_label: str,
    body: list[str],
) -> str:
    safe_label = html.escape(aria_label, quote=True)
    inner = "\n".join(body)
    return (
        f'<svg viewBox="0 0 {width} {height}" width="100%" '
        f'role="img" aria-label="{safe_label}" '
        f'class="block w-full h-auto pc-svg-chart" '
        f'xmlns="http://www.w3.org/2000/svg">\n'
        f"{inner}\n"
        f"</svg>"
    )


def render_bands_bullet_chart(
    items: list[BandBulletItem],
    width: int = 640,
) -> ChartSvg | None:
    """Gera Bullet Chart SVG de alocação real vs faixa [band_low, band_high] e meta.

    Args:
        items: Classes com percentual real, meta e limites inferior/superior.
        width: Largura lógica do ``viewBox`` em pixels.

    Returns:
        ``ChartSvg`` pronto para renderização ou ``None`` se ``items`` vazio.
    """
    valid = [
        it
        for it in items
        if math.isfinite(it.current_pct)
        and math.isfinite(it.target_pct)
        and (it.current_pct > 0 or it.target_pct > 0)
    ]
    if not valid:
        return None

    max_val = max(max(it.current_pct, it.target_pct, it.band_high) for it in valid)
    axis_max = max(25.0, min(100.0, math.ceil(max_val / 10.0) * 10.0 + 5.0))

    label_w = 132
    right_w = 112
    plot_x = label_w
    plot_w = max(160, width - label_w - right_w)
    row_h = 34
    top_pad = 16
    bottom_pad = 26
    height = top_pad + len(valid) * row_h + bottom_pad

    def sx(pct: float) -> float:
        return plot_x + _clamp(pct, 0.0, axis_max) / axis_max * plot_w

    body: list[str] = []

    # Grade vertical sutil
    ticks = [0.0, axis_max * 0.25, axis_max * 0.5, axis_max * 0.75, axis_max]
    for tick in ticks:
        tx = sx(tick)
        body.append(
            f'<line x1="{tx:.1f}" y1="{top_pad - 4}" '
            f'x2="{tx:.1f}" y2="{height - bottom_pad}" '
            f'stroke="{BORDER}" stroke-width="1"/>'
        )
        body.append(
            f'<text x="{tx:.1f}" y="{height - 8}" text-anchor="middle" '
            f'fill="{TEXT_META}" font-family="IBM Plex Mono, monospace" '
            f'font-size="10">{_fmt_num(tick, 0)}%</text>'
        )

    for idx, it in enumerate(valid):
        cy = top_pad + idx * row_h + row_h / 2.0
        track_y = cy - 7.0
        band_x1 = sx(it.band_low)
        band_x2 = sx(it.band_high)
        bar_w = max(0.0, sx(it.current_pct) - plot_x)
        target_x = sx(it.target_pct)

        if it.current_pct < it.band_low - 1e-6:
            bar_color = WARN
        elif it.current_pct > it.band_high + 1e-6:
            bar_color = DANGER
        else:
            bar_color = ACCENT

        safe_name = html.escape(it.name)
        tip = html.escape(
            f"{it.name}: real {_fmt_num(it.current_pct)}% · "
            f"meta {_fmt_num(it.target_pct)}% · "
            f"banda [{_fmt_num(it.band_low)}%, {_fmt_num(it.band_high)}%]"
        )
        body.append(f"<g><title>{tip}</title>")
        body.append(
            f'<text x="{label_w - 10}" y="{cy + 4:.1f}" text-anchor="end" '
            f'fill="{TEXT_PRIMARY}" font-family="Instrument Sans, sans-serif" '
            f'font-size="11.5" font-weight="500">{safe_name}</text>'
        )
        # Trilho de fundo
        body.append(
            f'<rect x="{plot_x}" y="{track_y:.1f}" width="{plot_w}" height="14" '
            f'fill="{RECESSED}" stroke="{BORDER}" stroke-width="1"/>'
        )
        # Faixa da banda assimétrica
        band_w = max(2.0, band_x2 - band_x1)
        body.append(
            f'<rect x="{band_x1:.1f}" y="{track_y:.1f}" width="{band_w:.1f}" '
            f'height="14" fill="#26262e" stroke="{BORDER_ACTIVE}" stroke-width="1"/>'
        )
        # Barra de alocação real
        body.append(
            f'<rect x="{plot_x}" y="{cy - 3.5:.1f}" width="{bar_w:.1f}" '
            f'height="7" fill="{bar_color}"/>'
        )
        # Tick vertical de meta
        body.append(
            f'<line x1="{target_x:.1f}" y1="{cy - 10.5:.1f}" '
            f'x2="{target_x:.1f}" y2="{cy + 10.5:.1f}" '
            f'stroke="{TEXT_PRIMARY}" stroke-width="2"/>'
        )
        # Texto numérico à direita
        body.append(
            f'<text x="{plot_x + plot_w + 10}" y="{cy + 4:.1f}" text-anchor="start" '
            f'fill="{TEXT_SECONDARY}" font-family="IBM Plex Mono, monospace" '
            f'font-size="10.5">{_fmt_num(it.current_pct)}% / '
            f"{_fmt_num(it.target_pct, 0)}%</text>"
        )
        body.append("</g>")

    aria = "Bullet chart de alocação real versus bandas e metas por classe"
    return ChartSvg(
        svg=_svg_wrap(width, height, aria, body),
        aria_label=aria,
        items_count=len(valid),
    )


def render_valuation_lollipop_chart(
    items: list[LollipopMarginItem],
    max_items: int = 30,
    width: int = 720,
) -> ChartSvg | None:
    """Gera Lollipop Divergente SVG de Margem de Segurança vs Preço Teto.

    Ordena por margem decrescente, limita ao top ``max_items`` (padrão 30),
    aplica cap em ``[-100%, +60%]`` sinalizando valores cortados e destaca
    ativos em ``alerta``/trap.

    Args:
        items: Ativos com margem de segurança calculada.
        max_items: Limite máximo de linhas no gráfico.
        width: Largura lógica do ``viewBox``.

    Returns:
        ``ChartSvg`` pronto ou ``None`` se não houver ativos com margem válida.
    """
    valid = [it for it in items if math.isfinite(it.margin_pct)]
    if not valid:
        return None

    ordered = sorted(valid, key=lambda it: (-it.margin_pct, it.ticker))[:max_items]
    label_w = 88
    right_w = 78
    plot_x = label_w
    plot_w = max(200, width - label_w - right_w)
    row_h = 24
    top_pad = 18
    bottom_pad = 26
    height = top_pad + len(ordered) * row_h + bottom_pad

    span = LOLLIPOP_MAX_PCT - LOLLIPOP_MIN_PCT

    def sx(pct: float) -> float:
        return (
            plot_x
            + (_clamp(pct, LOLLIPOP_MIN_PCT, LOLLIPOP_MAX_PCT) - LOLLIPOP_MIN_PCT)
            / span
            * plot_w
        )

    zero_x = sx(0.0)
    body: list[str] = []

    for tick in (-100.0, -50.0, 0.0, 30.0, 60.0):
        tx = sx(tick)
        stroke = BORDER_ACTIVE if tick == 0.0 else BORDER
        sw = "1.5" if tick == 0.0 else "1"
        body.append(
            f'<line x1="{tx:.1f}" y1="{top_pad - 6}" '
            f'x2="{tx:.1f}" y2="{height - bottom_pad}" '
            f'stroke="{stroke}" stroke-width="{sw}"/>'
        )
        body.append(
            f'<text x="{tx:.1f}" y="{height - 8}" text-anchor="middle" '
            f'fill="{TEXT_META}" font-family="IBM Plex Mono, monospace" '
            f'font-size="10">{_fmt_num(tick, 0, signed=tick != 0)}%</text>'
        )

    clipped_count = 0
    for idx, it in enumerate(ordered):
        cy = top_pad + idx * row_h + row_h / 2.0
        clipped_hi = it.margin_pct > LOLLIPOP_MAX_PCT
        clipped_lo = it.margin_pct < LOLLIPOP_MIN_PCT
        is_clipped = clipped_hi or clipped_lo
        if is_clipped:
            clipped_count += 1

        px = sx(it.margin_pct)
        is_trap = it.status == "alerta" or it.risk_flags_count >= 2
        if is_trap:
            color = DANGER
        elif it.margin_pct >= 0.0:
            color = ACCENT
        elif it.margin_pct >= -15.0:
            color = WARN
        else:
            color = DANGER

        safe_tk = html.escape(it.ticker)
        suffix = " !" if is_trap else ""
        val_txt = _fmt_num(it.margin_pct, 1, signed=True) + "%"
        if clipped_hi:
            val_txt = f"{val_txt} →"
        elif clipped_lo:
            val_txt = f"← {val_txt}"

        tip = html.escape(
            f"{it.ticker}: margem {_fmt_num(it.margin_pct, 1, signed=True)}% · "
            f"status {it.status}" + (" · alerta value trap" if is_trap else "")
        )
        body.append(f"<g><title>{tip}</title>")
        body.append(
            f'<text x="{label_w - 8}" y="{cy + 3.5:.1f}" text-anchor="end" '
            f'fill="{DANGER if is_trap else TEXT_PRIMARY}" '
            f'font-family="IBM Plex Mono, monospace" font-size="10.5" '
            f'font-weight="500">{safe_tk}{suffix}</text>'
        )
        dash = ' stroke-dasharray="3 2"' if is_trap else ""
        body.append(
            f'<line x1="{zero_x:.1f}" y1="{cy:.1f}" x2="{px:.1f}" y2="{cy:.1f}" '
            f'stroke="{color}" stroke-width="2"{dash}/>'
        )
        if is_trap:
            body.append(
                f'<circle cx="{px:.1f}" cy="{cy:.1f}" r="5.5" '
                f'fill="{RECESSED}" stroke="{DANGER}" stroke-width="1.5"/>'
            )
        else:
            body.append(f'<circle cx="{px:.1f}" cy="{cy:.1f}" r="4" fill="{color}"/>')
        body.append(
            f'<text x="{plot_x + plot_w + 8}" y="{cy + 3.5:.1f}" text-anchor="start" '
            f'fill="{color}" font-family="IBM Plex Mono, monospace" '
            f'font-size="10">{html.escape(val_txt)}</text>'
        )
        body.append("</g>")

    aria = "Lollipop divergente de margem de segurança em relação ao preço teto"
    return ChartSvg(
        svg=_svg_wrap(width, height, aria, body),
        aria_label=aria,
        items_count=len(ordered),
        clipped_count=clipped_count,
    )


def render_scenario_fan_chart(
    horizons: list[FanHorizonPoint],
    width: int = 640,
) -> ChartSvg | None:
    """Gera Fan Chart SVG do Cone de Cenários (P10 / P50 / P90).

    Mantém o eixo do SVG estritamente em variação percentual (sem valores em R$
    para compatibilidade total com Modo Privacidade).

    Args:
        horizons: Lista ordenada de horizontes (ex.: 30d, 90d, 12m).
        width: Largura lógica do ``viewBox``.

    Returns:
        ``ChartSvg`` pronto ou ``None`` se ``horizons`` vazio.
    """
    if not horizons:
        return None

    # Garante invariante p10 <= p50 <= p90 em cada ponto
    norm: list[tuple[str, float, float, float]] = [("Hoje", 0.0, 0.0, 0.0)]
    for hz in horizons:
        vals = sorted((hz.p10_pct, hz.p50_pct, hz.p90_pct))
        norm.append((hz.label, vals[0], vals[1], vals[2]))

    all_y = [v for _, p10, p50, p90 in norm for v in (p10, p50, p90)]
    y_min = min(-5.0, min(all_y) - 4.0)
    y_max = max(5.0, max(all_y) + 4.0)
    y_span = max(1.0, y_max - y_min)

    pad_l = 48
    pad_r = 56
    pad_t = 22
    pad_b = 30
    height = 230
    plot_w = max(200, width - pad_l - pad_r)
    plot_h = height - pad_t - pad_b

    def sx(idx: int) -> float:
        return pad_l + (idx / max(1, len(norm) - 1)) * plot_w

    def sy(pct: float) -> float:
        return pad_t + (y_max - pct) / y_span * plot_h

    body: list[str] = []

    # Grade horizontal + linha base 0%
    for step in range(5):
        val = y_min + y_span * (step / 4.0)
        yy = sy(val)
        body.append(
            f'<line x1="{pad_l}" y1="{yy:.1f}" x2="{width - pad_r}" y2="{yy:.1f}" '
            f'stroke="{BORDER}" stroke-width="1"/>'
        )
        body.append(
            f'<text x="{pad_l - 8}" y="{yy + 3.5:.1f}" text-anchor="end" '
            f'fill="{TEXT_META}" font-family="IBM Plex Mono, monospace" '
            f'font-size="10">{_fmt_num(val, 0, signed=True)}%</text>'
        )

    zero_y = sy(0.0)
    body.append(
        f'<line x1="{pad_l}" y1="{zero_y:.1f}" x2="{width - pad_r}" y2="{zero_y:.1f}" '
        f'stroke="{BORDER_ACTIVE}" stroke-width="1" stroke-dasharray="4 3"/>'
    )

    p90_pts = [(sx(i), sy(row[3])) for i, row in enumerate(norm)]
    p50_pts = [(sx(i), sy(row[2])) for i, row in enumerate(norm)]
    p10_pts = [(sx(i), sy(row[1])) for i, row in enumerate(norm)]

    poly_coords = " ".join(
        f"{x:.1f},{y:.1f}" for x, y in (p90_pts + list(reversed(p10_pts)))
    )
    body.append(
        f'<polygon points="{poly_coords}" '
        f'fill="rgba(245, 245, 247, 0.08)" stroke="none"/>'
    )

    def polyline(
        pts: list[tuple[float, float]], color: str, sw: str, dash: str = ""
    ) -> str:
        coords = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
        d_attr = f' stroke-dasharray="{dash}"' if dash else ""
        return (
            f'<polyline points="{coords}" fill="none" stroke="{color}" '
            f'stroke-width="{sw}"{d_attr}/>'
        )

    body.append(polyline(p10_pts, DANGER, "1.6", "4 3"))
    body.append(polyline(p90_pts, ACCENT, "1.8"))
    body.append(polyline(p50_pts, TEXT_PRIMARY, "2.2"))

    for i, (label, p10, p50, p90) in enumerate(norm):
        xx = sx(i)
        safe_lbl = html.escape(label)
        body.append(
            f'<text x="{xx:.1f}" y="{height - 10}" text-anchor="middle" '
            f'fill="{TEXT_SECONDARY}" font-family="IBM Plex Mono, monospace" '
            f'font-size="10">{safe_lbl}</text>'
        )
        for val, color in ((p10, DANGER), (p50, TEXT_PRIMARY), (p90, ACCENT)):
            yy = sy(val)
            body.append(f'<circle cx="{xx:.1f}" cy="{yy:.1f}" r="3.2" fill="{color}"/>')

    # Rótulos finais à direita
    last_x = sx(len(norm) - 1) + 8
    _, l_p10, l_p50, l_p90 = norm[-1]
    for tag, val, color in (
        ("P90", l_p90, ACCENT),
        ("P50", l_p50, TEXT_PRIMARY),
        ("P10", l_p10, DANGER),
    ):
        body.append(
            f'<text x="{last_x:.1f}" y="{sy(val) + 3.5:.1f}" text-anchor="start" '
            f'fill="{color}" font-family="IBM Plex Mono, monospace" '
            f'font-size="10">{tag} {_fmt_num(val, 0, signed=True)}%</text>'
        )

    aria = "Fan chart do cone de cenários P10, P50 e P90"
    return ChartSvg(
        svg=_svg_wrap(width, height, aria, body),
        aria_label=aria,
        items_count=len(horizons),
    )


def render_risk_scatter_chart(
    points: list[RiskScatterPoint],
    width: int = 640,
) -> ChartSvg | None:
    """Gera Scatter SVG de Volatilidade Anual (Y) vs Peso (X), raio por %RC.

    Args:
        points: Lista de ativos com peso, volatilidade e contribuição de risco.
        width: Largura lógica do ``viewBox``.

    Returns:
        ``ChartSvg`` pronto ou ``None`` se ``points`` vazio.
    """
    valid = [
        pt
        for pt in points
        if math.isfinite(pt.weight_pct) and math.isfinite(pt.annual_vol_pct)
    ]
    if not valid:
        return None

    x_max = max(10.0, max(pt.weight_pct for pt in valid) * 1.15)
    y_max = max(15.0, max(pt.annual_vol_pct for pt in valid) * 1.15)
    max_rc = max(
        1.0,
        max(
            (
                pt.risk_contribution_pct
                if pt.risk_contribution_pct > 0
                else pt.weight_pct
            )
            for pt in valid
        ),
    )

    pad_l = 48
    pad_r = 24
    pad_t = 22
    pad_b = 34
    height = 250
    plot_w = max(200, width - pad_l - pad_r)
    plot_h = height - pad_t - pad_b

    def sx(w_pct: float) -> float:
        return pad_l + _clamp(w_pct, 0.0, x_max) / x_max * plot_w

    def sy(vol_pct: float) -> float:
        return pad_t + (y_max - _clamp(vol_pct, 0.0, y_max)) / y_max * plot_h

    body: list[str] = []

    for step in range(5):
        xv = x_max * (step / 4.0)
        xx = sx(xv)
        body.append(
            f'<line x1="{xx:.1f}" y1="{pad_t}" x2="{xx:.1f}" y2="{height - pad_b}" '
            f'stroke="{BORDER}" stroke-width="1"/>'
        )
        body.append(
            f'<text x="{xx:.1f}" y="{height - 16}" text-anchor="middle" '
            f'fill="{TEXT_META}" font-family="IBM Plex Mono, monospace" '
            f'font-size="10">{_fmt_num(xv, 0)}%</text>'
        )

        yv = y_max * (step / 4.0)
        yy = sy(yv)
        body.append(
            f'<line x1="{pad_l}" y1="{yy:.1f}" x2="{width - pad_r}" y2="{yy:.1f}" '
            f'stroke="{BORDER}" stroke-width="1"/>'
        )
        body.append(
            f'<text x="{pad_l - 8}" y="{yy + 3.5:.1f}" text-anchor="end" '
            f'fill="{TEXT_META}" font-family="IBM Plex Mono, monospace" '
            f'font-size="10">{_fmt_num(yv, 0)}%</text>'
        )

    body.append(
        f'<text x="{pad_l + plot_w / 2:.1f}" y="{height - 3}" text-anchor="middle" '
        f'fill="{TEXT_META}" font-family="IBM Plex Mono, monospace" '
        f'font-size="9.5">PESO NA CARTEIRA (%)</text>'
    )

    for pt in sorted(valid, key=lambda p: -p.risk_contribution_pct):
        cx = sx(pt.weight_pct)
        cy = sy(pt.annual_vol_pct)
        metric = (
            pt.risk_contribution_pct if pt.risk_contribution_pct > 0 else pt.weight_pct
        )
        radius = 5.0 + 13.0 * math.sqrt(_clamp(metric / max_rc, 0.0, 1.0))

        if pt.risk_contribution_pct > pt.weight_pct + 5.0:
            color = DANGER
        elif (
            pt.risk_contribution_pct < pt.weight_pct - 2.0
            and pt.risk_contribution_pct > 0
        ):
            color = ACCENT
        else:
            color = TEXT_PRIMARY

        safe_tk = html.escape(pt.ticker)
        tip = html.escape(
            f"{pt.ticker}: peso {_fmt_num(pt.weight_pct)}% · "
            f"vol {_fmt_num(pt.annual_vol_pct)}% a.a. · "
            f"%RC {_fmt_num(pt.risk_contribution_pct)}%"
        )
        body.append(f"<g><title>{tip}</title>")
        body.append(
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{radius:.1f}" '
            f'fill="{color}" fill-opacity="0.22" stroke="{color}" stroke-width="1.5"/>'
        )
        body.append(
            f'<text x="{cx:.1f}" y="{cy - radius - 4:.1f}" text-anchor="middle" '
            f'fill="{TEXT_PRIMARY}" font-family="IBM Plex Mono, monospace" '
            f'font-size="9.5">{safe_tk}</text>'
        )
        body.append("</g>")

    aria = "Gráfico de dispersão volatilidade anual versus peso por ativo"
    return ChartSvg(
        svg=_svg_wrap(width, height, aria, body),
        aria_label=aria,
        items_count=len(valid),
    )


def _rebase_to_100(
    points: list[tuple[date, float]],
) -> list[tuple[date, float]]:
    if not points:
        return []
    base = points[0][1]
    if base <= 0 or not math.isfinite(base):
        return []
    return [(d, val / base * 100.0) for d, val in points]


def render_base100_comparison_chart(
    portfolio_points: list[tuple[date, float]],
    benchmarks: list[BenchmarkSeries],
    width: int = 720,
) -> ChartSvg | None:
    """Gera Curva Base 100 comparando Carteira TWR vs CDI/IBOV/IFIX.

    Rebaseia todas as séries em 100 na primeira data comum da interseção.
    Benchmarks ausentes ou sem sobreposição suficiente são omitidos sem erro.

    Args:
        portfolio_points: Série ``(ref_date, quota_ou_indice)`` da carteira.
        benchmarks: Lista de séries de benchmarks disponíveis.
        width: Largura lógica do ``viewBox``.

    Returns:
        ``ChartSvg`` pronto ou ``None`` se a carteira tiver menos de 2 pontos.
    """
    clean_port = sorted(
        (d, float(v)) for d, v in portfolio_points if math.isfinite(v) and v > 0
    )
    if len(clean_port) < 2:
        return None

    port_map = {d: v for d, v in clean_port}
    port_dates = sorted(port_map)

    active_bms: list[tuple[BenchmarkSeries, dict[date, float]]] = []
    common_dates: set[date] = set(port_dates)
    for bm in benchmarks:
        bm_map = {d: float(v) for d, v in bm.points if math.isfinite(v) and v > 0}
        overlap = common_dates.intersection(bm_map)
        if len(overlap) >= 2:
            active_bms.append((bm, bm_map))
            common_dates = overlap

    dates = sorted(common_dates) if len(common_dates) >= 2 else port_dates
    port_rebased = _rebase_to_100([(d, port_map[d]) for d in dates])
    if len(port_rebased) < 2:
        return None

    plotted_series: list[tuple[str, str, bool, list[tuple[date, float]]]] = [
        ("Carteira (TWR)", TEXT_PRIMARY, False, port_rebased)
    ]
    for bm, bm_map in active_bms:
        bm_pts = [(d, bm_map[d]) for d in dates if d in bm_map]
        bm_rebased = _rebase_to_100(bm_pts)
        if len(bm_rebased) >= 2:
            plotted_series.append((bm.name, bm.color, bm.dashed, bm_rebased))

    all_vals = [v for _, _, _, pts in plotted_series for _, v in pts]
    y_min = min(98.0, min(all_vals) - 2.0)
    y_max = max(102.0, max(all_vals) + 2.0)
    y_span = max(1.0, y_max - y_min)

    first_ord = dates[0].toordinal()
    last_ord = dates[-1].toordinal()
    x_span = max(1, last_ord - first_ord)

    pad_l = 50
    pad_r = 20
    pad_t = 18
    pad_b = 30
    height = 240
    plot_w = max(200, width - pad_l - pad_r)
    plot_h = height - pad_t - pad_b

    def sx(d: date) -> float:
        return pad_l + (d.toordinal() - first_ord) / x_span * plot_w

    def sy(val: float) -> float:
        return pad_t + (y_max - val) / y_span * plot_h

    body: list[str] = []

    for step in range(5):
        yv = y_min + y_span * (step / 4.0)
        yy = sy(yv)
        body.append(
            f'<line x1="{pad_l}" y1="{yy:.1f}" x2="{width - pad_r}" y2="{yy:.1f}" '
            f'stroke="{BORDER}" stroke-width="1"/>'
        )
        body.append(
            f'<text x="{pad_l - 8}" y="{yy + 3.5:.1f}" text-anchor="end" '
            f'fill="{TEXT_META}" font-family="IBM Plex Mono, monospace" '
            f'font-size="10">{_fmt_num(yv, 0)}</text>'
        )

    # Linha referência Base 100
    y100 = sy(100.0)
    body.append(
        f'<line x1="{pad_l}" y1="{y100:.1f}" x2="{width - pad_r}" y2="{y100:.1f}" '
        f'stroke="{BORDER_ACTIVE}" stroke-width="1" stroke-dasharray="4 3"/>'
    )

    # Datas no eixo X (início, meio, fim)
    x_ticks = [dates[0], dates[len(dates) // 2], dates[-1]]
    for idx, dt in enumerate(x_ticks):
        anchor = "start" if idx == 0 else ("end" if idx == 2 else "middle")
        body.append(
            f'<text x="{sx(dt):.1f}" y="{height - 10}" text-anchor="{anchor}" '
            f'fill="{TEXT_META}" font-family="IBM Plex Mono, monospace" '
            f'font-size="10">{dt.strftime("%d/%m/%y")}</text>'
        )

    legend_items: list[dict[str, str]] = []
    # Desenha benchmarks primeiro e Carteira por cima
    for name, color, dashed, pts in reversed(plotted_series):
        coords = " ".join(f"{sx(d):.1f},{sy(v):.1f}" for d, v in pts)
        sw = "2.2" if name == "Carteira (TWR)" else "1.6"
        d_attr = ' stroke-dasharray="4 3"' if dashed else ""
        body.append(
            f'<polyline points="{coords}" fill="none" stroke="{color}" '
            f'stroke-width="{sw}"{d_attr}/>'
        )
        last_val = pts[-1][1]
        delta = last_val - 100.0
        legend_items.append(
            {
                "name": name,
                "color": color,
                "value": _fmt_num(last_val, 1),
                "delta": f"{_fmt_num(delta, 1, signed=True)}%",
            }
        )
    legend_items.reverse()

    aria = "Curva Base 100 comparativa da carteira TWR versus benchmarks"
    return ChartSvg(
        svg=_svg_wrap(width, height, aria, body),
        aria_label=aria,
        items_count=len(dates),
        legend=tuple(legend_items),
    )
