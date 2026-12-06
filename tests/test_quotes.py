"""Testes unitários da integração resiliente com a B3 (brapi.dev + yfinance)."""

import math
from datetime import UTC, datetime
from unittest.mock import patch

import httpx
import orjson
import pandas as pd
import pytest
from sqlmodel import Session

from app.database.models import Asset, AssetClass
from app.database.session import engine
from app.services import quotes


def _seed_assets() -> tuple[int, int, int]:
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
        a_zero = Asset(
            ticker="MGLU3",
            asset_class_id=cls_rv.id,
            segment="Varejo",
            quantity=0.0,
            current_price=12.0,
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
        session.add(a_zero)
        session.add(a3)
        session.commit()
        session.refresh(a1)
        session.refresh(a2)
        session.refresh(a_zero)
        assert a1.id is not None and a2.id is not None and a_zero.id is not None
        return a1.id, a2.id, a_zero.id


def test_update_quotes_sem_brapi_token_vai_direto_ao_yfinance() -> None:
    """Sem BRAPI_TOKEN, pula brapi.dev e consulta apenas ativos ativos no yfinance."""
    id_petr, id_wege, id_zero = _seed_assets()
    brapi_calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal brapi_calls
        brapi_calls += 1
        return httpx.Response(401)

    multi_df = pd.DataFrame(
        {
            ("Close", "PETR4.SA"): [41.25],
            ("Close", "WEGE3.SA"): [53.80],
        },
        index=[pd.Timestamp("2026-12-05")],
    )
    multi_df.columns = pd.MultiIndex.from_tuples(multi_df.columns)

    with (
        patch("app.core.config.BRAPI_TOKEN", ""),
        patch("yfinance.download", return_value=multi_df) as mock_yf,
        Session(engine) as session,
    ):
        updated, failed = quotes.update_quotes(
            session,
            timeout=5.0,
            brapi_transport=httpx.MockTransport(handler),
        )
        assert brapi_calls == 0
        mock_yf.assert_called_once()
        # Confirma que MGLU3 (quantity == 0) e CDB (divisible) não foram consultados
        assert mock_yf.call_args.args[0] == ["PETR4.SA", "WEGE3.SA"]
        assert updated == 2
        assert failed == []

        petr = session.get(Asset, id_petr)
        wege = session.get(Asset, id_wege)
        zeroed = session.get(Asset, id_zero)
        assert petr is not None and petr.current_price == 41.25
        assert wege is not None and wege.current_price == 53.80
        assert zeroed is not None and zeroed.current_price == 12.0
        assert zeroed.price_updated_at is not None
        assert zeroed.price_updated_at.year == 2025


def test_update_quotes_brapi_primario_sucesso_com_token() -> None:
    """Com BRAPI_TOKEN, atualiza via httpx.Client e ignora RF e RV zerados."""
    id_petr, id_wege, id_zero = _seed_assets()
    seen_urls: list[str] = []
    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        seen_auth.append(request.headers.get("Authorization"))
        return httpx.Response(
            200,
            content=orjson.dumps(
                {
                    "results": [
                        {"symbol": "PETR4", "regularMarketPrice": 39.42},
                        {"symbol": "WEGE3", "regularMarketPrice": 52.10},
                    ]
                }
            ),
        )

    with (
        patch("app.core.config.BRAPI_TOKEN", "tok-brapi-123"),
        patch("yfinance.download") as mock_yf,
        Session(engine) as session,
    ):
        updated, failed = quotes.update_quotes(
            session,
            timeout=5.0,
            brapi_transport=httpx.MockTransport(handler),
        )
        assert updated == 2
        assert failed == []
        mock_yf.assert_not_called()
        assert len(seen_urls) == 1
        assert "MGLU3" not in seen_urls[0]
        assert seen_auth == ["Bearer tok-brapi-123"]

        petr = session.get(Asset, id_petr)
        wege = session.get(Asset, id_wege)
        zeroed = session.get(Asset, id_zero)
        assert petr is not None and petr.current_price == 39.42
        assert wege is not None and wege.current_price == 52.10
        assert zeroed is not None and zeroed.current_price == 12.0


@pytest.mark.parametrize("status_code", [401, 403, 429])
def test_fetch_brapi_quotes_fail_fast_em_erros_de_auth_e_quota(
    status_code: int,
) -> None:
    """HTTP 401/403/429 interrompe imediatamente sem disparar lotes seguintes."""
    tickers = [f"TEST{i:02d}" for i in range(1, 26)]  # 2 lotes (20 + 5)
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status_code)

    with patch("app.core.config.BRAPI_TOKEN", "tok-expirado"):
        prices = quotes._fetch_brapi_quotes(
            tickers,
            timeout=5.0,
            transport=httpx.MockTransport(handler),
        )

    assert prices == {}
    assert calls == 1


def test_update_quotes_fallback_yfinance_e_preserva_preco_em_falha() -> None:
    """Recorre ao yfinance quando brapi falha e preserva preços anteriores em falha."""
    id_petr, id_wege, _ = _seed_assets()

    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timeout")

    multi_df = pd.DataFrame(
        {
            ("Close", "PETR4.SA"): [41.25],
            ("Close", "WEGE3.SA"): [math.nan],
        },
        index=[pd.Timestamp("2026-11-28")],
    )
    multi_df.columns = pd.MultiIndex.from_tuples(multi_df.columns)

    with (
        patch("app.core.config.BRAPI_TOKEN", "tok-brapi-123"),
        patch("yfinance.download", return_value=multi_df),
        Session(engine) as session,
    ):
        updated, failed = quotes.update_quotes(
            session,
            timeout=5.0,
            brapi_transport=httpx.MockTransport(handler),
        )
        assert updated == 1
        assert failed == ["WEGE3"]

        petr = session.get(Asset, id_petr)
        wege = session.get(Asset, id_wege)
        assert petr is not None and petr.current_price == 41.25
        assert wege is not None and wege.current_price == 48.0
        assert wege.price_updated_at is not None
        assert wege.price_updated_at.year == 2025


def test_update_quotes_rejeita_precos_zerados_ou_negativos() -> None:
    """Preços <= 0 ou não finitos nunca sobrescrevem cotações válidas existentes."""
    id_petr, id_wege, _ = _seed_assets()

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=orjson.dumps(
                {
                    "results": [
                        {"symbol": "PETR4", "regularMarketPrice": 0.0},
                        {"symbol": "WEGE3", "regularMarketPrice": -10.5},
                    ]
                }
            ),
        )

    with (
        patch("app.core.config.BRAPI_TOKEN", "tok-brapi-123"),
        patch("yfinance.download", side_effect=RuntimeError("indisponível")),
        Session(engine) as session,
    ):
        updated, failed = quotes.update_quotes(
            session,
            timeout=5.0,
            brapi_transport=httpx.MockTransport(handler),
        )
        assert updated == 0
        assert failed == ["PETR4", "WEGE3"]
        petr = session.get(Asset, id_petr)
        wege = session.get(Asset, id_wege)
        assert petr is not None and petr.current_price == 35.0
        assert wege is not None and wege.current_price == 48.0
