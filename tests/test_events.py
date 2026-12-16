"""Testes unitários do monitor de Fatos Relevantes da CVM (IPE)."""

from datetime import date
from unittest.mock import patch

from sqlmodel import Session

from app.database.models import Asset, AssetClass
from app.database.session import engine
from app.services.events import (
    events_report,
    parse_cvm_ipe_csv,
    parse_fnet_payload,
    sync_cvm_events,
    toggle_read,
)


def test_parse_cvm_ipe_csv_filtra_ativos_e_categorias() -> None:
    """Valida: Parse cvm ipe csv filtra ativos e categorias."""
    today = date.today().isoformat()
    csv_sample = (
        "CNPJ_Companhia;Nome_Companhia;Data_Referencia;Categoria;Tipo;Especie;"
        "Assunto;Data_Entrega;Link_Download;Protocolo_Entrega\n"
        f"00.000.000/0001-91;BANCO DO BRASIL S.A.;{today};Fato Relevante;"
        f"Fato Relevante;;Revisao de guidance 2026;{today};"
        f"https://cvm.gov.br/doc1.pdf;PROT-001\n"
        f"00.000.000/0001-91;BANCO DO BRASIL S.A.;{today};Calendario de Eventos;;;"
        f"Calendario anual;{today};https://cvm.gov.br/doc2.pdf;PROT-002\n"
        f"99.999.999/0001-00;EMPRESA QUALQUER S.A.;{today};Fato Relevante;"
        f"Fato Relevante;;Nao monitorada;{today};"
        f"https://cvm.gov.br/doc3.pdf;PROT-003\n"
    )
    items = parse_cvm_ipe_csv(csv_sample, {"BBAS3", "EGIE3"}, days_back=30)
    assert len(items) == 1
    assert items[0].ticker == "BBAS3"
    assert items[0].protocol == "PROT-001"
    assert "guidance" in items[0].subject


def test_sync_cvm_events_deduplica_e_marca_lido() -> None:
    """Valida: Sync cvm events deduplica e marca lido."""
    today = date.today().isoformat()
    csv_sample = (
        "CNPJ_Companhia;Nome_Companhia;Data_Referencia;Categoria;Tipo;Especie;Assunto;"
        "Data_Entrega;Link_Download;Protocolo_Entrega\n"
        f"02.474.103/0001-19;ENGIE BRASIL ENERGIA S.A.;{today};Aviso aos Acionistas;;;"
        f"Distribuicao de JCP;{today};https://cvm.gov.br/jcp.pdf;PROT-100\n"
    )
    with Session(engine) as session:
        cls = AssetClass(name="Ações", target_pct=100.0)
        session.add(cls)
        session.commit()
        session.refresh(cls)
        assert cls.id is not None

        session.add(
            Asset(ticker="EGIE3", asset_class_id=cls.id, quantity=6, current_price=25.0)
        )
        session.commit()

        with patch(
            "app.services.events._download_cvm_ipe_csv", return_value=csv_sample
        ):
            created_1, _ = sync_cvm_events(session)
            created_2, _ = sync_cvm_events(session)

        assert created_1 == 1
        assert created_2 == 0  # deduplicação por protocolo

        report = events_report(session)
        assert len(report.events) == 1
        assert report.unread_count == 1
        ev_id = report.events[0].id
        assert ev_id is not None

        toggled = toggle_read(session, ev_id)
        assert toggled is not None
        assert toggled.is_read is True
        assert events_report(session).unread_count == 0


def test_parse_fnet_payload_filtra_documentos_fii() -> None:
    """Valida: Parse fnet payload filtra documentos fii."""
    payload: dict[str, object] = {
        "data": [
            {
                "id": 1390465,
                "descricaoFundo": "PATRIA LOG FII",
                "categoriaDocumento": "Relatórios",
                "tipoDocumento": "Relatório Gerencial",
                "assunto": None,
                "dataEntrega": "23/11/2026 21:31",
            },
            {
                "id": 1389612,
                "descricaoFundo": "PATRIA LOG FII",
                "categoriaDocumento": "Fato Relevante",
                "tipoDocumento": "",
                "assunto": "Aquisicao de galpao",
                "dataEntrega": "19/11/2026 19:48",
            },
            {
                "id": 1385439,
                "descricaoFundo": "PATRIA LOG FII",
                "categoriaDocumento": "Informes Periódicos",
                "tipoDocumento": "Informe Mensal Estruturado",
                "assunto": None,
                "dataEntrega": "13/11/2026 19:55",
            },
        ]
    }
    items = parse_fnet_payload("HGLG11", payload)
    assert len(items) == 2
    assert items[0].protocol == "FNET-1390465"
    assert items[0].category == "Relatório Gerencial"
    assert items[1].protocol == "FNET-1389612"
    assert "exibirDocumento?id=1389612" in items[1].document_url


def test_prepare_event_document_response_pdf_zip_e_xml() -> None:
    """Normaliza PDF, ZIP contendo PDF e XML cru da CVM para exibição inline."""
    import io
    import zipfile

    from app.services.events import prepare_event_document_response

    pdf_bytes = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n"
    payload, mime, fname = prepare_event_document_response(pdf_bytes, "CMIG4_1600128")
    assert payload == pdf_bytes
    assert mime == "application/pdf"
    assert fname == "CMIG4_1600128.pdf"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("doc.pdf", pdf_bytes)
    z_payload, z_mime, z_fname = prepare_event_document_response(
        buf.getvalue(), "BBAS3_999"
    )
    assert z_payload == pdf_bytes
    assert z_mime == "application/pdf"
    assert z_fname == "BBAS3_999.pdf"

    xml_bytes = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b"<Documento><Assunto>Pagamento de JCP</Assunto><Valor>0,52</Valor></Documento>"
    )
    x_payload, x_mime, x_fname = prepare_event_document_response(
        xml_bytes, "EGIE3_777", title="EGIE3 — JCP"
    )
    assert x_mime == "text/html; charset=utf-8"
    assert x_fname == "EGIE3_777.html"
    html_text = x_payload.decode("utf-8")
    assert "Pagamento de JCP" in html_text
    assert "0,52" in html_text
    assert "<table>" in html_text


def test_fetch_event_document_bloqueia_host_nao_autorizado() -> None:
    """Garante proteção anti-SSRF na allowlist de domínios oficiais."""
    import pytest

    from app.services.events import fetch_event_document

    with pytest.raises(ValueError, match="não autorizado"):
        fetch_event_document("http://127.0.0.1:8000/secret")


def test_rota_eventos_documento_inline_pdf_e_redirect_fnet(
    monkeypatch: object,
) -> None:
    """Valida proxy inline de PDF CVM, redirect FNet e link gerado em /eventos."""
    from datetime import UTC, date, datetime

    from fastapi.testclient import TestClient
    from sqlmodel import Session

    from app.database.models import MarketEvent
    from app.database.session import engine
    from app.main import app
    from app.services import events as events_service

    now = datetime.now(UTC)
    with Session(engine) as session:
        ev_cvm = MarketEvent(
            protocol="CVM-1600128",
            ticker="CMIG4",
            company_name="CEMIG",
            category="Fato Relevante",
            subject="Plano de investimentos",
            published_at=date(2026, 12, 10),
            document_url="https://www.rad.cvm.gov.br/ENET/frmDownloadDocumento.aspx?numProtocolo=1600128",
            created_at=now,
        )
        ev_fnet = MarketEvent(
            protocol="FNET-1411895",
            ticker="HGLG11",
            company_name="CSHG Logística",
            category="Fato Relevante",
            subject="Fato Relevante",
            published_at=date(2026, 12, 10),
            document_url="https://fnet.bmfbovespa.com.br/fnet/publico/exibirDocumento?id=1411895",
            created_at=now,
        )
        session.add(ev_cvm)
        session.add(ev_fnet)
        session.commit()
        session.refresh(ev_cvm)
        session.refresh(ev_fnet)
        cvm_id = ev_cvm.id
        fnet_id = ev_fnet.id

    assert cvm_id is not None and fnet_id is not None
    monkeypatch.setattr(  # type: ignore[attr-defined]
        events_service,
        "fetch_event_document",
        lambda url, timeout=20.0: b"%PDF-1.7\n%mock\n",
    )

    with TestClient(app) as client:
        page = client.get("/eventos")
        assert page.status_code == 200
        assert f'href="/eventos/{cvm_id}/documento"' in page.text
        assert "exibirDocumento?id=1411895" in page.text

        cvm_resp = client.get(f"/eventos/{cvm_id}/documento")
        assert cvm_resp.status_code == 200
        assert cvm_resp.headers["content-type"] == "application/pdf"
        assert "inline;" in cvm_resp.headers["content-disposition"]
        assert cvm_resp.content.startswith(b"%PDF-1.7")

        fnet_resp = client.get(f"/eventos/{fnet_id}/documento", follow_redirects=False)
        assert fnet_resp.status_code == 302
        assert "fnet.bmfbovespa.com.br" in fnet_resp.headers["location"]
