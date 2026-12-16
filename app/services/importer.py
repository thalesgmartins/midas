"""Leitura da planilha da carteira (CSV Investidor10 e Excel/CSV B3)."""

from __future__ import annotations

import csv
import hashlib
import io
import math
import re
import unicodedata
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime

from openpyxl import load_workbook
from sqlmodel import Session, select

from app.database.models import (
    Asset,
    AssetClass,
    AssetType,
    IncomeEvent,
    IncomeType,
    PortfolioSnapshot,
    Transaction,
    TransactionType,
)
from app.services import ledger
from app.services.valuation import classify_asset_class, infer_asset_type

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
    added = False
    for name, target, band, order in DEFAULT_CLASSES:
        if name not in existing:
            existing[name] = AssetClass(
                name=name, target_pct=target, band_pp=band, sort_order=order
            )
            session.add(existing[name])
            added = True
    if added:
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
                asset_is_new = True
            else:
                asset_is_new = False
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
            if asset_is_new:
                asset.asset_type = AssetType(
                    infer_asset_type(ticker, divisible=divisible, class_name=class_name)
                )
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
            sheet.reset_dimensions()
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
                asset_type=AssetType(
                    infer_asset_type(
                        item.ticker,
                        divisible=item.divisible,
                        class_name=item.class_name,
                    )
                ),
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


_B3_FRAC_TICKER_RE = re.compile(r"^([A-Z]{4}\d{1,2})F$")
_B3_RF_TERMS = (
    "cdb",
    "tesouro",
    "lci",
    "lca",
    "cri",
    "cra",
    "debenture",
    "rdb",
    "letra financeira",
    "ntn",
    "ltn",
    "lft",
    "renda fixa",
)
_B3_KNOWN_ETFS = frozenset(
    {
        "BOVA11",
        "BOVV11",
        "IVVB11",
        "WRLD11",
        "SMAL11",
        "SMALL11",
        "HASH11",
        "DIVO11",
        "SPXI11",
        "NASD11",
        "XFIX11",
        "B5P211",
        "IMAB11",
        "LFTS11",
    }
)
_B3_IGNORED_MOV_TERMS = (
    "emprestimo",
    "direito de subscricao",
    "direitos de subscricao",
    "cessao de direitos",
    "atualizacao",
    "fracao em ativos",
    "recibo de subscricao",
    "solicitacao de subscricao",
)
_B3_OUTROS_INCOME_TERMS = (
    "amortizacao",
    "reembolso",
    "aluguel",
    "leilao de fracao",
)
_B3_LEDGER_ALLOWED_EXTS = (".xlsx", ".csv", ".txt")
_PLUGGY_DEDUP_TOLERANCE_BRL = 0.05


@dataclass(frozen=True)
class B3LedgerImportResult:
    """Resumo da importação de extrato de movimentações e proventos da B3."""

    transactions_added: int
    income_events_added: int
    skipped_count: int
    snapshots_rebuilt: int
    source_label: str


@dataclass(frozen=True)
class _B3LedgerCols:
    """Índices de colunas detectados no cabeçalho de extrato B3."""

    col_date: int
    col_dir: int | None
    col_mov: int | None
    col_code: int | None
    col_prod: int | None
    col_qty: int | None
    col_price: int | None
    col_val: int | None
    col_fees: int | None


@dataclass(frozen=True)
class _ParsedB3Row:
    """Linha de extrato B3 classificada como transação ou provento."""

    ref_date: date
    ticker: str
    asset_class: str
    is_tx: bool
    tx_type: TransactionType | None
    income_type: IncomeType | None
    quantity: float
    unit_price: float
    amount: float
    fees: float
    notes: str


def _find_col_strict(
    headers: list[str],
    candidates: tuple[str, ...],
    exclude: set[int],
) -> int | None:
    for cand in candidates:
        for idx, header in enumerate(headers):
            if idx not in exclude and header == cand:
                return idx
    for cand in candidates:
        for idx, header in enumerate(headers):
            if idx not in exclude and header.startswith(cand):
                return idx
    return None


def _detect_b3_ledger_cols(raw_headers: tuple[object, ...]) -> _B3LedgerCols | None:
    headers = [_fold_text(str(cell or "")) for cell in raw_headers]
    used: set[int] = set()

    col_date = _find_col_strict(
        headers,
        (
            "data do negocio",
            "data de movimentacao",
            "data movimentacao",
            "data negocio",
            "data",
        ),
        used,
    )
    if col_date is None:
        return None
    used.add(col_date)

    col_dir = _find_col_strict(
        headers,
        (
            "entrada/saida",
            "tipo de movimentacao",
            "tipo movimentacao",
            "compra/venda",
            "c/v",
            "operacao",
        ),
        used,
    )
    if col_dir is not None:
        used.add(col_dir)

    col_mov = _find_col_strict(
        headers,
        ("movimentacao", "tipo de evento", "evento", "tipo", "historico", "descricao"),
        used,
    )
    if col_mov is not None:
        used.add(col_mov)

    if col_dir is None and col_mov is None:
        return None

    col_code = _find_col_strict(
        headers,
        ("codigo de negociacao", "codigo", "ticker", "ativo"),
        used,
    )
    if col_code is not None:
        used.add(col_code)

    col_prod = _find_col_strict(
        headers,
        ("produto", "titulo", "fundo", "papel"),
        used,
    )
    if col_prod is not None:
        used.add(col_prod)

    if col_code is None and col_prod is None:
        return None

    col_qty = _find_col_strict(headers, ("quantidade", "quant.", "quant", "qtd"), used)
    if col_qty is not None:
        used.add(col_qty)

    col_price = _find_col_strict(
        headers,
        ("preco unitario", "preco medio", "valor unitario", "preco"),
        used,
    )
    if col_price is not None:
        used.add(col_price)

    col_val = _find_col_strict(
        headers,
        (
            "valor da operacao",
            "valor operacao",
            "valor liquido",
            "valor total",
            "valor",
        ),
        used,
    )
    if col_val is not None:
        used.add(col_val)

    col_fees = _find_col_strict(
        headers,
        ("taxas", "taxa", "emolumentos", "custos", "corretagem"),
        used,
    )

    return _B3LedgerCols(
        col_date=col_date,
        col_dir=col_dir,
        col_mov=col_mov,
        col_code=col_code,
        col_prod=col_prod,
        col_qty=col_qty,
        col_price=col_price,
        col_val=col_val,
        col_fees=col_fees,
    )


def _parse_b3_date(value: object) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or text in ("-", "—"):
        return None
    date_part = text.split()[0].strip()
    if "/" in date_part:
        try:
            return datetime.strptime(date_part, "%d/%m/%Y").date()
        except ValueError:
            return None
    if len(date_part) >= 10:
        try:
            return date.fromisoformat(date_part[:10])
        except ValueError:
            return None
    return None


def _normalize_rv_candidate(token: str) -> str | None:
    clean = token.strip().upper()
    if not clean or clean in ("-", "—"):
        return None
    frac_match = _B3_FRAC_TICKER_RE.match(clean)
    if frac_match:
        return frac_match.group(1)
    if _B3_TICKER_RE.match(clean):
        return clean
    return None


def _extract_ledger_ticker(
    raw_code: str,
    raw_prod: str,
    existing_rf_folded: dict[str, str],
) -> tuple[str, bool]:
    code_ticker = _normalize_rv_candidate(raw_code)
    if code_ticker is not None:
        return code_ticker, False

    if " - " in raw_prod:
        left = raw_prod.split(" - ", 1)[0]
        prod_ticker = _normalize_rv_candidate(left)
        if prod_ticker is not None:
            return prod_ticker, False

    if raw_prod:
        first_token = raw_prod.split()[0]
        tok_ticker = _normalize_rv_candidate(first_token)
        if tok_ticker is not None:
            return tok_ticker, False

    label = " ".join((raw_prod or raw_code).split()).strip()
    if len(label) > 60:
        label = label[:60].strip()
    folded_label = _fold_text(label)
    if any(term in folded_label for term in _B3_RF_TERMS):
        matched_rf = existing_rf_folded.get(folded_label)
        return (matched_rf or label), True

    return label.upper(), False


def _infer_ledger_asset_class(
    ticker: str,
    is_rf: bool,
    ticker_classes: dict[str, str],
) -> str:
    if is_rf:
        return "Renda Fixa"
    existing = ticker_classes.get(ticker)
    if existing:
        return existing
    if ticker in _B3_KNOWN_ETFS:
        return "ETFs"
    if ticker.endswith(("34", "35", "39")):
        return "BDRs"
    if ticker.endswith("11"):
        return "FIIs"
    return "Ações"


def _cell_at(row: tuple[object, ...], idx: int | None) -> object:
    if idx is None or idx >= len(row):
        return None
    return row[idx]


def _classify_b3_ledger_row(
    row: tuple[object, ...],
    cols: _B3LedgerCols,
    ticker_classes: dict[str, str],
    existing_rf_folded: dict[str, str],
) -> _ParsedB3Row | None:
    ref_date = _parse_b3_date(_cell_at(row, cols.col_date))
    if ref_date is None:
        return None

    raw_code = str(_cell_at(row, cols.col_code) or "").strip()
    raw_prod = str(_cell_at(row, cols.col_prod) or "").strip()
    if not raw_code and not raw_prod:
        return None
    ticker, is_rf = _extract_ledger_ticker(raw_code, raw_prod, existing_rf_folded)
    if not ticker or _fold_text(ticker) in ("total", "subtotal"):
        return None

    dir_raw = str(_cell_at(row, cols.col_dir) or "").strip()
    mov_raw = str(_cell_at(row, cols.col_mov) or "").strip()
    dir_folded = _fold_text(dir_raw)
    mov_folded = _fold_text(mov_raw)
    notes = " · ".join(part for part in (mov_raw, dir_raw) if part)

    if any(term in mov_folded for term in _B3_IGNORED_MOV_TERMS):
        return None
    if "transferencia" in mov_folded and "liquidacao" not in mov_folded:
        return None

    try:
        qty_val = _cell_to_float(_cell_at(row, cols.col_qty))
        price_val = _cell_to_float(_cell_at(row, cols.col_price))
        total_val = _cell_to_float(_cell_at(row, cols.col_val))
        fees_val = _cell_to_float(_cell_at(row, cols.col_fees))
    except ValueError:
        return None

    asset_class = _infer_ledger_asset_class(ticker, is_rf, ticker_classes)

    # 1) Proventos -> IncomeEvent
    income_type: IncomeType | None = None
    if "juros sobre capital" in mov_folded or "jcp" in mov_folded:
        income_type = IncomeType.JCP
    elif "dividendo" in mov_folded:
        income_type = IncomeType.DIVIDENDO
    elif "rendimento" in mov_folded:
        income_type = IncomeType.RENDIMENTO_FII
    elif any(term in mov_folded for term in _B3_OUTROS_INCOME_TERMS):
        income_type = IncomeType.OUTROS

    if income_type is not None:
        net_amt = (
            abs(total_val)
            if abs(total_val) > 0
            else round(abs(qty_val) * abs(price_val), 2)
        )
        if net_amt <= 0:
            return None
        return _ParsedB3Row(
            ref_date=ref_date,
            ticker=ticker,
            asset_class=asset_class,
            is_tx=False,
            tx_type=None,
            income_type=income_type,
            quantity=0.0,
            unit_price=0.0,
            amount=round(net_amt, 2),
            fees=0.0,
            notes=notes,
        )

    # 2) Eventos corporativos -> Transaction (BONUS / SPLIT)
    if "bonificacao" in mov_folded:
        qty = round(abs(qty_val), 6)
        if qty <= 0:
            return None
        cost = round(abs(total_val), 2)
        unit_px = round(cost / qty, 4) if cost > 0 else 0.0
        return _ParsedB3Row(
            ref_date=ref_date,
            ticker=ticker,
            asset_class=asset_class,
            is_tx=True,
            tx_type=TransactionType.BONUS,
            income_type=None,
            quantity=qty,
            unit_price=unit_px,
            amount=cost,
            fees=0.0,
            notes=notes,
        )

    if "desdobro" in mov_folded or "desdobramento" in mov_folded:
        qty = round(abs(qty_val), 6)
        if qty <= 0:
            return None
        return _ParsedB3Row(
            ref_date=ref_date,
            ticker=ticker,
            asset_class=asset_class,
            is_tx=True,
            tx_type=TransactionType.SPLIT,
            income_type=None,
            quantity=qty,
            unit_price=0.0,
            amount=0.0,
            fees=0.0,
            notes=notes,
        )

    if "grupamento" in mov_folded or "inplit" in mov_folded:
        qty = round(abs(qty_val), 6)
        if qty <= 0:
            return None
        return _ParsedB3Row(
            ref_date=ref_date,
            ticker=ticker,
            asset_class=asset_class,
            is_tx=True,
            tx_type=TransactionType.INPLIT,
            income_type=None,
            quantity=qty,
            unit_price=0.0,
            amount=0.0,
            fees=0.0,
            notes=notes,
        )

    # 3) Renda Fixa -> DEPOSIT / WITHDRAW
    is_credit = "credito" in dir_folded or "entrada" in dir_folded
    is_debit = "debito" in dir_folded or "saida" in dir_folded
    if is_rf:
        rf_tx_type: TransactionType | None = None
        if (
            "aplicacao" in mov_folded
            or "compra" in mov_folded
            or dir_folded.startswith(("compra", "aplicacao"))
            or ("liquidacao" in mov_folded and is_credit)
        ):
            rf_tx_type = TransactionType.DEPOSIT
        elif (
            "resgate" in mov_folded
            or "vencimento" in mov_folded
            or "venda" in mov_folded
            or dir_folded.startswith(("venda", "resgate"))
            or ("liquidacao" in mov_folded and is_debit)
        ):
            rf_tx_type = TransactionType.WITHDRAW
        if rf_tx_type is None:
            return None
        rf_amount = (
            abs(total_val)
            if abs(total_val) > 0
            else round(abs(qty_val) * abs(price_val), 2)
        )
        if rf_amount <= 0:
            return None
        return _ParsedB3Row(
            ref_date=ref_date,
            ticker=ticker,
            asset_class="Renda Fixa",
            is_tx=True,
            tx_type=rf_tx_type,
            income_type=None,
            quantity=0.0,
            unit_price=0.0,
            amount=round(rf_amount, 2),
            fees=round(max(0.0, abs(fees_val)), 4),
            notes=notes,
        )

    # 4) Trades RV -> BUY / SELL
    rv_tx_type: TransactionType | None = None
    if (
        dir_folded.startswith("compra")
        or dir_folded == "c"
        or "compra" in mov_folded
        or ("liquidacao" in mov_folded and is_credit)
    ):
        rv_tx_type = TransactionType.BUY
    elif (
        dir_folded.startswith("venda")
        or dir_folded == "v"
        or "venda" in mov_folded
        or ("liquidacao" in mov_folded and is_debit)
    ):
        rv_tx_type = TransactionType.SELL

    if rv_tx_type is None:
        return None
    qty = round(abs(qty_val), 6)
    if qty <= 0:
        return None
    price = abs(price_val)
    amount = abs(total_val)
    if price <= 0 and amount <= 0 and "liquidacao" in mov_folded:
        return None
    if amount <= 0 and price > 0:
        amount = round(qty * price, 2)
    if price <= 0 and amount > 0:
        price = round(amount / qty, 4)

    return _ParsedB3Row(
        ref_date=ref_date,
        ticker=ticker,
        asset_class=asset_class,
        is_tx=True,
        tx_type=rv_tx_type,
        income_type=None,
        quantity=qty,
        unit_price=round(price, 4),
        amount=round(amount, 2),
        fees=round(max(0.0, abs(fees_val)), 4),
        notes=notes,
    )


def _read_b3_ledger_tables_xlsx(
    raw_bytes: bytes,
) -> list[tuple[_B3LedgerCols, list[tuple[object, ...]]]]:
    try:
        wb = load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=True)
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise ValueError("Arquivo Excel (.xlsx) inválido ou corrompido.") from exc

    tables: list[tuple[_B3LedgerCols, list[tuple[object, ...]]]] = []
    try:
        for name in wb.sheetnames:
            sheet = wb[name]
            sheet.reset_dimensions()
            rows = list(sheet.iter_rows(values_only=True))
            for idx, header_row in enumerate(rows[:5]):
                cols = _detect_b3_ledger_cols(header_row)
                if cols is not None:
                    tables.append((cols, rows[idx + 1 :]))
                    break
    finally:
        wb.close()
    return tables


def _read_b3_ledger_tables_csv(
    raw_bytes: bytes,
) -> list[tuple[_B3LedgerCols, list[tuple[object, ...]]]]:
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw_bytes.decode("latin-1")
    if not text.strip():
        raise ValueError("Arquivo CSV vazio.")

    sample_lines = [ln for ln in text.splitlines() if ln.strip()][:5]
    semi_count = sum(ln.count(";") for ln in sample_lines)
    comma_count = sum(ln.count(",") for ln in sample_lines)
    delimiter = ";" if semi_count >= comma_count and semi_count > 0 else ","

    rows: list[tuple[object, ...]] = [
        tuple(row) for row in csv.reader(io.StringIO(text), delimiter=delimiter)
    ]
    for idx, header_row in enumerate(rows[:5]):
        cols = _detect_b3_ledger_cols(header_row)
        if cols is not None:
            return [(cols, rows[idx + 1 :])]
    return []


def _build_b3_external_id(parsed: _ParsedB3Row, dup_seq: int) -> str:
    prefix = "tx" if parsed.is_tx else "inc"
    kind_val = (
        parsed.tx_type.value
        if parsed.tx_type is not None
        else (parsed.income_type.value if parsed.income_type is not None else "")
    )
    qty = parsed.quantity if parsed.is_tx else 0.0
    payload = (
        f"{parsed.ref_date.isoformat()}|{parsed.ticker}|{kind_val}|"
        f"{qty:.6f}|{parsed.amount:.2f}|{dup_seq}"
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return f"b3:{prefix}:{digest}"


def _load_pluggy_dedup_index(session: Session) -> ledger.CrossSourceDedupIndex:
    return ledger.build_cross_source_dedup_index(session, only_source="pluggy")


def _matches_pluggy_record(
    parsed: _ParsedB3Row,
    pluggy_idx: ledger.CrossSourceDedupIndex,
) -> bool:
    if parsed.is_tx and parsed.tx_type is not None:
        return pluggy_idx.consume_tx(
            parsed.ref_date,
            parsed.ticker,
            parsed.tx_type,
            parsed.amount,
            tolerance=_PLUGGY_DEDUP_TOLERANCE_BRL,
        )
    if not parsed.is_tx and parsed.income_type is not None:
        return pluggy_idx.consume_income(
            parsed.ref_date,
            parsed.ticker,
            parsed.income_type,
            parsed.amount,
            tolerance=_PLUGGY_DEDUP_TOLERANCE_BRL,
        )
    return False


def import_b3_ledger_file(
    session: Session,
    raw_bytes: bytes,
    filename: str = "",
) -> B3LedgerImportResult:
    """Importa extratos B3 (Movimentação/Negociação .xlsx ou .csv) para o Ledger.

    A importação é idempotente via ``external_id`` determinístico e faz
    deduplicação cross-source contra registros ``source="pluggy"`` existentes
    (mesma data, ticker, tipo e diferença de valor <= R$ 0,05). Ao final,
    reconstrói a curva diária de ``PortfolioSnapshot`` (TWR).

    Args:
        session: Sessão ativa do banco de dados.
        raw_bytes: Conteúdo binário do arquivo enviado.
        filename: Nome original do arquivo enviado.

    Returns:
        ``B3LedgerImportResult`` com contagens de transações, proventos,
        linhas ignoradas/duplicadas e snapshots reconstruídos.

    Raises:
        ValueError: Se o arquivo estiver vazio, tiver formato não suportado ou
            não possuir cabeçalho reconhecível da Área do Investidor B3.
    """
    if not raw_bytes:
        raise ValueError("Arquivo vazio.")

    lower_name = filename.strip().lower()
    is_xlsx = lower_name.endswith(".xlsx") or raw_bytes[:4] == b"PK\x03\x04"
    if lower_name and not is_xlsx and not lower_name.endswith(_B3_LEDGER_ALLOWED_EXTS):
        raise ValueError("Formato não suportado. Envie um arquivo .xlsx ou .csv da B3.")

    if is_xlsx:
        tables = _read_b3_ledger_tables_xlsx(raw_bytes)
        source_label = "Extrato B3 (.xlsx)"
    else:
        tables = _read_b3_ledger_tables_csv(raw_bytes)
        source_label = "Extrato B3 (.csv)"

    if not tables:
        raise ValueError(
            "Cabeçalho de extrato B3 não reconhecido. Exporte Movimentação ou "
            "Negociação (.xlsx ou .csv) na Área do Investidor B3."
        )

    classes_by_id = {
        c.id: c.name for c in session.exec(select(AssetClass)).all() if c.id is not None
    }
    ticker_classes: dict[str, str] = {}
    existing_rf_folded: dict[str, str] = {}
    for asset in session.exec(select(Asset)).all():
        cls_name = classes_by_id.get(asset.asset_class_id)
        if cls_name:
            ticker_classes[asset.ticker] = cls_name
        if asset.divisible:
            existing_rf_folded[_fold_text(asset.ticker)] = asset.ticker

    existing_tx_ids: set[str] = {
        ext_id
        for ext_id in session.exec(select(Transaction.external_id)).all()
        if ext_id
    }
    existing_inc_ids: set[str] = {
        ext_id
        for ext_id in session.exec(select(IncomeEvent.external_id)).all()
        if ext_id
    }
    pluggy_idx = _load_pluggy_dedup_index(session)

    dup_counter: dict[tuple[bool, date, str, str, str, str], int] = defaultdict(int)
    now = datetime.now(UTC)
    tx_added = 0
    inc_added = 0
    skipped = 0
    added_txs: list[Transaction] = []

    for cols, rows in tables:
        for row in rows:
            if not any(cell is not None and str(cell).strip() for cell in row):
                continue
            parsed = _classify_b3_ledger_row(
                row, cols, ticker_classes, existing_rf_folded
            )
            if parsed is None:
                skipped += 1
                continue

            kind_val = (
                parsed.tx_type.value
                if parsed.tx_type is not None
                else (
                    parsed.income_type.value if parsed.income_type is not None else ""
                )
            )
            qty = parsed.quantity if parsed.is_tx else 0.0
            base_key = (
                parsed.is_tx,
                parsed.ref_date,
                parsed.ticker,
                kind_val,
                f"{qty:.6f}",
                f"{parsed.amount:.2f}",
            )
            dup_seq = dup_counter[base_key]
            dup_counter[base_key] = dup_seq + 1
            ext_id = _build_b3_external_id(parsed, dup_seq)

            if parsed.is_tx and parsed.tx_type is not None:
                if ext_id in existing_tx_ids or _matches_pluggy_record(
                    parsed, pluggy_idx
                ):
                    skipped += 1
                    continue
                new_tx = Transaction(
                    external_id=ext_id,
                    ticker=parsed.ticker,
                    asset_class=parsed.asset_class,
                    tx_type=parsed.tx_type,
                    trade_date=parsed.ref_date,
                    quantity=parsed.quantity,
                    unit_price=parsed.unit_price,
                    total_amount=parsed.amount,
                    fees=parsed.fees,
                    source="b3_extrato",
                    notes=parsed.notes,
                    created_at=now,
                )
                session.add(new_tx)
                added_txs.append(new_tx)
                existing_tx_ids.add(ext_id)
                tx_added += 1
            elif not parsed.is_tx and parsed.income_type is not None:
                if ext_id in existing_inc_ids or _matches_pluggy_record(
                    parsed, pluggy_idx
                ):
                    skipped += 1
                    continue
                session.add(
                    IncomeEvent(
                        external_id=ext_id,
                        ticker=parsed.ticker,
                        income_type=parsed.income_type,
                        pay_date=parsed.ref_date,
                        net_amount=parsed.amount,
                        source="b3_extrato",
                        notes=parsed.notes,
                        created_at=now,
                    )
                )
                existing_inc_ids.add(ext_id)
                inc_added += 1

    if tx_added or inc_added:
        if added_txs:
            session.flush()
            _reconcile_rv_assets_from_b3_txs(session, added_txs, now)
            for tx_obj in added_txs:
                ledger.record_decision_snapshot(session, tx_obj, "b3")
        session.commit()
        from app.services import analytics, performance

        analytics.clear_risk_cache()
        performance.clear_performance_cache()

    has_snapshots = session.exec(select(PortfolioSnapshot).limit(1)).first() is not None
    snapshots_rebuilt = 0
    if (tx_added + inc_added) > 0 or not has_snapshots:
        snapshots_rebuilt = ledger.rebuild_portfolio_snapshots(session)

    return B3LedgerImportResult(
        transactions_added=tx_added,
        income_events_added=inc_added,
        skipped_count=skipped,
        snapshots_rebuilt=snapshots_rebuilt,
        source_label=source_label,
    )


def _reconcile_rv_assets_from_b3_txs(
    session: Session,
    added_txs: list[Transaction],
    now: datetime,
) -> None:
    """Cria ou atualiza posições RV em ``Asset`` após importar transações B3."""
    rv_txs_by_ticker: dict[str, list[Transaction]] = defaultdict(list)
    for tx in added_txs:
        if tx.tx_type in (TransactionType.DEPOSIT, TransactionType.WITHDRAW):
            continue
        rv_txs_by_ticker[tx.ticker].append(tx)
    if not rv_txs_by_ticker:
        return

    classes = ensure_classes(session)
    existing_by_ticker: dict[str, Asset] = {
        a.ticker: a for a in session.exec(select(Asset)).all()
    }

    for ticker, new_list in rv_txs_by_ticker.items():
        all_txs = list(
            session.exec(
                select(Transaction)
                .where(Transaction.ticker == ticker)
                .order_by(Transaction.trade_date, Transaction.id)  # type: ignore[arg-type]
            ).all()
        )
        entries = [
            ledger.LedgerEntry(
                trade_date=t.trade_date,
                tx_type=t.tx_type,
                quantity=t.quantity,
                unit_price=t.unit_price,
                total_amount=t.total_amount,
                fees=t.fees,
            )
            for t in all_txs
        ]
        pos = ledger.compute_position_from_ledger(entries)
        existing = existing_by_ticker.get(ticker)

        if existing is not None:
            if existing.divisible:
                continue
            existing.quantity = pos.quantity
            if pos.quantity > 0 and pos.avg_price > 0:
                existing.avg_price = pos.avg_price
            existing.price_updated_at = now
            session.add(existing)
            continue

        if pos.quantity <= 0:
            continue
        cls_name = new_list[-1].asset_class or "Ações"
        cls = classes.get(cls_name)
        if cls is None:
            cls = AssetClass(
                name=cls_name,
                target_pct=0.0,
                band_pp=5.0,
                sort_order=len(classes) + 1,
            )
            session.add(cls)
            session.flush()
            classes[cls_name] = cls
        assert cls.id is not None

        last_px = next(
            (t.unit_price for t in reversed(new_list) if t.unit_price > 0),
            pos.avg_price,
        )
        asset = Asset(
            ticker=ticker,
            asset_class_id=cls.id,
            asset_type=AssetType(
                infer_asset_type(ticker, divisible=False, class_name=cls_name)
            ),
            segment=DEFAULT_SEGMENTS.get(ticker, ""),
            divisible=False,
            quantity=pos.quantity,
            avg_price=pos.avg_price,
            current_price=last_px,
            weight=1.0,
            price_updated_at=now,
        )
        session.add(asset)
        existing_by_ticker[ticker] = asset
