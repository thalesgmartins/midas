"""Testes unitários da integração resiliente com a B3 (brapi.dev + yfinance)."""

import math
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch
from urllib.error import URLError

import orjson
import pandas as pd
from sqlmodel import Session

from app.database.models import Asset, AssetClass
from app.database.session import engine
from app.services import quotes


def _seed_assets() -> tuple[int, int]:
    with Session(engine) as session:
        cls_rv = AssetClass(name="Ações", target_pct=80.0)
        cls_rf = AssetClass(name="Renda Fixa", target_pct=20.0)
        session.add(cls_rv)
        session.add(cls_rf)
        session.commit()
        session.refresh(cls_rv)
        session.refresh(cls_rf)
        assert cls_rv.id is not None and cls_rf.id is not None

        old_ts = datetime(2025, 1, 1, 12, 0, tzinfo=UTC)
        a1 = Asset(
            ticker="PETR4",
            asset_class_id=cls_rv.id,
            segment="Energia",
            quantity=10.0,
            current_price=35.0,
            price_updated_at=old_ts,
        )
        a2 = Asset(
            ticker="WEGE3",
            asset_class_id=cls_rv.id,
            segment="Bens Industriais",
            quantity=5.0,
            current_price=48.0,
            price_updated_at=old_ts,
        )
        a3 = Asset(
            ticker="CDB",
            asset_class_id=cls_rf.id,
            segment="Reserva",
            divisible=True,
            balance=1000.0,
        )
        session.add(a1)
        session.add(a2)
        session.add(a3)
        session.commit()
        session.refresh(a1)
        session.refresh(a2)
        assert a1.id is not None and a2.id is not None
        return a1.id, a2.id


def test_update_quotes_brapi_primario_sucesso() -> None:
    """Atualiza ativos B3 via brapi.dev e ignora ativos divisíveis (renda fixa)."""
    id_petr, id_wege = _seed_assets()
    payload = orjson.dumps(
        {
            "results": [
                {"symbol": "PETR4", "regularMarketPrice": 39.42},
                {"symbol": "WEGE3", "regularMarketPrice": 52.10},
            ]
        }
    )

    mock_resp = MagicMock()
    mock_resp.read.return_value = payload
    mock_resp.__enter__.return_value = mock_resp

    with (
        patch("app.services.quotes.urlopen", return_value=mock_resp),
        Session(engine) as session,
    ):
        updated, failed = quotes.update_quotes(session, timeout=5.0)
        assert updated == 2
        assert failed == []
        petr = session.get(Asset, id_petr)
        wege = session.get(Asset, id_wege)
        assert petr is not None and petr.current_price == 39.42
        assert wege is not None and wege.current_price == 52.10
        assert petr.price_updated_at is not None


def test_update_quotes_fallback_yfinance_e_preserva_preco_em_falha() -> None:
    """Recorre ao yfinance quando brapi falha e preserva preços anteriores em falha."""
    id_petr, id_wege = _seed_assets()
    df_yf = pd.DataFrame({"Close": [41.25]}, index=[pd.Timestamp("2026-11-28")])

    with (
        patch("app.services.quotes.urlopen", side_effect=URLError("timeout")),
        patch("yfinance.download") as mock_yf,
        Session(engine) as session,
    ):
        # Simula PETR4 OK no yfinance e WEGE3 ausente/inválido
        multi_df = pd.DataFrame(
            {
                ("Close", "PETR4.SA"): [41.25],
                ("Close", "WEGE3.SA"): [math.nan],
            },
            index=[pd.Timestamp("2026-11-28")],
        )
        multi_df.columns = pd.MultiIndex.from_tuples(multi_df.columns)
        mock_yf.return_value = multi_df

        updated, failed = quotes.update_quotes(session, timeout=5.0)
        assert updated == 1
        assert failed == ["WEGE3"]

        petr = session.get(Asset, id_petr)
        wege = session.get(Asset, id_wege)
        assert petr is not None and petr.current_price == 41.25
        assert wege is not None and wege.current_price == 48.0
        assert wege.price_updated_at is not None
        assert wege.price_updated_at.year == 2025
    assert not df_yf.empty


def test_update_quotes_rejeita_precos_zerados_ou_negativos() -> None:
    """Preços <= 0 ou não finitos nunca sobrescrevem cotações válidas existentes."""
    id_petr, id_wege = _seed_assets()
    payload = orjson.dumps(
        {
            "results": [
                {"symbol": "PETR4", "regularMarketPrice": 0.0},
                {"symbol": "WEGE3", "regularMarketPrice": -10.5},
            ]
        }
    )
    mock_resp = MagicMock()
    mock_resp.read.return_value = payload
    mock_resp.__enter__.return_value = mock_resp

    with (
        patch("app.services.quotes.urlopen", return_value=mock_resp),
        patch("yfinance.download", side_effect=RuntimeError("indisponível")),
        Session(engine) as session,
    ):
        updated, failed = quotes.update_quotes(session, timeout=5.0)
        assert updated == 0
        assert failed == ["PETR4", "WEGE3"]
        petr = session.get(Asset, id_petr)
        wege = session.get(Asset, id_wege)
        assert petr is not None and petr.current_price == 35.0
        assert wege is not None and wege.current_price == 48.0
