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
    """Meta de uma classe ou sub-meta hierárquica de ativo."""

    name: str
    target_pct: float
    band_pp: float
    band_mode: str = "pp"
    band_down_pp: float | None = None
    band_up_pp: float | None = None
    parent_name: str | None = None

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
    parent_name: str | None = None
    hierarchy_path: str = ""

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
    hierarchy_path: str = ""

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


def _build_hierarchy_maps(
    classes: list[ClassInput],
) -> tuple[
    dict[str, ClassInput],
    dict[str, list[str]],
    list[str],
    dict[str, float],
    dict[str, str],
]:
    """Constrói mapas de árvore hierárquica, metas globais efetivas e caminhos."""
    by_name: dict[str, ClassInput] = {c.name: c for c in classes}
    children: dict[str, list[str]] = defaultdict(list)
    roots: list[str] = []
    for c in classes:
        if c.parent_name is None:
            roots.append(c.name)
        else:
            if c.parent_name not in by_name:
                raise ValueError(f"Classe pai desconhecida: {c.parent_name}")
            children[c.parent_name].append(c.name)

    global_target: dict[str, float] = {}
    path_by_name: dict[str, str] = {}
    visiting: set[str] = set()
    visited: set[str] = set()

    def _walk(name: str, parent_eff: float | None, trail: list[str]) -> None:
        if name in visiting:
            raise ValueError(f"Ciclo detectado na hierarquia de classes em '{name}'.")
        visiting.add(name)
        cls = by_name[name]
        eff = (
            cls.target_pct
            if parent_eff is None
            else parent_eff * cls.target_pct / 100.0
        )
        global_target[name] = eff
        cur_trail = [*trail, name]
        path_by_name[name] = " › ".join(cur_trail)
        for ch in children.get(name, ()):
            _walk(ch, eff, cur_trail)
        visiting.remove(name)
        visited.add(name)

    for r_name in roots:
        _walk(r_name, None, [])

    if len(visited) != len(classes):
        missing = next(c.name for c in classes if c.name not in visited)
        raise ValueError(
            f"Ciclo ou raiz ausente na hierarquia de classes: '{missing}'."
        )

    return by_name, children, roots, global_target, path_by_name


def _hierarchical_class_reports(
    classes: list[ClassInput],
    assets: list[AssetInput],
    candidates: list[AssetInput],
    amount: float,
) -> tuple[
    dict[str, ClassReport],
    dict[str, str],
    dict[str, float],
    set[str],
]:
    """Calcula relatórios, alvos globais em árvore e caps por folha com cascata."""
    by_name, children, roots, global_target, path_by_name = _build_hierarchy_maps(
        classes
    )
    total = sum(a.value for a in assets)
    total_after = total + amount

    direct_val: dict[str, float] = defaultdict(float)
    for a in assets:
        direct_val[a.class_name] += a.value

    subtree_val: dict[str, float] = {}

    def _calc_val(name: str) -> float:
        val = direct_val[name] + sum(_calc_val(ch) for ch in children.get(name, ()))
        subtree_val[name] = val
        return val

    for r_name in roots:
        _calc_val(r_name)

    direct_buyable: dict[str, list[AssetInput]] = defaultdict(list)
    for c_asset in candidates:
        direct_buyable[c_asset.class_name].append(c_asset)

    has_buyable: dict[str, bool] = {}

    def _calc_buyable(name: str) -> bool:
        own = bool(direct_buyable.get(name))
        ch_results = [_calc_buyable(ch) for ch in children.get(name, ())]
        has_buyable[name] = own or any(ch_results)
        return has_buyable[name]

    for r_name in roots:
        _calc_buyable(r_name)

    cand_val_by_cls: dict[str, float] = defaultdict(float)
    for c_asset in candidates:
        cand_val_by_cls[c_asset.class_name] += c_asset.value

    cand_subtree_val: dict[str, float] = {}

    def _calc_cand_val(name: str) -> float:
        val = cand_val_by_cls[name] + sum(
            _calc_cand_val(ch) for ch in children.get(name, ())
        )
        cand_subtree_val[name] = val
        return val

    for r_name in roots:
        _calc_cand_val(r_name)

    reports: dict[str, ClassReport] = {}
    rel_pct_map: dict[str, float] = {}
    rel_bounds: dict[str, tuple[float, float]] = {}

    for c in classes:
        eff_target = global_target[c.name]
        parent_val = (
            total if c.parent_name is None else subtree_val.get(c.parent_name, 0.0)
        )
        rel_pct = subtree_val[c.name] / parent_val * 100.0 if parent_val > 0 else 0.0
        rel_pct_map[c.name] = rel_pct
        low, high = band_bounds(
            c.target_pct,
            c.band_pp,
            c.band_mode,
            c.band_down_pp,
            c.band_up_pp,
        )
        rel_bounds[c.name] = (low, high)
        if c.parent_name is not None:
            parent_eff = global_target[c.parent_name]
            rep_low = round(low * parent_eff / 100.0, 2)
            rep_high = round(high * parent_eff / 100.0, 2)
        else:
            rep_low = low
            rep_high = high
        target_after = total_after * eff_target / 100.0
        reports[c.name] = ClassReport(
            name=c.name,
            value=subtree_val[c.name],
            current_pct=subtree_val[c.name] / total * 100.0 if total > 0 else 0.0,
            target_pct=eff_target,
            band_pp=c.band_pp,
            band_mode=c.band_mode,
            band_low=rep_low,
            band_high=rep_high,
            target_value_after=target_after,
            deficit_after=target_after - subtree_val[c.name],
            band_down_pp=c.band_down_pp,
            band_up_pp=c.band_up_pp,
            parent_name=c.parent_name,
            hierarchy_path=path_by_name[c.name],
        )

    out_roots = {r for r in roots if rel_pct_map[r] < rel_bounds[r][0]}
    if out_roots:
        eligible_roots = out_roots
        root_rule = "abaixo da banda"
    else:
        eligible_roots = {r for r in roots if reports[r].deficit_after > 0}
        root_rule = "abaixo da meta (nenhuma classe fora da banda)"

    if eligible_roots and not any(has_buyable[r] for r in eligible_roots):
        fallback_roots = {
            r
            for r in roots
            if has_buyable[r] and rel_pct_map[r] <= rel_bounds[r][1] + 1e-9
        }
        if fallback_roots:
            eligible_roots = fallback_roots

    leaf_caps: dict[str, float] = {}
    eligible_set: set[str] = set()

    def _allocate_subtree(
        node: str,
        node_target_after: float,
        node_cap: float,
        rule_text: str,
    ) -> None:
        if node_cap <= 1e-9:
            return
        ch_list = children.get(node, [])
        if not ch_list:
            if has_buyable[node]:
                eligible_set.add(node)
                reports[node].eligible = True
                reports[node].reason = (
                    f"{format_pct(reports[node].current_pct)}% "
                    f"vs meta {reports[node].target_pct:.1f}% -> {rule_text}"
                )
                leaf_caps[node] = node_cap
            return

        out_ch = {ch for ch in ch_list if rel_pct_map[ch] < rel_bounds[ch][0]}
        if out_ch:
            sel = out_ch
            ch_rule = "abaixo da banda do grupo"
        else:
            sel = {ch for ch in ch_list if reports[ch].deficit_after > 0}
            if not sel:
                sel = set(ch_list)
            ch_rule = rule_text

        active_sel = [ch for ch in sel if has_buyable[ch]]
        if not active_sel:
            active_sel = [
                ch
                for ch in ch_list
                if has_buyable[ch] and rel_pct_map[ch] <= rel_bounds[ch][1] + 1e-9
            ]
        if not active_sel:
            active_sel = [ch for ch in ch_list if has_buyable[ch]]

        eligible_set.add(node)
        reports[node].eligible = True
        reports[node].reason = (
            f"{format_pct(reports[node].current_pct)}% "
            f"vs meta {reports[node].target_pct:.1f}% -> {rule_text}"
        )

        if not active_sel:
            if direct_buyable.get(node):
                leaf_caps[node] = node_cap
            return

        active_weight_sum = sum(max(0.0, by_name[ch].target_pct) for ch in active_sel)
        if active_weight_sum <= 0:
            active_weight_sum = float(len(active_sel))
            rel_weights = {ch: 1.0 / active_weight_sum for ch in active_sel}
        else:
            rel_weights = {
                ch: max(0.0, by_name[ch].target_pct) / active_weight_sum
                for ch in active_sel
            }

        dead_val = (
            sum(subtree_val[ch] for ch in ch_list if ch not in active_sel)
            + direct_val[node]
        )
        distributable_target = max(0.0, node_target_after - dead_val)

        raw_ch_caps: dict[str, float] = {}
        for ch in active_sel:
            ch_target = distributable_target * rel_weights[ch]
            raw_ch_caps[ch] = max(0.0, ch_target - subtree_val[ch])
        pos_sum = sum(raw_ch_caps.values())
        scale = node_cap / pos_sum if pos_sum > 1e-9 else 0.0
        for ch in active_sel:
            ch_cap = (
                raw_ch_caps[ch] * scale
                if pos_sum > 1e-9
                else node_cap * rel_weights[ch]
            )
            ch_target = subtree_val[ch] + ch_cap
            reports[ch].target_value_after = ch_target
            reports[ch].deficit_after = ch_cap
            _allocate_subtree(ch, ch_target, ch_cap, ch_rule)

    for r_name in roots:
        if r_name in eligible_roots and has_buyable[r_name]:
            rep = reports[r_name]
            _allocate_subtree(
                r_name,
                rep.target_value_after,
                max(0.0, rep.deficit_after),
                root_rule,
            )

    for rep in reports.values():
        if rep.eligible:
            continue
        prefix = f"{format_pct(rep.current_pct)}% vs meta {rep.target_pct:.1f}% -> "
        if rep.current_pct > rep.band_high:
            rep.reason = prefix + "acima da banda (sobrealocada)"
        elif rep.current_pct > rep.target_pct:
            rep.reason = prefix + "acima da meta"
        else:
            rep.reason = prefix + f"dentro da {_band_label(rep)}"

    return reports, path_by_name, leaf_caps, eligible_set


def plan_contribution(
    amount: float,
    classes: list[ClassInput],
    assets: list[AssetInput],
) -> Plan:
    """Calcula como distribuir um aporte entre os ativos.

    Suporta árvore plana (1 nível) ou hierárquica (2–3 níveis via ``parent_name``).

    Args:
        amount: Valor do aporte em reais (não negativo e finito).
        classes: Metas por classe (ou nós hierárquicos).
        assets: Estado atual de cada ativo.

    Returns:
        Plano com compras, justificativas e ativos excluídos.

    Raises:
        ValueError: Se ``amount`` for negativo/não finito ou hierarquia inválida.
    """
    if not math.isfinite(amount) or amount < 0:
        msg = "O valor do aporte deve ser um número finito não negativo."
        raise ValueError(msg)

    is_hierarchical = any(c.parent_name is not None for c in classes)
    class_names_set = {c.name for c in classes}

    excluded: list[Excluded] = []
    candidates: list[AssetInput] = []
    for asset in assets:
        reason = _exclusion_reason(asset)
        if reason:
            excluded.append(Excluded(asset.ticker, reason))
        elif asset.class_name not in class_names_set:
            excluded.append(Excluded(asset.ticker, "Classe sem meta cadastrada"))
        else:
            candidates.append(asset)

    if is_hierarchical:
        reports, path_by_name, class_deficit, eligible = _hierarchical_class_reports(
            classes, assets, candidates, amount
        )
    else:
        reports = _class_reports(classes, assets, amount)
        path_by_name = {c.name: c.name for c in classes}
        eligible = {name for name, r in reports.items() if r.eligible}
        class_deficit = {name: max(0.0, r.deficit_after) for name, r in reports.items()}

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
        class_cap = max(0.0, class_deficit.get(class_name, 0.0))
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
                hierarchy_path=path_by_name.get(asset.class_name, asset.class_name),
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
                    hierarchy_path=path_by_name.get(
                        reserve.class_name, reserve.class_name
                    ),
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
