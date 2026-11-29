"""Testes unitários do importador de CSV e conversor de números brasileiros."""

from pathlib import Path

import pytest
from sqlmodel import Session, select

from app.database.models import Asset, AssetStatus
from app.database.session import engine
from app.services.importer import import_portfolio_csv, parse_brl

SAMPLE_CSV = Path(__file__).resolve().parent.parent / "data" / "carteira_exemplo.csv"


def test_parse_brl_formatos_validos_e_invalidos() -> None:
    """Valida conversão de strings pt-BR/en-US e rejeição de entradas inválidas."""
    assert parse_brl(None) == 0.0
    assert parse_brl("") == 0.0
    assert parse_brl("   ") == 0.0
    assert parse_brl("R$ 1.234,56") == 1234.56
    assert parse_brl("-11,86%") == -11.86
    assert parse_brl("1.500") == 1500.0
    assert parse_brl("1500.25") == 1500.25
    assert parse_brl("0.125") == 0.125

    for invalid in ("abc", "nan", "inf", "-inf", "R$ -", "1_000"):
        with pytest.raises(ValueError):
            parse_brl(invalid)


def test_import_rv_com_quantidade_zero_nao_vira_divisivel() -> None:
    """Garante que ativos de RV com quantidade zero mantenham divisible=False."""
    csv_text = "\n".join(
        [
            "Tipo de ativo;Ativo;Quant.;Preço Médio;Preço Atual;Saldo;% Ideal",
            "Ações;PETR4;0;R$ 0,00;R$ 38,00;R$ 0,00;10,00%",
            "FIIs;HGLG11;0;R$ 0,00;R$ 155,00;R$ 0,00;10,00%",
            "ETFs;IVVB11;0;R$ 0,00;R$ 330,00;R$ 0,00;10,00%",
        ]
    )
    with Session(engine) as session:
        count = import_portfolio_csv(session, csv_text)
        assert count == 3

        assets = {a.ticker: a for a in session.exec(select(Asset)).all()}
        assert assets["PETR4"].divisible is False
        assert assets["PETR4"].quantity == 0.0
        assert assets["PETR4"].current_price == 38.0
        assert assets["PETR4"].segment == ""
        assert assets["HGLG11"].divisible is False
        assert assets["IVVB11"].divisible is False


def test_import_renda_fixa_com_quant_um_e_coluna_divisivel() -> None:
    """Valida detecção de divisibilidade por classe e coluna explícita Divisível."""
    header = ";".join(
        [
            "Tipo de ativo",
            "Ativo",
            "Quant.",
            "Preço Médio",
            "Preço Atual",
            "Saldo",
            "% Ideal",
            "Divisível",
        ]
    )
    csv_text = "\n".join(
        [
            header,
            "Renda Fixa;CDB Banco;1;;;R$ 1.000,00;50,00%;",
            "Classe Custom;COFRE;5;R$ 10,00;R$ 10,00;R$ 50,00;10,00%;Sim",
            "Renda Fixa;TESOURO_COTA;2;R$ 100,00;R$ 110,00;R$ 220,00;20,00%;Não",
        ]
    )
    with Session(engine) as session:
        count = import_portfolio_csv(session, csv_text)
        assert count == 3

        assets = {a.ticker: a for a in session.exec(select(Asset)).all()}
        assert assets["CDB Banco"].divisible is True
        assert assets["CDB Banco"].balance == 1000.0
        assert assets["CDB Banco"].quantity == 0.0
        assert assets["COFRE"].divisible is True
        assert assets["COFRE"].balance == 50.0
        assert assets["TESOURO_COTA"].divisible is False
        assert assets["TESOURO_COTA"].quantity == 2.0
        assert assets["TESOURO_COTA"].current_price == 110.0


def test_import_csv_invalido_falha_sem_commit_parcial() -> None:
    """Garante rejeição de CSV malformado ou com negativos sem persistência parcial."""
    with Session(engine) as session:
        with pytest.raises(ValueError, match="vazio"):
            import_portfolio_csv(session, "   ")

        comma_csv = "Tipo de ativo,Ativo,Quant.\nAções,PETR4,10\n"
        with pytest.raises(ValueError, match="Colunas obrigatórias"):
            import_portfolio_csv(session, comma_csv)

        neg_csv = "\n".join(
            [
                "Tipo de ativo;Ativo;Quant.;Preço Médio;Preço Atual;Saldo;% Ideal",
                "Ações;TAEE11;10;R$ 34,00;R$ 35,00;R$ 350,00;10,00%",
                "Ações;BBAS3;-5;R$ 25,00;R$ 26,00;R$ 0,00;10,00%",
            ]
        )
        with pytest.raises(ValueError, match="BBAS3"):
            import_portfolio_csv(session, neg_csv)

        assert session.exec(select(Asset)).all() == []


def test_reimport_preserva_campos_editados_e_limpa_obsoletos() -> None:
    """Valida preservação de status/teto/segmento e limpeza ao mudar divisibilidade."""
    content = SAMPLE_CSV.read_text(encoding="utf-8")
    with Session(engine) as session:
        assert import_portfolio_csv(session, content) == 7

        taee = session.exec(select(Asset).where(Asset.ticker == "TAEE11")).first()
        assert taee is not None
        taee.status = AssetStatus.EM_REVISAO
        taee.price_ceiling = 33.50
        taee.segment = "Transmissão Elétrica"
        session.add(taee)
        session.commit()

        assert import_portfolio_csv(session, content) == 7
        stmt_taee = select(Asset).where(Asset.ticker == "TAEE11")
        taee_after = session.exec(stmt_taee).first()
        assert taee_after is not None
        assert taee_after.status == AssetStatus.EM_REVISAO
        assert taee_after.price_ceiling == 33.50
        assert taee_after.segment == "Transmissão Elétrica"

        # Alterna um ativo de RF para RV e valida limpeza do balance obsoleto
        flip_csv = "\n".join(
            [
                "Tipo de ativo;Ativo;Quant.;Preço Médio;Preço Atual;Saldo;% Ideal",
                "Ações;Tesouro Selic 2029;3;R$ 100,00;R$ 105,00;R$ 315,00;10,00%",
            ]
        )
        assert import_portfolio_csv(session, flip_csv) == 1
        stmt_flip = select(Asset).where(Asset.ticker == "Tesouro Selic 2029")
        flipped = session.exec(stmt_flip).first()
        assert flipped is not None
        assert flipped.divisible is False
        assert flipped.balance == 0.0
        assert flipped.quantity == 3.0


def _build_b3_sample_xlsx() -> bytes:
    """Gera um arquivo .xlsx sintético no layout da Área do Investidor B3."""
    import io

    from openpyxl import Workbook

    wb = Workbook()
    ws_acoes = wb.active
    assert ws_acoes is not None
    ws_acoes.title = "Ações"
    ws_acoes.append(
        [
            "Produto",
            "Instituição",
            "Código de Negociação",
            "Quantidade",
            "Preço de Fechamento",
            "Valor Atualizado",
        ]
    )
    # PETR4 dividida em duas corretoras para validar consolidação
    ws_acoes.append(
        ["PETR4 - PETROLEO BRASILEIRO", "Corretora A", "PETR4", 10, 39.50, 395.00]
    )
    ws_acoes.append(
        ["PETR4 - PETROLEO BRASILEIRO", "Corretora B", "PETR4", 15, 39.50, 592.50]
    )
    ws_acoes.append(["Total", "", "", 25, "", 987.50])

    ws_fiis = wb.create_sheet("Fundo de Investimento")
    ws_fiis.append(
        [
            "Produto",
            "Código de Negociação",
            "Quantidade",
            "Preço de Fechamento",
            "Valor Atualizado",
        ]
    )
    ws_fiis.append(["HGLG11 - CSHG LOGISTICA", "HGLG11", 5, 160.00, 800.00])

    ws_etf = wb.create_sheet("ETF")
    ws_etf.append(
        [
            "Produto",
            "Código de Negociação",
            "Quantidade",
            "Preço de Fechamento",
            "Valor Atualizado",
        ]
    )
    ws_etf.append(["WRLD11 - INVEST", "WRLD11", 4, 112.50, 450.00])

    ws_rf = wb.create_sheet("Renda Fixa")
    ws_rf.append(["Produto", "Instituição", "Valor Atualizado"])
    ws_rf.append(["CDB Liquidez Diária 100% CDI", "Banco Inter", "R$ 3.500,50"])

    ws_td = wb.create_sheet("Tesouro Direto")
    ws_td.append(["Produto", "Instituição", "Quantidade", "Valor Atualizado"])
    ws_td.append(["Tesouro Selic 2029", "NuInvest", 0.5, 7250.25])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_import_b3_xlsx_consolida_corretoras_e_preserva_configuracoes() -> None:
    """Importa Excel da B3 consolidando corretoras e preservando PM/peso/teto."""
    from app.database.models import AssetStatus
    from app.services.importer import import_b3_position_xlsx

    raw_xlsx = _build_b3_sample_xlsx()
    with Session(engine) as session:
        count = import_b3_position_xlsx(session, raw_xlsx)
        assert count == 5

        petr = session.exec(select(Asset).where(Asset.ticker == "PETR4")).first()
        assert petr is not None
        assert petr.quantity == 25.0
        assert petr.current_price == 39.5
        assert petr.avg_price == 39.5
        assert petr.price_updated_at is not None

        # Ajusta PM, peso, teto e status e reimporta para garantir preservação
        petr.avg_price = 31.20
        petr.weight = 3.0
        petr.price_ceiling = 42.0
        petr.status = AssetStatus.EM_REVISAO
        session.add(petr)
        session.commit()

        assert import_b3_position_xlsx(session, raw_xlsx) == 5
        session.refresh(petr)
        assert petr.avg_price == 31.20
        assert petr.weight == 3.0
        assert petr.price_ceiling == 42.0
        assert petr.status == AssetStatus.EM_REVISAO

        hglg = session.exec(select(Asset).where(Asset.ticker == "HGLG11")).first()
        assert hglg is not None and hglg.quantity == 5.0

        cdb = session.exec(
            select(Asset).where(Asset.ticker == "CDB Liquidez Diária 100% CDI")
        ).first()
        assert cdb is not None and cdb.divisible is True and cdb.balance == 3500.50

        td = session.exec(
            select(Asset).where(Asset.ticker == "Tesouro Selic 2029")
        ).first()
        assert td is not None and td.divisible is True and td.balance == 7250.25


def test_rota_importar_detecta_b3_xlsx_e_rejeita_invalido() -> None:
    """POST /importar aceita .xlsx da B3 e retorna 422 para arquivo inválido."""
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app)
    raw_xlsx = _build_b3_sample_xlsx()
    resp = client.post(
        "/importar",
        files={
            "arquivo": (
                "posicao-2026-11-28.xlsx",
                raw_xlsx,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert resp.status_code == 200
    assert "5 ativos importados/atualizados" in resp.text
    assert "B3 (.xlsx)" in resp.text

    bad = client.post(
        "/importar",
        files={
            "arquivo": ("corrompido.xlsx", b"nao-eh-zip", "application/octet-stream")
        },
    )
    assert bad.status_code == 422
