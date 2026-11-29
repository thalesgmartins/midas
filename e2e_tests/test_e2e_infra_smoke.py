"""Smoke tests verifying E2E harness isolation, mocks, and UI inspection."""

import asyncio
import json
import socket
import sys
import threading
import types
import urllib.error
import urllib.request
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.core import auth, config
from app.database.models import (
    Asset,
    AssetClass,
    AssetFundamentals,
    MarketEvent,
    PricePoint,
    WatchlistAsset,
)
from app.services import analytics, b3_catalog, events, fundamentals, jobs, quotes

from .mocks import MockExternalBoundary
from .ui_harness import (
    LocatorLike,
    PageLike,
    inspect_html_document,
    inspect_rendered_page,
    is_chromium_available,
    select_dropdown_option,
)

_ALL_PAGE_ROUTES: tuple[str, ...] = (
    "/",
    "/estatisticas",
    "/valuation",
    "/screener",
    "/risco",
    "/eventos",
    "/aporte",
    "/metas",
    "/importar",
    "/login",
)

_ALL_STATIC_ASSETS: tuple[str, ...] = (
    "/static/css/tailwind.min.css",
    "/static/css/materialdesignicons.min.css",
    "/static/css/input.css",
    "/static/images/favicon.svg",
    "/static/js/htmx.min.js",
)


def _seed_asset(
    db_session: Session,
    asset_class: AssetClass,
    ticker: str,
    price: float,
    segment: str = "Energia",
) -> Asset:
    assert asset_class.id is not None
    asset = Asset(
        ticker=ticker,
        asset_class_id=asset_class.id,
        quantity=10.0,
        avg_price=price * 0.95,
        current_price=price,
        weight=10.0,
        segment=segment,
        divisible=False,
    )
    db_session.add(asset)
    db_session.commit()
    db_session.refresh(asset)
    return asset


def test_network_guard_blocks_external_and_allows_loopback(
    http_client: httpx.Client,
    client: TestClient,
) -> None:
    """Verify external DNS/sockets fail fast while loopback requests succeed."""
    with pytest.raises(RuntimeError, match="External DNS lookup blocked"):
        socket.getaddrinfo("example.com", 80)

    with (
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock,
        pytest.raises(RuntimeError, match="External network connection blocked"),
    ):
        sock.connect(("93.184.216.34", 80))

    live_resp = http_client.get("/")
    assert live_resp.status_code == 200
    tc_resp = client.get("/")
    assert tc_resp.status_code == 200


def test_live_server_serves_all_routes_and_static_assets(
    http_client: httpx.Client,
) -> None:
    """Verify live Uvicorn server serves all 10 routes and 5 static assets."""
    for route in _ALL_PAGE_ROUTES:
        resp = http_client.get(route)
        assert resp.status_code == 200, f"Route {route} returned {resp.status_code}"

    for asset_path in _ALL_STATIC_ASSETS:
        resp = http_client.get(asset_path)
        err = f"Asset {asset_path} returned {resp.status_code}"
        assert resp.status_code == 200, err


def test_db_and_job_isolation_write_and_trigger(
    client: TestClient,
    db_session: Session,
    external_mocks: MockExternalBoundary,
) -> None:
    """Seed portfolio data and trigger a background job to test teardown drain."""
    assert db_session.exec(select(Asset)).all() == []
    assert jobs.get_state("quotes").status == "idle"

    csv_path = Path(config.BASE_DIR) / "data" / "carteira_exemplo.csv"
    resp = client.post(
        "/importar",
        files={"arquivo": ("carteira_exemplo.csv", csv_path.read_bytes(), "text/csv")},
    )
    assert resp.status_code == 200
    assert len(db_session.exec(select(Asset)).all()) >= 5

    external_mocks.set_quote("TAEE11", 37.50)
    trigger_resp = client.post("/cotacoes/atualizar")
    assert trigger_resp.status_code == 200
    assert jobs.get_state("quotes").status in {"running", "done"}


def test_db_and_job_isolation_clean_after_previous_test(
    db_session: Session,
) -> None:
    """Verify DB tables, job registry, and job threads are clean on test entry."""
    assert db_session.exec(select(Asset)).all() == []
    assert jobs.get_state("quotes").status == "idle"
    threads = threading.enumerate()
    live_jobs = [t for t in threads if t.is_alive() and t.name.startswith("midas-job-")]
    assert live_jobs == []


def test_mocks_intercept_quotes_single_and_multi_ticker(
    db_session: Session,
    external_mocks: MockExternalBoundary,
) -> None:
    """Verify mocked yfinance.download supports single and multi-ticker shapes."""
    cls = AssetClass(name="Acoes", target_pct=100.0, band_pp=5.0)
    db_session.add(cls)
    db_session.commit()
    db_session.refresh(cls)

    taee = _seed_asset(db_session, cls, "TAEE11", 34.00)
    external_mocks.set_quote("TAEE11", 36.42)
    updated_one, failed_one = quotes.update_quotes(db_session)
    db_session.refresh(taee)
    assert updated_one == 1
    assert failed_one == []
    assert taee.current_price == 36.42
    assert taee.price_updated_at is not None

    petr = _seed_asset(db_session, cls, "PETR4", 38.00, segment="Petroleo")
    external_mocks.set_quote("PETR4", 41.15)
    updated_two, failed_two = quotes.update_quotes(db_session)
    db_session.refresh(taee)
    db_session.refresh(petr)
    assert updated_two == 2
    assert failed_two == []
    assert taee.current_price == 36.42
    assert petr.current_price == 41.15
    assert any(
        r.transport in ("urllib", "yfinance") for r in external_mocks.recorded_requests
    )


def test_mocks_intercept_analytics_and_fundamentals(
    db_session: Session,
    external_mocks: MockExternalBoundary,
) -> None:
    """Verify mocked yfinance history and Ticker fundamentals persistence."""
    cls = AssetClass(name="Acoes", target_pct=100.0, band_pp=5.0)
    db_session.add(cls)
    db_session.commit()
    db_session.refresh(cls)

    taee = _seed_asset(db_session, cls, "TAEE11", 35.00)
    external_mocks.set_fundamentals(
        "TAEE11",
        {
            "currentPrice": 35.50,
            "fiftyTwoWeekHigh": 40.00,
            "trailingEps": 4.20,
            "bookValue": 20.00,
            "trailingPE": 8.45,
            "priceToBook": 1.77,
            "returnOnEquity": 0.21,
            "payoutRatio": 0.75,
        },
        dividends=[
            (datetime(2025, 8, 15, tzinfo=UTC), 1.15),
            (datetime(2026, 2, 15, tzinfo=UTC), 1.25),
        ],
    )

    hist_count, hist_failed = analytics.update_price_history(db_session)
    assert hist_count == 1
    assert hist_failed == []
    pts = db_session.exec(select(PricePoint)).all()
    assert any(p.ticker == "TAEE11" for p in pts)
    assert any(p.ticker == "^BVSP" for p in pts)

    fund_count, fund_failed = fundamentals.update_fundamentals(db_session)
    assert fund_count == 1
    assert fund_failed == []
    fund = db_session.exec(
        select(AssetFundamentals).where(AssetFundamentals.asset_id == taee.id)
    ).first()
    assert fund is not None
    assert fund.lpa == 4.20
    assert fund.roe == 0.21


def test_mocks_intercept_urllib_catalog_events_and_oauth(
    db_session: Session,
    external_mocks: MockExternalBoundary,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify mocked urllib.request.urlopen intercepts catalog, events, and auth."""
    catalog = b3_catalog.fetch_b3_liquid_universe()
    assert len(catalog) >= 2
    assert any(item[0] == "BBAS3" for item in catalog)

    cls = AssetClass(name="Acoes", target_pct=100.0, band_pp=5.0)
    db_session.add(cls)
    db_session.commit()
    db_session.refresh(cls)
    _seed_asset(db_session, cls, "BBAS3", 28.50, segment="Bancos")
    _seed_asset(db_session, cls, "HGLG11", 158.00, segment="FII")

    created, notified = events.sync_cvm_events(db_session)
    assert created >= 2
    assert notified == 0
    saved_events = db_session.exec(select(MarketEvent)).all()
    assert {ev.ticker for ev in saved_events} >= {"BBAS3", "HGLG11"}

    monkeypatch.setattr(config, "ALLOWED_EMAILS", {"investidor@example.com"})
    external_mocks.set_oauth_user("investidor@example.com", name="Maria Silva")
    session_user = auth.exchange_google_code("valid-code")
    assert session_user is not None
    assert session_user.email == "investidor@example.com"
    assert session_user.name == "Maria Silva"

    quote_url = "https://brapi.dev/api/quote/PETR4?token=test-tok"
    with urllib.request.urlopen(quote_url) as resp:
        brapi_data = json.loads(resp.read().decode("utf-8"))
    assert brapi_data["results"][0]["symbol"] == "PETR4"


def test_mocks_intercept_httpx_and_failure_injection(
    http_client: httpx.Client,
    client: TestClient,
    db_session: Session,
    external_mocks: MockExternalBoundary,
) -> None:
    """Verify httpx interception, recorded_requests, and all failure modes."""
    assert http_client.get("/").status_code == 200
    assert client.get("/").status_code == 200

    external_mocks.set_quote("PETR4", 39.80)
    sync_resp = httpx.get(
        "https://brapi.dev/api/quote/PETR4",
        headers={"Authorization": "Bearer test-token"},
    )
    assert sync_resp.status_code == 200
    assert sync_resp.json()["results"][0]["regularMarketPrice"] == 39.80

    async def _fetch_async() -> httpx.Response:
        async with httpx.AsyncClient() as ac:
            return await ac.get("https://brapi.dev/api/quote/VALE3")

    async_resp = asyncio.run(_fetch_async())
    assert async_resp.status_code == 200
    assert async_resp.json()["results"][0]["symbol"] == "VALE3"

    reqs = external_mocks.recorded_requests
    httpx_urls = [r.url for r in reqs if r.transport == "httpx"]
    assert "https://brapi.dev/api/quote/PETR4" in httpx_urls
    assert "https://brapi.dev/api/quote/VALE3" in httpx_urls

    # Failure injection modes: timeout, network_error, http_500, zero_price,
    # nan_price, corrupt, empty
    external_mocks.fail_provider("brapi", "timeout")
    with pytest.raises(httpx.ReadTimeout):
        httpx.get("https://brapi.dev/api/quote/PETR4")
    with pytest.raises(TimeoutError):
        urllib.request.urlopen("https://brapi.dev/api/quote/PETR4")

    external_mocks.fail_provider("brapi", "network_error")
    with pytest.raises(httpx.ConnectError):
        httpx.get("https://brapi.dev/api/quote/PETR4")
    with pytest.raises(urllib.error.URLError):
        urllib.request.urlopen("https://brapi.dev/api/quote/PETR4")

    external_mocks.fail_provider("brapi", "http_500")
    assert httpx.get("https://brapi.dev/api/quote/PETR4").status_code == 500
    assert b3_catalog.fetch_b3_liquid_universe() == []

    external_mocks.fail_provider("brapi", "zero_price")
    zero_payload = httpx.get("https://brapi.dev/api/quote/PETR4").json()
    assert zero_payload["results"][0]["regularMarketPrice"] == 0.0

    external_mocks.fail_provider("brapi", "nan_price")
    nan_payload = httpx.get("https://brapi.dev/api/quote/PETR4").json()
    assert nan_payload["results"][0]["regularMarketPrice"] == "NaN"

    external_mocks.fail_provider("brapi", "corrupt")
    corrupt_resp = httpx.get("https://brapi.dev/api/quote/PETR4")
    assert corrupt_resp.status_code == 200
    with pytest.raises(ValueError):
        corrupt_resp.json()

    external_mocks.fail_provider("brapi", "empty")
    assert httpx.get("https://brapi.dev/api/quote/PETR4").json() == {"results": []}

    cls = AssetClass(name="Acoes", target_pct=100.0, band_pp=5.0)
    db_session.add(cls)
    db_session.commit()
    db_session.refresh(cls)
    _seed_asset(db_session, cls, "TAEE11", 34.00)

    external_mocks.clear_failures()
    external_mocks.fail_provider("brapi", "nan_price")
    external_mocks.fail_provider("yfinance", "nan_price")
    updated_nan, failed_nan = quotes.update_quotes(db_session)
    assert updated_nan == 0
    assert failed_nan == ["TAEE11"]

    external_mocks.fail_provider("yfinance", "empty")
    hist_cnt, hist_fail = analytics.update_price_history(db_session)
    assert hist_cnt == 0
    assert hist_fail == ["TAEE11"]


def test_ui_harness_inspects_pages_and_all_eight_dropdowns(
    client: TestClient,
    db_session: Session,
) -> None:
    """Verify UI harness inspects shared chrome and finds all 8 dropdowns."""
    csv_path = Path(config.BASE_DIR) / "data" / "carteira_exemplo.csv"
    import_resp = client.post(
        "/importar",
        files={"arquivo": ("carteira_exemplo.csv", csv_path.read_bytes(), "text/csv")},
    )
    assert import_resp.status_code == 200

    db_session.add(
        WatchlistAsset(
            ticker="WEGE3",
            class_name="Ações",
            segment="Indústria",
            in_watchlist=True,
        )
    )
    db_session.add(
        MarketEvent(
            protocol="CVM-SMOKE-1",
            ticker="TAEE11",
            company_name="TAESA S.A.",
            category="Fato Relevante",
            subject="Aviso de dividendos",
            published_at=date.today(),
            document_url="https://dados.cvm.gov.br/doc/smoke-1",
            created_at=datetime.now(UTC),
        )
    )
    db_session.commit()

    dash = inspect_html_document(client.get("/").text, "/")
    assert len(dash.nav_links) == 8
    assert dash.favicon_href == "/static/images/favicon.svg"
    assert dash.brand_wordmark_present is True
    assert dash.external_asset_urls == []
    assert len(dash.static_asset_urls) >= 3
    assert dash.has_quote_button is True
    assert dash.has_quote_msg is True
    assert dash.has_hero_priorities is True
    assert dash.has_base_context_header is True

    login_info = inspect_html_document(client.get("/login").text, "/login")
    assert login_info.favicon_href == "/static/images/favicon.svg"
    assert login_info.brand_wordmark_present is True
    assert login_info.external_asset_urls == []

    discovered_controls: list[str] = []
    for path in ("/screener", "/metas", "/eventos", "/estatisticas"):
        info = inspect_html_document(client.get(path).text, path)
        assert len(info.nav_links) == 8
        assert info.external_asset_urls == []
        discovered_controls.extend(ctrl.name for ctrl in info.controls)

    for expected in (
        "classe",
        "escopo",
        "segmento",
        "class_name",
        "ticker",
        "categoria",
        "status",
    ):
        assert expected in discovered_controls
    assert any(name.startswith("mode_") for name in discovered_controls)


@pytest.mark.skipif(
    not is_chromium_available(),
    reason="Playwright Chromium unavailable in offline sandbox.",
)
def test_chromium_smoke(
    browser_page: PageLike,
    live_server_url: str,
) -> None:
    """Verify rendered page inspection in headless Chromium when available."""
    result = inspect_rendered_page(browser_page, f"{live_server_url}/")
    assert result.console_errors == []
    assert result.page_errors == []
    assert result.failed_responses == []


class _FakeLocator:
    """Typed fake Playwright locator recording scoped interactions."""

    def __init__(
        self,
        scope: str,
        selector: str,
        matched_count: int,
        events: list[tuple[str, str, str]],
    ) -> None:
        self._scope = scope
        self._selector = selector
        self._count = matched_count
        self._events = events

    @property
    def first(self) -> "_FakeLocator":
        """Return self as first matched element."""
        return self

    def count(self) -> int:
        """Return configured match count."""
        return self._count

    def select_option(self, value: str) -> list[str]:
        """Record native select option selection."""
        self._events.append((self._scope, "select_option", value))
        return [value]

    def click(self) -> None:
        """Record element click."""
        self._events.append((self._scope, "click", self._selector))

    def locator(self, selector: str) -> "_FakeLocator":
        """Return nested locator scoped to this element."""
        if selector == "..":
            parent_scope = f"parent:{self._scope}"
            return _FakeLocator(parent_scope, selector, 1, self._events)
        matched = 1
        if "missing_opt" in selector:
            matched = 0
        return _FakeLocator(self._scope, selector, matched, self._events)

    def evaluate(self, expression: str, arg: object = None) -> object:
        """Return False so hidden native selects fall back to custom controls."""
        del expression, arg
        return False


class _FakePage:
    """Typed fake Playwright page simulating multi-dropdown scoping."""

    def __init__(self, *, use_explicit_wrapper: bool) -> None:
        self._use_explicit_wrapper = use_explicit_wrapper
        self.events: list[tuple[str, str, str]] = []

    def on(self, event: str, handler: object) -> None:
        """No-op event listener registration."""
        del event, handler

    def goto(self, url: str, *, wait_until: str = "load") -> object:
        """No-op navigation."""
        del url, wait_until
        return None

    def evaluate(self, expression: str, arg: object = None) -> object:
        """No-op JS evaluation."""
        del expression, arg
        return None

    def locator(self, selector: str) -> LocatorLike:
        """Return scoped fake locator based on CSS selector."""
        if "missing_field" in selector:
            return _FakeLocator("global", selector, 0, self.events)
        if selector.startswith("select[name="):
            return _FakeLocator("global", selector, 1, self.events)
        if "[data-dropdown]:has(" in selector:
            if not self._use_explicit_wrapper:
                return _FakeLocator("global", selector, 0, self.events)
            target = "segmento" if "segmento" in selector else "classe"
            return _FakeLocator(f"wrapper:{target}", selector, 1, self.events)
        if selector.startswith("[name='"):
            field = selector.split("'")[1]
            return _FakeLocator(field, selector, 1, self.events)
        return _FakeLocator("global", selector, 1, self.events)


def test_ui_harness_excludes_sibling_hidden_inputs_and_preserves_empty_val() -> None:
    """Verify non-dropdown hidden inputs are ignored and data-value='' is kept."""
    html = """
    <html><body><main>
      <form hx-get="/screener">
        <div data-dropdown>
          <input type="hidden" name="escopo" value="">
          <button type="button" aria-haspopup="listbox">Todos</button>
          <ul role="listbox">
            <li role="option" data-value="">Todos</li>
            <li role="option" data-value="fora">Fora da carteira</li>
          </ul>
        </div>
        <div class="filters">
          <div class="relative">
            <input type="hidden" name="classe" value="">
            <button type="button" aria-haspopup="listbox">Todas</button>
            <ul role="listbox">
              <li role="option" data-value="">Todas</li>
              <li role="option" data-value="Ações">Ações</li>
            </ul>
          </div>
          <input type="hidden" name="nested_sibling_valor" value="250.0">
        </div>
        <input type="hidden" name="valor" value="1500.0">
        <input type="hidden" name="csrf_token" value="tok">
      </form>
      <form hx-post="/aporte/aplicar">
        <input type="hidden" name="extra_valor" value="500.0">
      </form>
    </main></body></html>
    """
    result = inspect_html_document(html, "/screener")
    by_name = {ctrl.name: ctrl for ctrl in result.controls}
    assert set(by_name) == {"escopo", "classe"}
    assert by_name["escopo"].is_custom is True
    assert by_name["escopo"].option_values == ["", "fora"]
    assert by_name["classe"].is_custom is True
    assert by_name["classe"].option_values == ["", "Ações"]


def test_ui_harness_branding_sidebar_variants_and_external_assets() -> None:
    """Verify sidebar brand SVG detection, nav icon isolation, and URL cleanup."""
    sidebar_anchor_html = """
    <html><head>
      <link rel="stylesheet" href=" https://cdn.example.com/style.css ">
      <script src="HTTPS://cdn.example.com/lib.js"></script>
    </head><body>
      <aside id="sidebar">
        <div class="mobile-close"><button><svg><path d="M0 0"/></svg></button></div>
        <a href="/"><svg viewBox="0 0 24 24"></svg><span>Midas</span></a>
        <nav><a href="/"><svg class="nav-ico"></svg>Dashboard</a></nav>
      </aside>
    </body></html>
    """
    anchor_res = inspect_html_document(sidebar_anchor_html, "/")
    assert anchor_res.has_brand_svg_logo is True
    assert anchor_res.brand_wordmark_present is True
    assert anchor_res.has_baseline_brand_icon is False
    assert anchor_res.external_asset_urls == [
        "https://cdn.example.com/style.css",
        "HTTPS://cdn.example.com/lib.js",
    ]

    baseline_with_nav_svg = """
    <html><body>
      <aside id="sidebar">
        <div class="brand"><i class="mdi mdi-finance"></i><span>Midas</span></div>
        <nav><a href="/"><svg class="nav-ico"></svg>Dashboard</a></nav>
      </aside>
    </body></html>
    """
    baseline_res = inspect_html_document(baseline_with_nav_svg, "/")
    assert baseline_res.has_brand_svg_logo is False
    assert baseline_res.has_baseline_brand_icon is True
    assert baseline_res.brand_wordmark_present is True


def test_select_dropdown_option_scopes_to_target_wrapper() -> None:
    """Verify select_dropdown_option scopes trigger and option clicks to wrapper."""
    explicit_page = _FakePage(use_explicit_wrapper=True)
    select_dropdown_option(explicit_page, "segmento", "")
    assert len(explicit_page.events) == 2
    assert all(scope == "wrapper:segmento" for scope, _, _ in explicit_page.events)
    assert "[data-value='']" in explicit_page.events[1][2]

    fallback_page = _FakePage(use_explicit_wrapper=False)
    select_dropdown_option(fallback_page, "segmento", "Bancos")
    assert len(fallback_page.events) == 2
    assert all(scope == "parent:segmento" for scope, _, _ in fallback_page.events)
    assert "[data-value='Bancos']" in fallback_page.events[1][2]

    with pytest.raises(RuntimeError, match="Dropdown trigger not found"):
        select_dropdown_option(explicit_page, "missing_field", "")

    with pytest.raises(RuntimeError, match="Option 'missing_opt' not found"):
        select_dropdown_option(explicit_page, "segmento", "missing_opt")


def test_mock_external_boundary_cleans_up_late_imported_app_urlopen() -> None:
    """Verify late-imported app.* urlopen bindings are restored on __exit__."""
    orig_urlopen = urllib.request.urlopen
    mod_name = "app.services._e2e_late_import_probe"
    late_mod = types.ModuleType(mod_name)
    try:
        with MockExternalBoundary() as boundary:
            sys.modules[mod_name] = late_mod
            exec("from urllib.request import urlopen", late_mod.__dict__)
            bound_fn = vars(late_mod)["urlopen"]
            assert bound_fn is not orig_urlopen
            with bound_fn("https://brapi.dev/api/quote/PETR4") as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            assert payload["results"][0]["symbol"] == "PETR4"
            urls = [req.url for req in boundary.recorded_requests]
            assert any("brapi.dev/api/quote/PETR4" in url for url in urls)

        assert vars(late_mod)["urlopen"] is orig_urlopen
        assert urllib.request.urlopen is orig_urlopen
    finally:
        sys.modules.pop(mod_name, None)
