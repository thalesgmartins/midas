"""Motor de aporte.

Regras, em ordem:

1. Ativos "em revisão", com peso 0 ou acima do preço teto ficam de fora; a meta
   deles é redistribuída entre os demais da mesma classe.
2. Só recebem aporte as classes abaixo da banda de tolerância (em pontos percentuais
   ``± p.p.`` ou relativa ``metade/dobro``). Se nenhuma estiver fora da banda,
   recebem as que estão abaixo da meta.
3. A compra é feita cota a cota, sempre escolhendo a compra que mais reduz o desvio
   quadrático em relação às metas. Comprar 1 cota de preço ``p`` num ativo com
   déficit ``d`` reduz o erro em ``p * (2d - p)``, logo só compra se ``d > p / 2``.
4. Ativos divisíveis (renda fixa) recebem valores quebrados. A sobra final vai para
   o primeiro ativo divisível (reserva) ou fica em caixa.

O preço médio não entra em nenhuma regra, de propósito, para evitar ancoragem.
"""

import math
from collections import defaultdict
from dataclasses import dataclass, field


@dataclass
class ClassInput:
    """Meta de uma classe de ativo."""

    name: str
    target_pct: float
    band_pp: float
    band_mode: str = "pp"
    band_down_pp: float | None = None
    band_up_pp: float | None = None

    @property
    def resolved_band_down_pp(self) -> float:
        """Retorna a tolerância inferior efetiva em pontos percentuais.

        Returns:
            ``band_down_pp`` quando definido, senão ``band_pp``.
        """
        return self.band_down_pp if self.band_down_pp is not None else self.band_pp

    @property
    def resolved_band_up_pp(self) -> float:
        """Retorna a tolerância superior efetiva em pontos percentuais.

        Returns:
            ``band_up_pp`` quando definido, senão ``band_pp``.
        """
        return self.band_up_pp if self.band_up_pp is not None else self.band_pp


@dataclass
class AssetInput:
    """Estado de um ativo para o motor de aporte."""

    ticker: str
    class_name: str
    value: float
    price: float
    weight: float = 1.0
    divisible: bool = False
    frozen: bool = False
    price_ceiling: float | None = None
    risk_flags: tuple[str, ...] = ()
    avg_portfolio_corr: float | None = None


@dataclass
class ClassReport:
    """Situação de uma classe no momento do aporte."""

    name: str
    value: float
    current_pct: float
    target_pct: float
    band_pp: float
    band_mode: str
    band_low: float
    band_high: float
    target_value_after: float
    deficit_after: float
    eligible: bool = False
    reason: str = ""
    band_down_pp: float | None = None
    band_up_pp: float | None = None

    @property
    def resolved_band_down_pp(self) -> float:
        """Retorna a tolerância inferior efetiva em pontos percentuais.

        Returns:
            ``band_down_pp`` quando definido, senão ``band_pp``.
        """
        return self.band_down_pp if self.band_down_pp is not None else self.band_pp

    @property
    def resolved_band_up_pp(self) -> float:
        """Retorna a tolerância superior efetiva em pontos percentuais.

        Returns:
            ``band_up_pp`` quando definido, senão ``band_pp``.
        """
        return self.band_up_pp if self.band_up_pp is not None else self.band_pp


@dataclass
class Buy:
    """Compra sugerida."""

    ticker: str
    class_name: str
    units: float
    price: float
    amount: float
    reasons: list[str] = field(default_factory=list)
    value_before: float = 0.0
    target_value: float = 0.0
    share_pct: float = 0.0
    is_leftover: bool = False
    decorrelates: bool = False

    @property
    def progress_after_pct(self) -> float:
        """Percentual da meta do ativo atingido após o aporte (0 a 100).

        Returns:
            Resultado da operação.
        """
        if self.target_value <= 0:
            return 100.0
        after = self.value_before + self.amount
        return min(100.0, after / self.target_value * 100)

    @property
    def remaining_to_target(self) -> float:
        """Quanto ainda falta para atingir a meta do ativo após o aporte.

        Returns:
            Resultado da operação.
        """
        return max(0.0, self.target_value - (self.value_before + self.amount))


@dataclass
class Excluded:
    """Ativo fora do aporte e o motivo."""

    ticker: str
    reason: str


@dataclass
class Plan:
    """Resultado completo da simulação de aporte."""

    amount: float
    total_before: float
    total_after: float
    classes: list[ClassReport]
    buys: list[Buy]
    excluded: list[Excluded]
    leftover: float

    @property
    def excluded_groups(self) -> list[tuple[str, list[str]]]:
        """Agrupa ativos fora do aporte pelo motivo para leitura rápida.

        Returns:
            Resultado da operação.
        """
        grouped: dict[str, list[str]] = defaultdict(list)
        for item in self.excluded:
            grouped[item.reason].append(item.ticker)
        return list(grouped.items())

    @property
    def excluded_by_category(self) -> list[tuple[str, list[tuple[str, str]]]]:
        """Agrupa excluídos por motivo canônico preservando detalhe entre parênteses.

        Usa ``item.reason.split(" (", 1)[0]`` como chave canônica e extrai o
        conteúdo entre parênteses como detalhe de cada ativo.

        Returns:
            Lista de ``(motivo_canonico, [(ticker, detalhe), ...])``.
        """
        grouped: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for item in self.excluded:
            parts = item.reason.split(" (", 1)
            category = parts[0].strip()
            if len(parts) == 2:
                raw_detail = parts[1].strip()
                detail = raw_detail[:-1] if raw_detail.endswith(")") else raw_detail
            else:
                detail = ""
            grouped[category].append((item.ticker, detail))
        return list(grouped.items())


def format_brl(value: float) -> str:
    """Formata um valor como moeda brasileira (``R$ 1.234,56``).

    Args:
        value: Valor numérico em reais.

    Returns:
        Texto formatado no padrão brasileiro.
    """
    return f"R$ {value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def format_pct(value: float, digits: int = 1) -> str:
    """Formata um percentual com vírgula decimal (sem o símbolo).

    Args:
        value: Percentual numérico.
        digits: Casas decimais.

    Returns:
        Percentual formatado com vírgula.
    """
    return f"{value:.{digits}f}".replace(".", ",")


def _fmt_pp(value: float) -> str:
    if abs(value - round(value)) <= 1e-9:
        return f"{round(value):.0f}"
    return format_pct(value, 1)


def format_band_pp_label(down_pp: float, up_pp: float) -> str:
    """Formata o rótulo humano de banda em pontos percentuais (simétrica ou não).

    Args:
        down_pp: Tolerância inferior em pontos percentuais.
        up_pp: Tolerância superior em pontos percentuais.

    Returns:
        Texto amigável como ``"±5 p.p."`` ou ``"-5/+10 p.p."``.
    """
    if abs(down_pp - up_pp) <= 1e-9:
        return f"±{_fmt_pp(down_pp)} p.p."
    return f"-{_fmt_pp(down_pp)}/+{_fmt_pp(up_pp)} p.p."


def band_bounds(
    target_pct: float,
    band_pp: float,
    band_mode: str = "pp",
    band_down_pp: float | None = None,
    band_up_pp: float | None = None,
) -> tuple[float, float]:
    """Retorna os limites inferior e superior (em %) da banda de tolerância.

    No modo ``"pp"``, utiliza ``band_down_pp`` e ``band_up_pp`` quando definidos,
    com fallback retrocompatível para ``band_pp``.

    Args:
        target_pct: Percentual alvo da classe.
        band_pp: Largura padrão da banda em pontos percentuais.
        band_mode: Modo da banda (``"pp"`` ou ``"half_double"``).
        band_down_pp: Tolerância inferior opcional em pontos percentuais.
        band_up_pp: Tolerância superior opcional em pontos percentuais.

    Returns:
        Tupla ``(limite_inferior, limite_superior)``.
    """
    if band_mode == "half_double":
        return max(0.0, target_pct / 2), min(100.0, target_pct * 2)
    down = band_down_pp if band_down_pp is not None else band_pp
    up = band_up_pp if band_up_pp is not None else band_pp
    return max(0.0, target_pct - down), min(100.0, target_pct + up)


def _band_label(report: ClassReport) -> str:
    if report.band_mode == "half_double":
        low_s = format_pct(report.band_low)
        high_s = format_pct(report.band_high)
        return f"banda {low_s}%–{high_s}% (metade/dobro)"
    pp_label = format_band_pp_label(
        report.resolved_band_down_pp, report.resolved_band_up_pp
    )
    return f"banda {pp_label}"


def _class_reports(
    classes: list[ClassInput], assets: list[AssetInput], amount: float
) -> dict[str, ClassReport]:
    total = sum(a.value for a in assets)
    total_after = total + amount
    values: dict[str, float] = defaultdict(float)
    for a in assets:
        values[a.class_name] += a.value

    reports = {}
    for c in classes:
        target_after = total_after * c.target_pct / 100
        low, high = band_bounds(
            c.target_pct,
            c.band_pp,
            c.band_mode,
            c.band_down_pp,
            c.band_up_pp,
        )
        reports[c.name] = ClassReport(
            name=c.name,
            value=values[c.name],
            current_pct=values[c.name] / total * 100 if total else 0.0,
            target_pct=c.target_pct,
            band_pp=c.band_pp,
            band_mode=c.band_mode,
            band_low=low,
            band_high=high,
            target_value_after=target_after,
            deficit_after=target_after - values[c.name],
            band_down_pp=c.band_down_pp,
            band_up_pp=c.band_up_pp,
        )

    out_of_band = {r.name for r in reports.values() if r.current_pct < r.band_low}
    if out_of_band:
        eligible, rule = out_of_band, "abaixo da banda"
    else:
        eligible = {r.name for r in reports.values() if r.deficit_after > 0}
        rule = "abaixo da meta (nenhuma classe fora da banda)"

    for r in reports.values():
        prefix = f"{format_pct(r.current_pct)}% vs meta {r.target_pct:.0f}% -> "
        if r.name in eligible:
            r.eligible = True
            r.reason = prefix + rule
        elif r.current_pct > r.band_high:
            r.reason = prefix + "acima da banda (sobrealocada)"
        elif r.current_pct > r.target_pct:
            r.reason = prefix + "acima da meta"
        else:
            label = _band_label(r)
            r.reason = prefix + f"dentro da {label}"
    return reports


def _exclusion_reason(asset: AssetInput) -> str | None:
    if asset.frozen:
        return "Em revisão (tese congelada)"
    if asset.weight <= 0:
        return "Peso/meta 0% (não aportar)"
    if len(asset.risk_flags) >= 2:
        joined = "; ".join(asset.risk_flags)
        return f"Alerta anti-value-trap: {joined}"
    if asset.price_ceiling is not None and asset.price > asset.price_ceiling:
        price = format_brl(asset.price)
        ceiling = format_brl(asset.price_ceiling)
        return f"Acima do preço teto ({price} > {ceiling})"
    if not asset.divisible and asset.price <= 0:
        return "Sem cotação"
    return None


def _best_purchase(
    buyable: list[AssetInput],
    deficit: dict[str, float],
    class_deficit: dict[str, float],
    cash: float,
) -> tuple[AssetInput, float] | None:
    best: tuple[AssetInput, float] | None = None
    best_score = 0.0
    for asset in buyable:
        rem_class = class_deficit.get(asset.class_name, 0.0)
        gap = min(deficit[asset.ticker], rem_class)
        if gap <= 0:
            continue
        if asset.divisible:
            spend = min(gap, cash)
        elif asset.price <= cash:
            spend = asset.price
        else:
            continue
        if round(spend, 2) <= 0.0:
            continue
        score = spend * (2 * gap - spend)
        if score > best_score:
            best, best_score = (asset, spend), score
    return best


def plan_contribution(
    amount: float,
    classes: list[ClassInput],
    assets: list[AssetInput],
) -> Plan:
    """Calcula como distribuir um aporte entre os ativos.

    Args:
        amount: Valor do aporte em reais (não negativo e finito).
        classes: Metas por classe.
        assets: Estado atual de cada ativo.

    Returns:
        Plano com compras, justificativas e ativos excluídos.

    Raises:
        ValueError: Se ``amount`` for negativo ou não finito.
    """
    if not math.isfinite(amount) or amount < 0:
        msg = "O valor do aporte deve ser um número finito não negativo."
        raise ValueError(msg)

    reports = _class_reports(classes, assets, amount)
    eligible = {name for name, r in reports.items() if r.eligible}

    excluded: list[Excluded] = []
    candidates: list[AssetInput] = []
    for asset in assets:
        reason = _exclusion_reason(asset)
        if reason:
            excluded.append(Excluded(asset.ticker, reason))
        elif asset.class_name not in reports:
            excluded.append(Excluded(asset.ticker, "Classe sem meta cadastrada"))
        else:
            candidates.append(asset)

    weight_sum: dict[str, float] = defaultdict(float)
    cls_total: dict[str, float] = defaultdict(float)
    cls_cand: dict[str, float] = defaultdict(float)
    for asset in assets:
        cls_total[asset.class_name] += asset.value
    for asset in candidates:
        weight_sum[asset.class_name] += asset.weight
        cls_cand[asset.class_name] += asset.value

    by_class: dict[str, list[AssetInput]] = defaultdict(list)
    for asset in candidates:
        by_class[asset.class_name].append(asset)

    value_by_ticker = {a.ticker: a.value for a in assets}
    deficit: dict[str, float] = {}
    target_by_ticker: dict[str, float] = {}
    for class_name, class_cands in by_class.items():
        excluded_val = cls_total[class_name] - cls_cand[class_name]
        avail_target = max(0.0, reports[class_name].target_value_after - excluded_val)
        class_cap = max(0.0, reports[class_name].deficit_after)
        raw_defs: dict[str, float] = {}
        for asset in class_cands:
            raw_target = (
                avail_target * asset.weight / weight_sum[class_name]
                if weight_sum[class_name] > 0
                else 0.0
            )
            raw_defs[asset.ticker] = max(0.0, raw_target - asset.value)
        pos_sum = sum(raw_defs.values())
        scale = (class_cap / pos_sum) if pos_sum > class_cap and pos_sum > 0 else 1.0
        for asset in class_cands:
            capped_def = raw_defs[asset.ticker] * scale if class_cap > 0 else 0.0
            deficit[asset.ticker] = capped_def
            target_by_ticker[asset.ticker] = asset.value + capped_def

    class_deficit = {name: max(0.0, r.deficit_after) for name, r in reports.items()}
    buyable = [a for a in candidates if a.class_name in eligible]
    buys: dict[str, Buy] = {}
    cash = amount
    while cash > 0.009:
        choice = _best_purchase(buyable, deficit, class_deficit, cash)
        if choice is None:
            break
        asset, spend = choice
        buy = buys.setdefault(
            asset.ticker,
            Buy(
                ticker=asset.ticker,
                class_name=asset.class_name,
                units=0,
                price=asset.price,
                amount=0.0,
                value_before=value_by_ticker[asset.ticker],
                target_value=target_by_ticker[asset.ticker],
            ),
        )
        buy.units += spend if asset.divisible else 1
        buy.amount += spend
        deficit[asset.ticker] = max(0.0, deficit[asset.ticker] - spend)
        rem_cls = class_deficit[asset.class_name] - spend
        class_deficit[asset.class_name] = max(0.0, rem_cls)
        cash -= spend

    for asset in candidates:
        if asset.class_name not in eligible and asset.ticker not in buys:
            state = reports[asset.class_name].reason.split("-> ")[-1]
            reason = f"Classe {asset.class_name}: {state}"
            excluded.append(Excluded(asset.ticker, reason))

    flags_by_ticker = {a.ticker: a.risk_flags for a in buyable}
    corr_by_ticker = {a.ticker: a.avg_portfolio_corr for a in buyable}
    for buy in buys.values():
        report = reports[buy.class_name]
        remaining = format_brl(max(deficit[buy.ticker], 0))
        buy.reasons += [
            f"{buy.class_name} em {format_pct(report.current_pct)}% "
            f"(meta {report.target_pct:.0f}%)",
            f"ainda faltam {remaining} para a meta do ativo",
        ]
        ticker_flags = flags_by_ticker.get(buy.ticker, ())
        if len(ticker_flags) == 1:
            buy.reasons.append(f"Atenção (anti-value-trap): {ticker_flags[0]}")
        avg_corr = corr_by_ticker.get(buy.ticker)
        if avg_corr is not None and avg_corr < 0.15:
            buy.decorrelates = True
            buy.reasons.append("Descorrelaciona a carteira")

    total = sum(a.value for a in assets)
    total_after = total + amount
    spent_rounded = sum(round(b.amount, 2) for b in buys.values())
    leftover = round(max(0.0, amount - spent_rounded), 2)
    reserve = next((a for a in candidates if a.divisible), None)
    if leftover > 0 and reserve is not None:
        res_report = reports[reserve.class_name]
        res_class_spent = sum(
            b.amount for b in buys.values() if b.class_name == reserve.class_name
        )
        projected_res_val = res_report.value + res_class_spent + leftover
        projected_res_pct = (
            (projected_res_val / total_after * 100.0) if total_after > 0 else 0.0
        )
        if (
            res_report.current_pct <= res_report.band_high + 1e-9
            and projected_res_pct <= res_report.band_high + 1e-9
        ):
            is_only_leftover = reserve.ticker not in buys
            default_val = value_by_ticker[reserve.ticker]
            reserve_target = target_by_ticker.get(reserve.ticker, default_val)
            buy = buys.setdefault(
                reserve.ticker,
                Buy(
                    ticker=reserve.ticker,
                    class_name=reserve.class_name,
                    units=0,
                    price=0,
                    amount=0.0,
                    value_before=value_by_ticker[reserve.ticker],
                    target_value=reserve_target,
                    is_leftover=is_only_leftover,
                ),
            )
            buy.units += leftover
            buy.amount += leftover
            prefix = f"sobra de {format_brl(leftover)}"
            buy.reasons.append(f"{prefix} (não dá para comprar mais cotas)")
            excluded = [e for e in excluded if e.ticker != reserve.ticker]
            leftover = 0.0

    divisible = {a.ticker for a in assets if a.divisible}
    for buy in buys.values():
        buy.amount = round(buy.amount, 2)
        buy.share_pct = round(buy.amount / amount * 100, 1) if amount > 0 else 0.0
        if buy.ticker not in divisible:
            buy.units = int(round(buy.units))

    return Plan(
        amount=amount,
        total_before=total,
        total_after=total_after,
        classes=sorted(reports.values(), key=lambda r: -r.target_pct),
        buys=sorted(buys.values(), key=lambda b: -b.amount),
        excluded=excluded,
        leftover=leftover,
    )
