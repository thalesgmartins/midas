"""External network boundary mocks for opaque-box E2E tests."""

import contextlib
import io
import json
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.message import Message
from types import TracebackType
from unittest.mock import patch

import httpx
import pandas as pd
import yfinance as yf

_PASSTHROUGH_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testserver"})

_DEFAULT_CATALOG: list[dict[str, object]] = [
    {
        "stock": "BBAS3",
        "type": "stock",
        "volume": 25_000_000,
        "close": 28.50,
        "sector": "Finance",
    },
    {
        "stock": "TAEE11",
        "type": "stock",
        "volume": 3_000_000,
        "close": 35.10,
        "sector": "Utilities",
    },
    {
        "stock": "HGLG11",
        "type": "fund",
        "volume": 80_000,
        "close": 158.00,
        "sector": None,
    },
]

_DEFAULT_FII_CNPJ_TO_TICKER: dict[str, str] = {
    "37295919000160": "GARE11",
    "11728688000147": "HGLG11",
    "97521225000125": "MXRF11",
    "26614291000100": "GGRC11",
    "09552812000114": "BTCI11",
    "28757546000100": "XPML11",
    "36771692000119": "VGHF11",
    "17156502000109": "PORD11",
    "16706958000132": "KNCR11",
    "11839593000109": "BTLG11",
    "30629603000118": "LVBI11",
    "17554274000125": "VISC11",
    "29641226000153": "HGRU11",
    "35652102000176": "PVBI11",
    "24960430000113": "KNIP11",
    "18979895000113": "CPTS11",
}


@dataclass(frozen=True)
class RecordedRequest:
    """Captured external request metadata for test assertions."""

    transport: str
    method: str
    url: str
    headers: dict[str, str]
    body: bytes


@dataclass(frozen=True)
class MockResponseData:
    """Normalized HTTP response returned by external boundary mocks."""

    status: int = 200
    body: bytes = b"{}"
    headers: dict[str, str] = field(default_factory=dict)


class _FakeUrllibResponse:
    """Context-managed response mimicking ``http.client.HTTPResponse``."""

    def __init__(self, payload: MockResponseData) -> None:
        self._body = payload.body
        self.status = payload.status
        self.headers = dict(payload.headers)

    def __enter__(self) -> "_FakeUrllibResponse":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        return None

    def read(self) -> bytes:
        """Return raw response bytes.

        Returns:
            Response payload bytes.
        """
        return self._body

    def getcode(self) -> int:
        """Return HTTP status code.

        Returns:
            Integer HTTP status code.
        """
        return self.status


class _FakeTicker:
    """Stub replacing ``yfinance.Ticker`` for fundamentals and dividends."""

    def __init__(
        self,
        info: dict[str, float | str | None],
        dividends: pd.Series,
        failure_mode: str | None = None,
    ) -> None:
        self._info = info
        self._dividends = dividends
        self._failure_mode = failure_mode

    def _raise_if_failed(self) -> None:
        if self._failure_mode == "timeout":
            raise TimeoutError("Simulated yfinance Ticker timeout")
        if self._failure_mode == "network_error":
            raise OSError("Simulated yfinance Ticker network error")
        if self._failure_mode == "http_500":
            raise RuntimeError("Simulated yfinance Ticker HTTP 500")

    @property
    def info(self) -> dict[str, float | str | None]:
        """Return mocked Yahoo Finance summary metrics.

        Returns:
            Dictionary of fundamental indicator values.
        """
        self._raise_if_failed()
        if self._failure_mode == "empty":
            return {}
        if self._failure_mode == "corrupt":
            return {"currentPrice": "bad-float"}
        return dict(self._info)

    @property
    def dividends(self) -> pd.Series:
        """Return mocked dividend payment time series.

        Returns:
            Pandas ``Series`` indexed by UTC ``DatetimeIndex``.
        """
        self._raise_if_failed()
        if self._failure_mode in ("empty", "corrupt"):
            return pd.Series(dtype=float)
        return self._dividends


def _normalize_ticker(ticker: str) -> str:
    cleaned = ticker.strip().upper()
    if cleaned.endswith(".SA"):
        return cleaned[:-3]
    return cleaned


def _normalize_yfinance_symbols(tickers: object) -> list[str]:
    if isinstance(tickers, str):
        tokens = tickers.replace(",", " ").split()
        return [tok.strip() for tok in tokens if tok.strip()]
    if isinstance(tickers, Iterable):
        return [str(tok).strip() for tok in tickers if str(tok).strip()]
    return [str(tickers).strip()]


def _build_default_cvm_csv() -> str:
    today_str = date.today().isoformat()
    header = (
        "CNPJ_Companhia;Nome_Companhia;Data_Referencia;Categoria;"
        "Tipo;Especie;Assunto;Data_Entrega;Link_Download;Protocolo_Entrega"
    )
    row = (
        f"00.000.000/0001-91;BANCO DO BRASIL S.A.;{today_str};"
        "Fato Relevante;Fato Relevante;;Distribuicao de proventos;"
        f"{today_str};https://dados.cvm.gov.br/doc/bbas3-fr-1;"
        "CVM-PROTO-001"
    )
    return f"{header}\n{row}\n"


def _pack_cvm_zip(csv_text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("ipe_cia_aberta.csv", csv_text.encode("latin-1", errors="replace"))
    return buf.getvalue()


class MockExternalBoundary:
    """Context manager isolating all external HTTP and Yahoo Finance boundaries."""

    def __init__(self) -> None:
        self._stack = contextlib.ExitStack()
        self._lock = threading.Lock()
        self._orig_urlopen: object | None = None
        self._urlopen_wrapper: object | None = None
        self.recorded_requests: list[RecordedRequest] = []
        self._quotes: dict[str, float] = {}
        self._failures: dict[str, str] = {}
        self._brapi_catalog: list[dict[str, object]] = list(_DEFAULT_CATALOG)
        self._fundamentals: dict[str, dict[str, float | str | None]] = {}
        self._dividends: dict[str, list[tuple[datetime, float]]] = {}
        self._price_history: dict[str, list[tuple[date, float]]] = {}
        self._cvm_csv: str = _build_default_cvm_csv()
        self._fnet_events: dict[str, list[dict[str, object]]] = {}
        self._oauth_user: dict[str, object] = {
            "email": "investidor@example.com",
            "name": "Investidor Teste",
            "verified": True,
            "picture": "",
        }
        self._ai_summary: tuple[str, str] = (
            "positivo",
            "Impacto construtivo para geracao de caixa no longo prazo.",
        )

    def set_quote(self, ticker: str, price: float) -> None:
        """Configure mock market price for a ticker across quote providers.

        Args:
            ticker: B3 ticker symbol with or without ``.SA``.
            price: Quoted unit price in BRL.
        """
        self._quotes[_normalize_ticker(ticker)] = price

    def fail_provider(self, provider: str, mode: str = "http_500") -> None:
        """Inject a failure mode for an external provider.

        Args:
            provider: Provider identifier (e.g. ``"brapi"``, ``"yfinance"``,
                ``"cvm"``, ``"fnet"``, ``"oauth"``, ``"gemini"``, ``"telegram"``).
            mode: Failure mode (``"timeout"``, ``"http_500"``, ``"zero_price"``,
                ``"nan_price"``, ``"corrupt"``, ``"empty"``, ``"network_error"``).
        """
        self._failures[provider.strip().lower()] = mode.strip().lower()

    def clear_failures(self) -> None:
        """Reset all configured provider failure modes."""
        self._failures.clear()

    def set_brapi_catalog(self, items: list[dict[str, object]]) -> None:
        """Override the mocked ``brapi.dev/api/quote/list`` payload items.

        Args:
            items: List of brapi stock/fund dictionaries.
        """
        self._brapi_catalog = list(items)

    def set_fundamentals(
        self,
        ticker: str,
        info: dict[str, float | str | None],
        dividends: list[tuple[datetime, float]] | None = None,
    ) -> None:
        """Configure mocked ``yfinance.Ticker`` info and dividend series.

        Args:
            ticker: B3 ticker symbol.
            info: Dictionary of Yahoo Finance summary keys.
            dividends: Optional list of ``(timestamp, amount)`` dividend events.
        """
        norm = _normalize_ticker(ticker)
        self._fundamentals[norm] = dict(info)
        if dividends is not None:
            self._dividends[norm] = list(dividends)

    def set_price_history(
        self,
        series_by_symbol: dict[str, list[tuple[date, float]]],
    ) -> None:
        """Override mocked historical daily closes by Yahoo symbol.

        Args:
            series_by_symbol: Mapping from symbol (e.g. ``"TAEE11.SA"`` or
                ``"^BVSP"``) to ``(date, close)`` pairs.
        """
        self._price_history = {}
        for sym, pts in series_by_symbol.items():
            self._price_history[sym] = list(pts)

    def set_cvm_events(self, csv_text: str) -> None:
        """Override the semicolon-delimited CSV packed into the CVM IPE ZIP.

        Args:
            csv_text: CSV text using CVM IPE semicolon-separated headers.
        """
        self._cvm_csv = csv_text

    def set_fnet_events(
        self,
        cnpj_or_ticker: str,
        rows: list[dict[str, object]],
    ) -> None:
        """Override mocked B3 Fundos.NET rows for a FII CNPJ or ticker.

        Args:
            cnpj_or_ticker: FII 14-digit CNPJ or B3 ticker.
            rows: List of Fundos.NET document row dictionaries.
        """
        self._fnet_events[cnpj_or_ticker.strip().upper()] = list(rows)

    def set_oauth_user(
        self,
        email: str,
        name: str = "Investidor",
        verified: bool = True,
        picture: str = "",
    ) -> None:
        """Configure the profile returned by mocked Google OAuth endpoints.

        Args:
            email: User email returned by ``userinfo``.
            name: User display name.
            verified: ``email_verified`` flag.
            picture: Optional avatar URL.
        """
        self._oauth_user = {
            "email": email,
            "name": name,
            "verified": verified,
            "picture": picture,
        }

    def set_ai_summary(self, sentiment: str, summary: str) -> None:
        """Configure sentiment and summary returned by mocked Gemini API.

        Args:
            sentiment: Expected sentiment label.
            summary: Summary text.
        """
        self._ai_summary = (sentiment, summary)

    def _record(self, req: RecordedRequest) -> None:
        with self._lock:
            self.recorded_requests.append(req)

    def _failure_for(self, *keys: str) -> str | None:
        for key in keys:
            if key in self._failures:
                return self._failures[key]
        return None

    def _resolve_brapi_quote_body(self, path: str, mode: str | None) -> bytes:
        if mode == "empty":
            return json.dumps({"results": []}).encode("utf-8")
        if mode == "corrupt":
            return b"{invalid-brapi-json"
        raw_tickers = path.removeprefix("/api/quote/").strip("/")
        tickers = [_normalize_ticker(t) for t in raw_tickers.split(",") if t.strip()]
        results: list[dict[str, object]] = []
        for sym in tickers:
            price: object = self._quotes.get(sym, 30.0)
            if mode == "zero_price":
                price = 0.0
            elif mode == "nan_price":
                price = "NaN"
            results.append(
                {
                    "symbol": sym,
                    "regularMarketPrice": price,
                    "shortName": sym,
                    "currency": "BRL",
                }
            )
        return json.dumps({"results": results}).encode("utf-8")

    def _resolve_brapi(self, parsed: urllib.parse.SplitResult) -> MockResponseData:
        if parsed.path.rstrip("/") == "/api/quote/list":
            mode = self._failure_for("brapi_catalog", "brapi")
            if mode == "http_500":
                return MockResponseData(500, b'{"error": true}')
            if mode == "corrupt":
                return MockResponseData(200, b"{corrupt-catalog")
            if mode == "empty":
                return MockResponseData(200, b'{"stocks": []}')
            body = json.dumps({"stocks": self._brapi_catalog}).encode("utf-8")
            return MockResponseData(200, body, {"Content-Type": "application/json"})

        if parsed.path.startswith("/api/quote/"):
            mode = self._failure_for("brapi_quotes", "brapi")
            if mode == "http_500":
                return MockResponseData(500, b'{"error": true}')
            body = self._resolve_brapi_quote_body(parsed.path, mode)
            return MockResponseData(200, body, {"Content-Type": "application/json"})

        raise RuntimeError(f"Unmocked brapi.dev endpoint: {parsed.path}")

    def _resolve_fnet(self, parsed: urllib.parse.SplitResult) -> MockResponseData:
        mode = self._failure_for("fnet")
        if mode == "http_500":
            return MockResponseData(500, b'{"error": true}')
        if mode == "corrupt":
            return MockResponseData(200, b"{corrupt-fnet")
        if mode == "empty":
            return MockResponseData(200, b'{"data": []}')

        params = urllib.parse.parse_qs(parsed.query)
        cnpj = (params.get("cnpjFundo") or [""])[0].strip().upper()
        ticker = _DEFAULT_FII_CNPJ_TO_TICKER.get(cnpj, "")
        rows = self._fnet_events.get(cnpj)
        if rows is None and ticker:
            rows = self._fnet_events.get(ticker)
        if rows is None:
            today_br = date.today().strftime("%d/%m/%Y")
            label = ticker or "FII"
            rows = [
                {
                    "id": 9001,
                    "descricaoFundo": f"FII {label}",
                    "categoriaDocumento": "Relatório Gerencial",
                    "tipoDocumento": "Relatório Gerencial",
                    "assunto": f"Relatorio mensal {label}",
                    "dataEntrega": f"{today_br} 18:00:00",
                }
            ]
        body = json.dumps({"data": rows}).encode("utf-8")
        return MockResponseData(200, body, {"Content-Type": "application/json"})

    def _resolve_cvm(self) -> MockResponseData:
        mode = self._failure_for("cvm")
        if mode == "http_500":
            return MockResponseData(500, b"Internal Server Error")
        if mode == "corrupt":
            return MockResponseData(200, b"not-a-valid-zip")
        if mode == "empty":
            header = (
                "CNPJ_Companhia;Nome_Companhia;Data_Referencia;Categoria;"
                "Tipo;Especie;Assunto;Data_Entrega;Link_Download;Protocolo_Entrega\n"
            )
            return MockResponseData(200, _pack_cvm_zip(header))
        return MockResponseData(200, _pack_cvm_zip(self._cvm_csv))

    def _resolve_oauth(self, parsed: urllib.parse.SplitResult) -> MockResponseData:
        mode = self._failure_for("oauth")
        if mode == "http_500":
            return MockResponseData(500, b'{"error": "server_error"}')
        if mode == "corrupt":
            return MockResponseData(200, b"{corrupt-oauth")
        if mode == "empty":
            return MockResponseData(200, b"{}")
        if parsed.netloc == "oauth2.googleapis.com":
            body = json.dumps(
                {
                    "access_token": "mock-e2e-oauth-token",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                }
            ).encode("utf-8")
            return MockResponseData(200, body, {"Content-Type": "application/json"})
        body = json.dumps(
            {
                "email": self._oauth_user["email"],
                "email_verified": self._oauth_user["verified"],
                "name": self._oauth_user["name"],
                "picture": self._oauth_user["picture"],
            }
        ).encode("utf-8")
        return MockResponseData(200, body, {"Content-Type": "application/json"})

    def _resolve_gemini(self) -> MockResponseData:
        mode = self._failure_for("gemini")
        if mode == "http_500":
            return MockResponseData(500, b'{"error": "gemini_down"}')
        if mode == "corrupt":
            return MockResponseData(200, b"{corrupt-gemini")
        if mode == "empty":
            return MockResponseData(200, b'{"candidates": []}')
        sentiment, summary = self._ai_summary
        inner = json.dumps({"sentiment": sentiment, "summary": summary})
        payload = {"candidates": [{"content": {"parts": [{"text": inner}]}}]}
        body = json.dumps(payload).encode("utf-8")
        return MockResponseData(200, body, {"Content-Type": "application/json"})

    def _resolve_telegram(self) -> MockResponseData:
        mode = self._failure_for("telegram")
        if mode == "http_500":
            return MockResponseData(500, b'{"ok": false}')
        if mode == "corrupt":
            return MockResponseData(200, b"{corrupt-telegram")
        if mode == "empty":
            return MockResponseData(200, b"{}")
        return MockResponseData(200, b'{"ok": true, "result": {"message_id": 1}}')

    def _provider_for_host(self, host: str, path: str) -> tuple[str, ...]:
        if host == "brapi.dev":
            if path.rstrip("/") == "/api/quote/list":
                return ("brapi_catalog", "brapi")
            return ("brapi_quotes", "brapi")
        if host == "dados.cvm.gov.br":
            return ("cvm",)
        if host == "fnet.bmfbovespa.com.br":
            return ("fnet",)
        if host in ("oauth2.googleapis.com", "openidconnect.googleapis.com"):
            return ("oauth",)
        if host == "generativelanguage.googleapis.com":
            return ("gemini",)
        if host == "api.telegram.org":
            return ("telegram",)
        return ()

    def _dispatch_http(self, req: RecordedRequest) -> MockResponseData:
        self._record(req)
        parsed = urllib.parse.urlsplit(req.url)
        host = (parsed.hostname or "").lower()
        provider_keys = self._provider_for_host(host, parsed.path)
        if not provider_keys:
            msg = f"Unmocked external URL blocked by MockExternalBoundary: {req.url}"
            raise RuntimeError(msg)
        mode = self._failure_for(*provider_keys)
        if mode == "timeout":
            raise TimeoutError(f"Simulated timeout for {host}")
        if mode == "network_error":
            raise urllib.error.URLError(f"Simulated network error for {host}")
        if host == "brapi.dev":
            return self._resolve_brapi(parsed)
        if host == "dados.cvm.gov.br":
            return self._resolve_cvm()
        if host == "fnet.bmfbovespa.com.br":
            return self._resolve_fnet(parsed)
        if host in ("oauth2.googleapis.com", "openidconnect.googleapis.com"):
            return self._resolve_oauth(parsed)
        if host == "generativelanguage.googleapis.com":
            return self._resolve_gemini()
        return self._resolve_telegram()

    def _mock_urlopen(
        self,
        url: object,
        *args: object,
        **kwargs: object,
    ) -> _FakeUrllibResponse:
        del args, kwargs
        if isinstance(url, urllib.request.Request):
            full_url = url.full_url
            method = url.get_method()
            headers = {k: v for k, v in url.header_items()}
            raw_data = url.data
            body = raw_data if isinstance(raw_data, bytes) else b""
        else:
            full_url = str(url)
            method = "GET"
            headers = {}
            body = b""

        resp = self._dispatch_http(
            RecordedRequest(
                transport="urllib",
                method=method,
                url=full_url,
                headers=headers,
                body=body,
            )
        )
        if resp.status >= 400:
            hdrs = Message()
            for k, v in resp.headers.items():
                hdrs[k] = v
            raise urllib.error.HTTPError(
                full_url,
                resp.status,
                f"HTTP {resp.status}",
                hdrs,
                io.BytesIO(resp.body),
            )
        return _FakeUrllibResponse(resp)

    def _build_symbol_series(
        self, symbol: str, points: int, mode: str | None
    ) -> list[tuple[date, float]]:
        if symbol in self._price_history:
            return self._price_history[symbol]
        norm = _normalize_ticker(symbol)
        base_price = 120_000.0 if symbol == "^BVSP" else self._quotes.get(norm, 30.0)
        today = date.today()
        series: list[tuple[date, float]] = []
        for idx in range(points):
            day = today - timedelta(days=points - idx)
            if mode in ("corrupt", "nan_price"):
                val = float("nan")
            elif mode == "zero_price":
                val = 0.0
            elif idx == points - 1:
                val = base_price
            else:
                drift = (idx - (points - 1)) * 0.002
                val = round(max(0.01, base_price * (1.0 + drift)), 4)
            series.append((day, val))
        return series

    def _mock_yf_download(
        self,
        tickers: object,
        *args: object,
        **kwargs: object,
    ) -> pd.DataFrame:
        del args
        symbols = _normalize_yfinance_symbols(tickers)
        self._record(
            RecordedRequest(
                transport="yfinance",
                method="download",
                url=",".join(symbols),
                headers={},
                body=b"",
            )
        )
        mode = self._failure_for("yfinance")
        if mode == "timeout":
            raise TimeoutError("Simulated yfinance download timeout")
        if mode == "network_error":
            raise OSError("Simulated yfinance download network error")
        if mode == "http_500":
            raise RuntimeError("Simulated yfinance download HTTP 500")
        if mode == "empty" or not symbols:
            return pd.DataFrame()

        period = str(kwargs.get("period", "5d"))
        num_points = 5 if period == "5d" else 60
        series_map: dict[str, dict[pd.Timestamp, float]] = {}
        all_dates: set[pd.Timestamp] = set()
        for sym in symbols:
            pts = self._build_symbol_series(sym, num_points, mode)
            col_map = {pd.Timestamp(dt): val for dt, val in pts}
            series_map[sym] = col_map
            all_dates.update(col_map)

        ordered_dates = pd.DatetimeIndex(sorted(all_dates))
        columns = pd.MultiIndex.from_product(
            [["Close"], symbols],
            names=["Price", "Ticker"],
        )
        nan = float("nan")
        data = {
            ("Close", sym): [series_map[sym].get(ts, nan) for ts in ordered_dates]
            for sym in symbols
        }
        return pd.DataFrame(data, index=ordered_dates, columns=columns)

    def _mock_yf_ticker(self, symbol: str) -> _FakeTicker:
        self._record(
            RecordedRequest(
                transport="yfinance",
                method="Ticker",
                url=symbol,
                headers={},
                body=b"",
            )
        )
        norm = _normalize_ticker(symbol)
        mode = self._failure_for("yfinance")
        price = self._quotes.get(norm, 35.0)
        if mode == "zero_price":
            price = 0.0
        elif mode == "nan_price":
            price = float("nan")

        default_info: dict[str, float | str | None] = {
            "currentPrice": price,
            "regularMarketPrice": price,
            "fiftyTwoWeekHigh": max(price * 1.15, 1.0) if price == price else 40.0,
            "trailingEps": 4.0,
            "bookValue": 25.0,
            "trailingPE": 8.75,
            "priceToBook": 1.4,
            "returnOnEquity": 0.18,
            "payoutRatio": 0.55,
            "profitMargins": 0.22,
            "debtToEquity": 45.0,
        }
        info = self._fundamentals.get(norm, default_info)

        raw_divs = self._dividends.get(norm)
        if raw_divs is None:
            now = datetime.now(UTC)
            raw_divs = [
                (now - timedelta(days=90), 1.05),
                (now - timedelta(days=270), 1.10),
                (now - timedelta(days=450), 1.00),
            ]
        if raw_divs:
            idx = pd.DatetimeIndex([dt for dt, _ in raw_divs])
            if idx.tz is None:
                idx = idx.tz_localize("UTC")
            div_series = pd.Series([amt for _, amt in raw_divs], index=idx)
        else:
            div_series = pd.Series(dtype=float)

        return _FakeTicker(info=info, dividends=div_series, failure_mode=mode)

    def _record_from_httpx(self, request: httpx.Request) -> RecordedRequest:
        headers = {k: v for k, v in request.headers.items()}
        return RecordedRequest(
            transport="httpx",
            method=request.method,
            url=str(request.url),
            headers=headers,
            body=bytes(request.content),
        )

    def _handle_httpx_mock(self, request: httpx.Request) -> httpx.Response:
        rec = self._record_from_httpx(request)
        try:
            resp = self._dispatch_http(rec)
        except TimeoutError as exc:
            raise httpx.ReadTimeout(str(exc), request=request) from exc
        except urllib.error.URLError as exc:
            raise httpx.ConnectError(str(exc), request=request) from exc
        return httpx.Response(
            status_code=resp.status,
            content=resp.body,
            headers=resp.headers,
            request=request,
        )

    def __enter__(self) -> "MockExternalBoundary":
        self._orig_urlopen = urllib.request.urlopen
        self._urlopen_wrapper = self._stack.enter_context(
            patch.object(urllib.request, "urlopen", side_effect=self._mock_urlopen)
        )
        for mod_name, mod in list(sys.modules.items()):
            has_urlopen = mod is not None and "urlopen" in vars(mod)
            if mod_name.startswith("app.") and has_urlopen:
                self._stack.enter_context(
                    patch.object(mod, "urlopen", side_effect=self._mock_urlopen)
                )

        self._stack.enter_context(
            patch.object(
                yf,
                "download",
                side_effect=self._mock_yf_download,
            )
        )
        self._stack.enter_context(
            patch.object(
                yf,
                "Ticker",
                side_effect=self._mock_yf_ticker,
            )
        )

        orig_sync_send = httpx.Client.send
        orig_async_send = httpx.AsyncClient.send
        boundary = self

        def _sync_send(
            client_self: httpx.Client,
            request: httpx.Request,
            *args: object,
            **kwargs: object,
        ) -> httpx.Response:
            host = (request.url.host or "").lower()
            if host in _PASSTHROUGH_HOSTS:
                return orig_sync_send(
                    client_self,
                    request,
                    *args,
                    **kwargs,  # type: ignore[arg-type]
                )
            return boundary._handle_httpx_mock(request)

        async def _async_send(
            client_self: httpx.AsyncClient,
            request: httpx.Request,
            *args: object,
            **kwargs: object,
        ) -> httpx.Response:
            host = (request.url.host or "").lower()
            if host in _PASSTHROUGH_HOSTS:
                return await orig_async_send(
                    client_self,
                    request,
                    *args,
                    **kwargs,  # type: ignore[arg-type]
                )
            return boundary._handle_httpx_mock(request)

        self._stack.enter_context(patch.object(httpx.Client, "send", _sync_send))
        self._stack.enter_context(patch.object(httpx.AsyncClient, "send", _async_send))
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        try:
            self._stack.__exit__(exc_type, exc_val, exc_tb)
        finally:
            if self._urlopen_wrapper is not None and self._orig_urlopen is not None:
                for mod_name, mod in list(sys.modules.items()):
                    if mod is None or not mod_name.startswith("app."):
                        continue
                    if vars(mod).get("urlopen") is self._urlopen_wrapper:
                        vars(mod)["urlopen"] = self._orig_urlopen
            self._urlopen_wrapper = None
            self._orig_urlopen = None
