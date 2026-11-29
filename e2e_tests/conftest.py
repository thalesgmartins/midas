"""Global fixtures, network isolation, and DB/job cleanup for E2E tests."""

import os

# Must run before importing app.* because config.py calls load_dotenv(override=False)
# against .env and session.py initializes the SQLAlchemy engine at import time.
os.environ["TESTING"] = "1"
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["TELEGRAM_BOT_TOKEN"] = ""
os.environ["TELEGRAM_CHAT_ID"] = ""
os.environ["GEMINI_API_KEY"] = ""
os.environ["BRAPI_TOKEN"] = ""
os.environ["GOOGLE_CLIENT_ID"] = ""
os.environ["GOOGLE_CLIENT_SECRET"] = ""

import importlib
import ipaddress
import logging
import socket
import threading
import time
from collections.abc import Iterator
from typing import Protocol

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy import delete as sa_delete
from sqlmodel import Session, SQLModel

from app.database.session import create_all, engine
from app.main import app
from app.services import jobs

from .mocks import MockExternalBoundary
from .ui_harness import PageLike, is_chromium_available

logger = logging.getLogger(__name__)

_LOOPBACK_HOSTS = frozenset({"localhost"})


class _PlaywrightRoute(Protocol):
    """Minimal Playwright route protocol for loopback enforcement."""

    @property
    def request(self) -> "_PlaywrightRequest":
        """Associated request object."""
        ...

    def continue_(self) -> None:
        """Allow the intercepted request to proceed."""
        ...

    def abort(self, error_code: str = "failed") -> None:
        """Abort the intercepted request."""
        ...


class _PlaywrightRequest(Protocol):
    """Minimal Playwright request protocol."""

    @property
    def url(self) -> str:
        """Target request URL."""
        ...


def _is_loopback_host(host: str | bytes | None, *, allow_empty: bool = False) -> bool:
    """Check whether a host string or bytes refers to a loopback address.

    Args:
        host: Hostname, IP address, or ``None``.
        allow_empty: Whether ``None`` or empty string should be permitted.

    Returns:
        ``True`` when the target is loopback or permitted empty bind target.
    """
    if host is None:
        return allow_empty
    text = host.decode("ascii", errors="ignore") if isinstance(host, bytes) else host
    cleaned = text.strip().strip("[]")
    if not cleaned:
        return allow_empty
    if cleaned.lower() in _LOOPBACK_HOSTS:
        return True
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return False


def _drain_job_threads(timeout_seconds: float = 5.0) -> None:
    """Join any active background ``midas-job-*`` threads before cleanup.

    Args:
        timeout_seconds: Maximum seconds to wait per background thread.
    """
    current = threading.current_thread()
    workers = [
        t
        for t in threading.enumerate()
        if t is not current and t.is_alive() and t.name.startswith("midas-job-")
    ]
    for worker in workers:
        worker.join(timeout=timeout_seconds)
        if worker.is_alive():
            logger.error("Background thread %s did not finish in time.", worker.name)


@pytest.fixture(autouse=True, scope="session")
def block_external_network() -> Iterator[None]:
    """Block all non-loopback DNS and socket connections for the session.

    Yields:
        Control to the test session with guarded ``socket`` hooks active.

    Raises:
        RuntimeError: When test or app code attempts non-loopback network I/O.
    """
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_getaddrinfo = socket.getaddrinfo

    def _validate_socket_addr(sock: socket.socket, address: object) -> None:
        if sock.family == socket.AF_UNIX or not isinstance(address, tuple):
            return
        if not address:
            return
        host = address[0]
        if isinstance(host, (str, bytes)) and _is_loopback_host(host):
            return
        raise RuntimeError(f"External network connection blocked: {host!r}")

    def _guarded_connect(sock: socket.socket, address: object) -> None:
        _validate_socket_addr(sock, address)
        orig_connect(sock, address)  # type: ignore[arg-type]

    def _guarded_connect_ex(sock: socket.socket, address: object) -> int:
        _validate_socket_addr(sock, address)
        return orig_connect_ex(sock, address)  # type: ignore[arg-type]

    def _guarded_getaddrinfo(
        host: str | bytes | None,
        port: str | bytes | int | None,
        *args: int,
        **kwargs: int,
    ) -> object:
        if not _is_loopback_host(host, allow_empty=True):
            raise RuntimeError(f"External DNS lookup blocked: {host!r}")
        return orig_getaddrinfo(host, port, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(socket.socket, "connect", _guarded_connect)
        mp.setattr(socket.socket, "connect_ex", _guarded_connect_ex)
        mp.setattr(socket, "getaddrinfo", _guarded_getaddrinfo)
        yield


@pytest.fixture(autouse=True)
def clean_db_and_jobs() -> Iterator[None]:
    """Ensure clean DB tables and reset background jobs around every test.

    Yields:
        Control to the individual test with an initialized empty database.
    """
    create_all()
    try:
        yield
    finally:
        _drain_job_threads()
        jobs.reset_all()
        with Session(engine) as session:
            for table in reversed(SQLModel.metadata.sorted_tables):
                session.execute(sa_delete(table))
            session.commit()


@pytest.fixture(scope="session")
def live_server_url() -> Iterator[str]:
    """Start an ephemeral Uvicorn server bound to a free loopback port.

    Yields:
        Base HTTP URL for the live loopback server.

    Raises:
        RuntimeError: If the server fails to start within the startup deadline.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(
        target=server.run,
        name="midas-e2e-uvicorn",
        daemon=True,
    )
    thread.start()

    deadline = time.monotonic() + 5.0
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)

    if not server.started:
        server.should_exit = True
        thread.join(timeout=2.0)
        raise RuntimeError("Live E2E Uvicorn server failed to start within timeout.")

    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        if thread.is_alive():
            logger.error("Live E2E Uvicorn thread did not exit within timeout.")


@pytest.fixture
def client() -> Iterator[TestClient]:
    """Provide an in-process FastAPI TestClient running app lifespan.

    Yields:
        Configured ``TestClient`` instance.
    """
    with TestClient(app) as tc:
        yield tc


@pytest.fixture
def http_client(live_server_url: str) -> Iterator[httpx.Client]:
    """Provide an ``httpx.Client`` connected to the live loopback server.

    Args:
        live_server_url: Ephemeral base URL from ``live_server_url`` fixture.

    Yields:
        Configured ``httpx.Client`` instance.
    """
    with httpx.Client(base_url=live_server_url, timeout=10.0) as hc:
        yield hc


@pytest.fixture
def db_session() -> Iterator[Session]:
    """Provide a SQLModel database session for test setup and assertions.

    Yields:
        Active ``Session`` bound to the in-memory SQLite engine.
    """
    with Session(engine) as session:
        yield session


@pytest.fixture
def external_mocks() -> Iterator[MockExternalBoundary]:
    """Activate boundary mocks for external providers and drain jobs on teardown.

    Yields:
        Configured ``MockExternalBoundary`` instance.
    """
    with MockExternalBoundary() as boundary:
        try:
            yield boundary
        finally:
            _drain_job_threads()


@pytest.fixture
def browser_page() -> Iterator[PageLike]:
    """Provide a Playwright Chromium page restricted to loopback requests.

    Yields:
        Playwright ``Page`` object when Chromium is installed.
    """
    if not is_chromium_available():
        pytest.skip("Playwright Chromium unavailable in current environment.")

    pw_sync = importlib.import_module("playwright.sync_api")

    def _route_loopback(route: _PlaywrightRoute) -> None:
        parsed = httpx.URL(route.request.url)
        host = (parsed.host or "").lower()
        if parsed.scheme in ("data", "blob", "about") or _is_loopback_host(host):
            route.continue_()
            return
        route.abort("blockedbyclient")

    with pw_sync.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context()
        page = context.new_page()
        page.route("**/*", _route_loopback)
        try:
            yield page
        finally:
            context.close()
            browser.close()
