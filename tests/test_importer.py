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


def _build_b3_negociacao_xlsx() -> bytes:
    """Gera um .xlsx sintético no layout Negociação da Área do Investidor B3."""
    import io

    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Negociação"
    ws.append(
        [
            "Data do Negócio",
            "Tipo de Movimentação",
            "Mercado",
            "Código de Negociação",
            "Quantidade",
            "Preço",
            "Valor",
            "Taxas",
        ]
    )
    ws.append(
        ["10/01/2026", "Compra", "Mercado Fracionário", "BBAS3F", 10, 25.0, 250.0, 0.15]
    )
    ws.append(
        ["10/01/2026", "Compra", "Mercado Fracionário", "BBAS3F", 10, 25.0, 250.0, 0.15]
    )
    ws.append(["20/01/2026", "Venda", "Mercado à Vista", "BBAS3", 5, 28.0, 140.0, 0.10])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_import_b3_ledger_csv_movimentacao_completo_e_idempotente() -> None:
    """Importa Movimentação B3 CSV (trades, RF, proventos, eventos e ignorados)."""
    from app.database.models import (
        IncomeEvent,
        IncomeType,
        PortfolioSnapshot,
        Transaction,
        TransactionType,
    )
    from app.services.importer import import_b3_ledger_file

    csv_rows = [
        [
            "Entrada/Saída",
            "Data",
            "Movimentação",
            "Produto",
            "Instituição",
            "Quantidade",
            "Preço unitário",
            "Valor da Operação",
        ],
        [
            "Credito",
            "10/01/2026",
            "Transferência - Liquidação",
            "BBAS3 - BANCO DO BRASIL S.A.",
            "Inter",
            "10",
            "R$ 25,00",
            "R$ 250,00",
        ],
        [
            "Debito",
            "15/01/2026",
            "Transferência - Liquidação",
            "BBAS3F - BANCO DO BRASIL S.A.",
            "Inter",
            "2",
            "R$ 27,00",
            "R$ 54,00",
        ],
        [
            "Credito",
            "18/01/2026",
            "Aplicação",
            "CDB - Banco Inter 100% CDI",
            "Inter",
            "1",
            "R$ 1.000,00",
            "R$ 1.000,00",
        ],
        [
            "Debito",
            "25/01/2026",
            "Resgate",
            "CDB - Banco Inter 100% CDI",
            "Inter",
            "1",
            "R$ 200,00",
            "R$ 200,00",
        ],
        [
            "Credito",
            "20/01/2026",
            "Dividendo",
            "BBAS3 - BANCO DO BRASIL S.A.",
            "Inter",
            "10",
            "R$ 0,50",
            "R$ 5,00",
        ],
        [
            "Credito",
            "22/01/2026",
            "Juros Sobre Capital Próprio",
            "BBAS3 - BANCO DO BRASIL S.A.",
            "Inter",
            "10",
            "R$ 0,30",
            "R$ 3,00",
        ],
        [
            "Credito",
            "23/01/2026",
            "Rendimento",
            "HGLG11 - CSHG LOGISTICA",
            "Inter",
            "5",
            "R$ 1,10",
            "R$ 5,50",
        ],
        [
            "Credito",
            "24/01/2026",
            "Leilão de Fração",
            "ITSA3 - ITAUSA S.A.",
            "Inter",
            "1",
            "R$ 8,40",
            "R$ 8,40",
        ],
        [
            "Credito",
            "26/01/2026",
            "Bonificação em Ativos",
            "ITSA3 - ITAUSA S.A.",
            "Inter",
            "2",
            "R$ 10,00",
            "R$ 20,00",
        ],
        [
            "Credito",
            "27/01/2026",
            "Desdobro",
            "EGIE3 - ENGIE BRASIL",
            "Inter",
            "5",
            "R$ 0,00",
            "R$ 0,00",
        ],
        [
            "Debito",
            "28/01/2026",
            "Empréstimo",
            "BBAS3 - BANCO DO BRASIL S.A.",
            "Inter",
            "10",
            "R$ 0,00",
            "R$ 0,00",
        ],
        [
            "Credito",
            "28/01/2026",
            "Direito de Subscrição",
            "HGLG11 - CSHG LOGISTICA",
            "Inter",
            "2",
            "R$ 0,00",
            "R$ 0,00",
        ],
        [
            "Credito",
            "29/01/2026",
            "Atualização",
            "BBAS3 - BANCO DO BRASIL S.A.",
            "Inter",
            "10",
            "R$ 0,00",
            "R$ 0,00",
        ],
        [
            "Debito",
            "30/01/2026",
            "Transferência",
            "BBAS3 - BANCO DO BRASIL S.A.",
            "Inter",
            "8",
            "R$ 0,00",
            "R$ 0,00",
        ],
    ]
    csv_lines = [";".join(row) for row in csv_rows]
    raw_csv = ("\ufeff" + "\n".join(csv_lines)).encode("utf-8")

    with Session(engine) as session:
        res1 = import_b3_ledger_file(session, raw_csv, "movimentacao-b3.csv")
        assert res1.transactions_added == 6
        assert res1.income_events_added == 4
        assert res1.skipped_count == 4
        assert res1.snapshots_rebuilt >= 1
        assert "CSV" in res1.source_label.upper()

        txs = list(session.exec(select(Transaction)).all())
        incs = list(session.exec(select(IncomeEvent)).all())
        snaps = list(session.exec(select(PortfolioSnapshot)).all())
        assert len(txs) == 6
        assert len(incs) == 4
        assert len(snaps) >= 1
        assert all(tx.source == "b3_extrato" for tx in txs)
        assert all(inc.source == "b3_extrato" for inc in incs)
        assert {tx.tx_type for tx in txs} == {
            TransactionType.BUY,
            TransactionType.SELL,
            TransactionType.DEPOSIT,
            TransactionType.WITHDRAW,
            TransactionType.BONUS,
            TransactionType.SPLIT,
        }
        assert {inc.income_type for inc in incs} == {
            IncomeType.DIVIDENDO,
            IncomeType.JCP,
            IncomeType.RENDIMENTO_FII,
            IncomeType.OUTROS,
        }
        # BBAS3F normalizado para BBAS3
        assert all(tx.ticker != "BBAS3F" for tx in txs)

        # Reimportar o mesmo arquivo deve ser 100% idempotente
        res2 = import_b3_ledger_file(session, raw_csv, "movimentacao-b3.csv")
        assert res2.transactions_added == 0
        assert res2.income_events_added == 0
        assert res2.skipped_count == 14


def test_import_b3_ledger_xlsx_negociacao_e_dup_seq_mesmo_dia() -> None:
    """Importa Negociação .xlsx com duas compras idênticas no mesmo dia e taxas."""
    from app.database.models import Transaction
    from app.services.importer import import_b3_ledger_file

    raw_xlsx = _build_b3_negociacao_xlsx()
    with Session(engine) as session:
        res1 = import_b3_ledger_file(session, raw_xlsx, "negociacao-b3.xlsx")
        assert res1.transactions_added == 3
        assert res1.income_events_added == 0
        assert res1.skipped_count == 0
        assert ".xlsx" in res1.source_label

        txs = list(session.exec(select(Transaction)).all())
        assert len(txs) == 3
        assert all(tx.ticker == "BBAS3" for tx in txs)
        assert len({tx.external_id for tx in txs}) == 3
        assert sum(tx.fees for tx in txs) == pytest.approx(0.40)

        # Reimportação gera os mesmos hashes dup_seq 0 e 1 -> tudo ignorado
        res2 = import_b3_ledger_file(session, raw_xlsx, "negociacao-b3.xlsx")
        assert res2.transactions_added == 0
        assert res2.skipped_count == 3


def test_import_b3_ledger_deduplica_cross_source_com_pluggy() -> None:
    """Pula lançamentos B3 já existentes via Pluggy com diferença <= R$ 0,05."""
    from datetime import UTC, date, datetime

    from app.database.models import (
        IncomeEvent,
        IncomeType,
        Transaction,
        TransactionType,
    )
    from app.services.importer import import_b3_ledger_file

    now = datetime.now(UTC)
    with Session(engine) as session:
        session.add(
            Transaction(
                external_id="pluggy:tx-dup-1",
                ticker="BBAS3",
                asset_class="Ações",
                tx_type=TransactionType.BUY,
                trade_date=date(2026, 1, 10),
                quantity=10.0,
                unit_price=25.0,
                total_amount=250.00,
                fees=0.0,
                source="pluggy",
                created_at=now,
            )
        )
        session.add(
            IncomeEvent(
                external_id="pluggy:inc-dup-1",
                ticker="HGLG11",
                income_type=IncomeType.RENDIMENTO_FII,
                pay_date=date(2026, 1, 15),
                net_amount=11.00,
                source="pluggy",
                created_at=now,
            )
        )
        session.commit()

        # CSV com vírgula e latin-1:
        # 1) Compra BBAS3 diff=0.03 (<=0.05) -> pulada
        # 2) Rendimento HGLG11 diff=0.01 (<=0.05) -> pulado
        # 3) Compra BBAS3 outro valor diff=5.00 (>0.05) -> importada
        dedup_rows = [
            [
                "Data",
                "Entrada/Saída",
                "Movimentação",
                "Produto",
                "Quantidade",
                "Preço unitário",
                "Valor da Operação",
            ],
            [
                "10/01/2026",
                "Credito",
                "Transferência - Liquidação",
                "BBAS3 - BANCO DO BRASIL",
                "10",
                "25.003",
                "250.03",
            ],
            [
                "15/01/2026",
                "Credito",
                "Rendimento",
                "HGLG11 - CSHG LOGISTICA",
                "10",
                "1.10",
                "11.01",
            ],
            [
                "10/01/2026",
                "Credito",
                "Transferência - Liquidação",
                "BBAS3 - BANCO DO BRASIL",
                "10",
                "25.50",
                "255.00",
            ],
        ]
        csv_text = "\n".join(",".join(row) for row in dedup_rows)
        res = import_b3_ledger_file(
            session, csv_text.encode("latin-1"), "extrato-latin1.csv"
        )
        assert res.transactions_added == 1
        assert res.income_events_added == 0
        assert res.skipped_count == 2


def test_import_b3_ledger_rejeita_arquivos_invalidos() -> None:
    """Rejeita vazio, extensão inválida, .xlsx corrompido e cabeçalho desconhecido."""
    from app.services.importer import import_b3_ledger_file

    with Session(engine) as session:
        with pytest.raises(ValueError, match="vazio"):
            import_b3_ledger_file(session, b"", "vazio.csv")
        with pytest.raises(ValueError, match="Formato não suportado"):
            import_b3_ledger_file(session, b"hello", "extrato.pdf")
        with pytest.raises(ValueError, match="corrompido"):
            import_b3_ledger_file(session, b"nao-zip", "extrato.xlsx")
        with pytest.raises(ValueError, match="Cabeçalho"):
            import_b3_ledger_file(session, b"colA;colB\n1;2\n", "extrato.csv")


def test_import_b3_xlsx_dimension_a1_cria_asset_e_ignora_emprestimo_sem_preco() -> None:
    """Garante leitura .xlsx B3 com dimension A1:A1, criação de Asset e filtro BTC."""
    import io
    import zipfile

    from openpyxl import Workbook

    from app.services.importer import import_b3_ledger_file

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Movimentação"
    ws.append(
        [
            "Entrada/Saída",
            "Data",
            "Movimentação",
            "Produto",
            "Instituição",
            "Quantidade",
            "Preço unitário",
            "Valor da Operação",
        ]
    )
    ws.append(
        [
            "Credito",
            "09/12/2026",
            "Transferência - Liquidação",
            "PETR4 - PETROLEO BRASILEIRO S/A PETROBRAS",
            "INTER",
            1,
            42.43,
            42.43,
        ]
    )
    # Liquidação de empréstimo/aluguel sem preço deve ser ignorada
    ws.append(
        [
            "Debito",
            "15/12/2026",
            "Transferência - Liquidação",
            "BBSE3 - BB SEGURIDADE",
            "INTER",
            3,
            "-",
            "-",
        ]
    )
    raw_buf = io.BytesIO()
    wb.save(raw_buf)
    wb.close()

    # Simula bug real da B3: <dimension ref="A1:A1"/> no XML da planilha
    broken_buf = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(raw_buf.getvalue()), "r") as zin,
        zipfile.ZipFile(broken_buf, "w", zipfile.ZIP_DEFLATED) as zout,
    ):
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                xml_str = data.decode("utf-8")
                start = xml_str.find("<dimension ")
                end = xml_str.find("/>", start)
                if start != -1 and end != -1:
                    xml_str = (
                        xml_str[:start]
                        + '<dimension ref="A1:A1"/>'
                        + xml_str[end + 2 :]
                    )
                data = xml_str.encode("utf-8")
            zout.writestr(item, data)

    with Session(engine) as session:
        res = import_b3_ledger_file(
            session, broken_buf.getvalue(), "movimentacao-b3.xlsx"
        )
        assert res.transactions_added == 1
        assert res.skipped_count == 1
        petr = session.exec(select(Asset).where(Asset.ticker == "PETR4")).first()
        assert petr is not None
        assert petr.quantity == pytest.approx(1.0)
        assert petr.avg_price == pytest.approx(42.43)
        assert (
            session.exec(select(Asset).where(Asset.ticker == "BBSE3")).first() is None
        )
