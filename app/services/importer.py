"""Leitura da planilha da carteira (CSV Investidor10 e Excel Posição B3)."""

import csv
import io
import math
import re
import unicodedata
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime

from openpyxl import load_workbook
from sqlmodel import Session, select

from app.database.models import Asset, AssetClass
from app.services.valuation import classify_asset_class

DEFAULT_CLASSES: list[tuple[str, float, float, int]] = [
    ("Ações", 25.0, 5.0, 1),
    ("FIIs", 25.0, 5.0, 2),
    ("ETFs", 25.0, 5.0, 3),
    ("Renda Fixa", 25.0, 5.0, 4),
]

_FIXED_INCOME_TERMS = (
    "renda fixa",
    "tesouro",
    "cdb",
    "lci",
    "lca",
    "cri",
    "cra",
    "debenture",
    "caixa",
    "reserva",
    "poupanca",
    "fundo rf",
)
_VARIABLE_INCOME_TERMS = (
    "etf",
    "cripto",
    "crypto",
    "bdr",
    "fundo de acoes",
    "fundo multimercado",
)
_TRUE_FLAGS = {"sim", "s", "true", "1", "yes", "y"}
_FALSE_FLAGS = {"nao", "n", "false", "0", "no"}

DEFAULT_SEGMENTS: dict[str, str] = {
    "EGIE3": "Energia",
    "BBAS3": "Bancos",
    "ITSA3": "Holding (Bancos)",
    "WIZC3": "Seguros (Corretora)",
    "BBSE3": "Seguros",
    "GARE11": "Tijolo · Híbrido (Varejo/Logística)",
    "HGLG11": "Tijolo · Logística",
    "MXRF11": "Papel · Híbrido",
    "GGRC11": "Tijolo · Logística",
    "BTCI11": "Papel",
    "XPML11": "Tijolo · Shopping",
    "VGHF11": "Papel · Multiestratégia",
    "PORD11": "Papel",
    "XPCA11": "Fiagro · Papel",
    "KNCR11": "Papel · High Grade",
    "WRLD11": "Global (MSCI World)",
}


def _fold_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text)
    folded = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    return folded.lower().strip()


def parse_brl(raw: str | None) -> float:
    """Converte textos monetários/percentuais pt-BR ou en-US para float.

    Aceita formatos como ``"R$ 1.234,56"``, ``"-11,86%"``, ``"1.500"`` e
    ``"1500.25"``. Quando não há vírgula e há ponto único com exatamente três
    dígitos após o ponto (e parte inteira diferente de zero), trata o ponto como
    separador de milhar pt-BR.

    Args:
        raw: Texto numérico; vazio ou ``None`` retorna ``0.0``.

    Returns:
        Valor numérico finito convertido.

    Raises:
        ValueError: Se o texto não for numérico ou não for finito.
    """
    if raw is None:
        return 0.0
    cleaned = raw.replace("R$", "").replace("%", "").replace("\xa0", "").strip()
    if not cleaned:
        return 0.0
    if "_" in cleaned:
        raise ValueError(f"Valor numérico inválido: {raw!r}")
    if cleaned[0] in ("-", "+"):
        cleaned = cleaned[0] + cleaned[1:].strip()
    if not cleaned or cleaned in ("-", "+"):
        raise ValueError(f"Valor numérico inválido: {raw!r}")

    if "," in cleaned:
        normalized = cleaned.replace(".", "").replace(",", ".")
    elif "." in cleaned:
        unsigned = cleaned.lstrip("+-")
        parts = unsigned.split(".")
        if len(parts) > 2:
            digits_ok = all(p.isdigit() for p in parts)
            triplets_ok = all(len(p) == 3 for p in parts[1:])
            if digits_ok and triplets_ok:
                normalized = cleaned.replace(".", "")
            else:
                raise ValueError(f"Valor numérico inválido: {raw!r}")
        else:
            before, after = parts
            valid_parts = before.isdigit() and after.isdigit()
            if len(after) == 3 and valid_parts and before != "0":
                normalized = cleaned.replace(".", "")
            else:
                normalized = cleaned
    else:
        normalized = cleaned

    try:
        value = float(normalized)
    except ValueError as exc:
        raise ValueError(f"Valor numérico inválido: {raw!r}") from exc
    if not math.isfinite(value):
        raise ValueError(f"Valor numérico inválido: {raw!r}")
    return value


def _is_divisible_row(class_name: str, row: dict[str, str]) -> bool:
    explicit = row.get("Divisível") or row.get("Divisivel")
    if explicit is not None and explicit.strip():
        flag = _fold_text(explicit)
        if flag in _TRUE_FLAGS:
            return True
        if flag in _FALSE_FLAGS:
            return False
        raise ValueError(f"Valor inválido na coluna Divisível: {explicit!r}")

    folded_class = _fold_text(class_name)
    if any(term in folded_class for term in _FIXED_INCOME_TERMS):
        return True
    if classify_asset_class(class_name) in ("stock", "fii") or any(
        term in folded_class for term in _VARIABLE_INCOME_TERMS
    ):
        return False

    qty_raw = (row.get("Quant.") or "").strip()
    price_raw = (row.get("Preço Atual") or "").strip()
    bal_raw = (row.get("Saldo") or "").strip()
    no_qty = not qty_raw or parse_brl(qty_raw) == 0.0
    return no_qty and not price_raw and bool(bal_raw)


def ensure_classes(session: Session) -> dict[str, AssetClass]:
    """Garante que as classes padrão existam e retorna todas indexadas por nome.

    Args:
        session: Sessão do banco de dados.

    Returns:
        Mapeamento ``nome_da_classe -> AssetClass``.
    """
    existing = {c.name: c for c in session.exec(select(AssetClass)).all()}
    for name, target, band, order in DEFAULT_CLASSES:
        if name not in existing:
            existing[name] = AssetClass(
                name=name, target_pct=target, band_pp=band, sort_order=order
            )
            session.add(existing[name])
    session.commit()
    return existing


def import_portfolio_csv(session: Session, content: str) -> int:
    """Cria ou atualiza ativos a partir do CSV da planilha.

    Reimportar atualiza quantidades e preços, preservando status, preço teto e
    segmento editados na interface. O "% Ideal" vira peso relativo dentro da
    classe.

    Args:
        session: Sessão do banco.
        content: Conteúdo do CSV separado por ponto e vírgula.

    Returns:
        Número de ativos importados ou atualizados.

    Raises:
        ValueError: Se o CSV estiver vazio, sem colunas obrigatórias ou com
            valores numéricos inválidos/negativos.
    """
    clean_content = content.lstrip("\ufeff")
    if not clean_content.strip():
        raise ValueError("Arquivo CSV vazio.")

    reader = csv.DictReader(io.StringIO(clean_content), delimiter=";")
    if not reader.fieldnames:
        raise ValueError("Cabeçalho do CSV ausente.")
    fieldnames = [name.strip() for name in reader.fieldnames if name is not None]
    reader.fieldnames = fieldnames
    required = {"Tipo de ativo", "Ativo"}
    missing = sorted(required - set(fieldnames))
    if missing:
        cols = ", ".join(missing)
        msg = f"Colunas obrigatórias ausentes no CSV (separador ';'): {cols}"
        raise ValueError(msg)

    classes = ensure_classes(session)
    seen_assets: dict[str, Asset] = {}
    count = 0

    try:
        for line_no, raw_row in enumerate(reader, start=2):
            row = {
                (k.strip() if isinstance(k, str) else ""): (v or "")
                for k, v in raw_row.items()
                if k is not None
            }
            class_name = row.get("Tipo de ativo", "").strip()
            ticker = row.get("Ativo", "").strip()
            if not class_name and not ticker:
                continue
            if not class_name or not ticker:
                req = "'Tipo de ativo' e 'Ativo'"
                raise ValueError(f"Linha {line_no}: {req} são obrigatórios.")

            if class_name not in classes:
                classes[class_name] = AssetClass(name=class_name, sort_order=99)
                session.add(classes[class_name])
                session.flush()

            asset_class_id = classes[class_name].id
            if asset_class_id is None:
                raise ValueError(f"Classe {class_name} sem id após flush")

            asset = seen_assets.get(ticker)
            if asset is None:
                stmt = select(Asset).where(Asset.ticker == ticker)
                asset = session.exec(stmt).first()
            if asset is None:
                asset = Asset(ticker=ticker, asset_class_id=asset_class_id)
            seen_assets[ticker] = asset

            try:
                divisible = _is_divisible_row(class_name, row)
                quantity = parse_brl(row.get("Quant."))
                avg_price = parse_brl(row.get("Preço Médio"))
                current_price = parse_brl(row.get("Preço Atual"))
                balance = parse_brl(row.get("Saldo"))
                weight = parse_brl(row.get("% Ideal"))
            except ValueError as exc:
                raise ValueError(f"Linha {line_no} ({ticker}): {exc}") from exc

            for label, num in (
                ("Quant.", quantity),
                ("Preço Médio", avg_price),
                ("Preço Atual", current_price),
                ("Saldo", balance),
                ("% Ideal", weight),
            ):
                if num < 0:
                    prefix = f"Linha {line_no} ({ticker}):"
                    raise ValueError(f"{prefix} '{label}' não pode ser negativo.")

            asset.asset_class_id = asset_class_id
            asset.divisible = divisible
            if asset.divisible:
                asset.balance = balance
                asset.quantity = 0.0
                asset.avg_price = 0.0
                asset.current_price = 0.0
            else:
                asset.quantity = quantity
                asset.avg_price = avg_price
                asset.current_price = current_price
                asset.balance = 0.0
            asset.weight = weight
            if not asset.segment:
                fallback = "Renda Fixa · Pós-fixado" if asset.divisible else ""
                asset.segment = DEFAULT_SEGMENTS.get(ticker, fallback)
            session.add(asset)
            count += 1

        session.commit()
    except ValueError:
        session.rollback()
        raise

    return count


_B3_SHEET_CLASS: list[tuple[tuple[str, ...], str, bool, str]] = [
    (("acoes", "acao"), "Ações", False, ""),
    (("fundo de investimento", "fundos de investimento", "fii"), "FIIs", False, ""),
    (("etf",), "ETFs", False, ""),
    (("bdr",), "BDRs", False, ""),
    (("tesouro direto",), "Renda Fixa", True, "Tesouro Direto"),
    (("renda fixa",), "Renda Fixa", True, "Renda Fixa · Pós-fixado"),
]

_B3_TICKER_RE = re.compile(r"^[A-Z]{4}\d{1,2}$")


@dataclass
class _B3PositionAgg:
    """Acumulador de posição consolidada de um ativo em várias corretoras."""

    ticker: str
    class_name: str
    divisible: bool
    default_segment: str
    quantity: float = 0.0
    current_price: float = 0.0
    balance: float = 0.0


def _resolve_b3_sheet(sheet_name: str) -> tuple[str, bool, str] | None:
    folded = _fold_text(sheet_name)
    for terms, class_name, divisible, default_seg in _B3_SHEET_CLASS:
        if any(term in folded for term in terms):
            return class_name, divisible, default_seg
    return None


def _cell_to_float(value: object) -> float:
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num):
            raise ValueError(f"Valor numérico inválido: {value!r}")
        return num
    text = str(value).strip()
    if not text or text in ("-", "—"):
        return 0.0
    return parse_brl(text)


def _find_col(headers: list[str], candidates: tuple[str, ...]) -> int | None:
    for idx, header in enumerate(headers):
        for cand in candidates:
            if header == cand or header.startswith(cand):
                return idx
    return None


def _extract_b3_ticker(code_val: object, product_val: object, divisible: bool) -> str:
    raw_code = str(code_val or "").strip()
    raw_prod = str(product_val or "").strip()
    if not divisible:
        if raw_code and raw_code not in ("-", "—"):
            return raw_code.upper()
        if " - " in raw_prod:
            candidate = raw_prod.split(" - ", 1)[0].strip().upper()
            if _B3_TICKER_RE.match(candidate):
                return candidate
        return raw_prod.upper()
    label = raw_prod or raw_code
    if len(label) > 60:
        label = label[:60].strip()
    return label


def _collect_b3_sheet_rows(
    sheet_rows: list[tuple[object, ...]],
    sheet_meta: tuple[str, bool, str],
    agg: dict[str, _B3PositionAgg],
) -> None:
    class_name, divisible, default_seg = sheet_meta
    if not sheet_rows:
        return
    headers = [_fold_text(str(cell or "")) for cell in sheet_rows[0]]
    col_code = _find_col(headers, ("codigo de negociacao", "codigo", "ativo", "ticker"))
    col_prod = _find_col(headers, ("produto", "titulo", "fundo"))
    col_qty = _find_col(headers, ("quantidade disponivel", "quantidade", "quant"))
    col_price = _find_col(headers, ("preco de fechamento", "preco atual", "cotacao"))
    col_val = _find_col(
        headers, ("valor atualizado", "valor bruto", "valor atual", "saldo")
    )
    if col_code is None and col_prod is None:
        return

    for row in sheet_rows[1:]:
        code_val = (
            row[col_code] if col_code is not None and col_code < len(row) else None
        )
        prod_val = (
            row[col_prod] if col_prod is not None and col_prod < len(row) else None
        )
        ticker = _extract_b3_ticker(code_val, prod_val, divisible)
        if not ticker or _fold_text(ticker) in ("total", "subtotal"):
            continue
        qty = (
            _cell_to_float(row[col_qty])
            if col_qty is not None and col_qty < len(row)
            else 0.0
        )
        price = (
            _cell_to_float(row[col_price])
            if col_price is not None and col_price < len(row)
            else 0.0
        )
        val = (
            _cell_to_float(row[col_val])
            if col_val is not None and col_val < len(row)
            else 0.0
        )
        if divisible and val <= 0:
            continue
        if not divisible and qty <= 0:
            continue

        entry = agg.get(ticker)
        if entry is None:
            entry = _B3PositionAgg(
                ticker=ticker,
                class_name=class_name,
                divisible=divisible,
                default_segment=default_seg,
            )
            agg[ticker] = entry
        entry.quantity += qty
        entry.balance += val
        if price > 0:
            entry.current_price = price
        elif not divisible and qty > 0 and val > 0 and entry.current_price == 0:
            entry.current_price = round(val / qty, 2)


def import_b3_position_xlsx(session: Session, raw_bytes: bytes) -> int:
    """Importa o relatório oficial de Posição (.xlsx) da Área do Investidor B3.

    Consolida ativos repetidos entre diferentes corretoras, atualiza quantidades,
    preços atuais e saldos de renda fixa, e preserva preço médio, peso, preço
    teto, status e segmento já configurados na carteira.

    Args:
        session: Sessão ativa do banco de dados.
        raw_bytes: Conteúdo binário do arquivo ``.xlsx`` exportado da B3.

    Returns:
        Número de ativos importados ou atualizados.

    Raises:
        ValueError: Se o arquivo ``.xlsx`` for inválido ou não contiver nenhuma
            posição reconhecida nas abas da B3.
    """
    try:
        wb = load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=True)
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise ValueError("Arquivo Excel (.xlsx) da B3 inválido ou corrompido.") from exc

    agg: dict[str, _B3PositionAgg] = {}
    try:
        for name in wb.sheetnames:
            meta = _resolve_b3_sheet(name)
            if meta is None:
                continue
            sheet = wb[name]
            rows = list(sheet.iter_rows(values_only=True))
            _collect_b3_sheet_rows(rows, meta, agg)
    finally:
        wb.close()

    if not agg:
        raise ValueError(
            "Nenhuma posição reconhecida no Excel da B3 "
            "(esperadas abas como Ações, Fundo de Investimento, ETF, Renda Fixa ou "
            "Tesouro Direto)."
        )

    classes = ensure_classes(session)
    now = datetime.now(UTC)
    count = 0

    for item in agg.values():
        if item.class_name not in classes:
            classes[item.class_name] = AssetClass(name=item.class_name, sort_order=99)
            session.add(classes[item.class_name])
            session.flush()
        asset_class_id = classes[item.class_name].id
        if asset_class_id is None:
            raise ValueError(f"Classe {item.class_name} sem id após flush")

        stmt = select(Asset).where(Asset.ticker == item.ticker)
        asset = session.exec(stmt).first()
        is_new = asset is None
        if asset is None:
            asset = Asset(
                ticker=item.ticker,
                asset_class_id=asset_class_id,
                weight=1.0,
            )

        asset.asset_class_id = asset_class_id
        asset.divisible = item.divisible
        if item.divisible:
            asset.balance = round(item.balance, 2)
            asset.quantity = 0.0
            asset.avg_price = 0.0
            asset.current_price = 0.0
        else:
            asset.quantity = round(item.quantity, 6)
            if item.current_price > 0:
                asset.current_price = round(item.current_price, 2)
                asset.price_updated_at = now
                if is_new or asset.avg_price <= 0:
                    asset.avg_price = asset.current_price
            asset.balance = 0.0
        if not asset.segment:
            asset.segment = DEFAULT_SEGMENTS.get(item.ticker, item.default_segment)
        session.add(asset)
        count += 1

    session.commit()
    return count


def import_portfolio_file(
    session: Session, raw_bytes: bytes, filename: str = ""
) -> tuple[int, str]:
    """Detecta automaticamente o formato (B3 .xlsx ou Investidor10 .csv) e importa.

    Args:
        session: Sessão ativa do banco de dados.
        raw_bytes: Conteúdo binário enviado pelo usuário.
        filename: Nome original do arquivo enviado.

    Returns:
        Tupla ``(quantidade_ativos, origem)`` indicando quantos ativos foram
        importados e qual formato foi detectado.

    Raises:
        ValueError: Se o arquivo estiver vazio ou inválido para o formato detectado.
    """
    if not raw_bytes:
        raise ValueError("Arquivo vazio.")
    is_xlsx = filename.lower().endswith(".xlsx") or raw_bytes[:4] == b"PK\x03\x04"
    if is_xlsx:
        count = import_b3_position_xlsx(session, raw_bytes)
        return count, "Área do Investidor B3 (.xlsx)"

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        text = raw_bytes.decode("latin-1")
    count = import_portfolio_csv(session, text)
    return count, "Planilha CSV (Investidor10)"
