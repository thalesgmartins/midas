"""Ponto de entrada da aplicação FastAPI."""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from urllib.parse import urlsplit

import orjson
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from app.api.auth import router as auth_router
from app.api.pluggy import router as pluggy_router
from app.api.v1 import router as v1_router
from app.api.web import router as web_router
from app.core import auth, config
from app.database.session import create_all, run_migrations
from app.services.scheduler import scheduler_loop

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)

PUBLIC_PREFIXES = ("/login", "/auth/", "/logout", "/static/", "/api/webhooks/pluggy")
API_V1_PREFIX = "/api/v1"
_MUTATING_METHODS = frozenset({"POST", "PUT", "DELETE", "PATCH"})
_CSRF_EXEMPT_PREFIXES = ("/api/v1", "/api/webhooks/pluggy", "/auth/")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Prepara o banco e inicia o agendador automático ao subir.

    Args:
        _: Parâmetro ``_``.
    Returns:
        Resultado da operação.
    """
    task: asyncio.Task[None] | None = None
    if config.TESTING:
        create_all()
    else:
        run_migrations()
        task = asyncio.create_task(scheduler_loop())
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


app = FastAPI(title="Midas", lifespan=lifespan)


def _apply_security_headers(response: Response) -> Response:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return response


def _is_csrf_origin_valid(request: Request) -> bool:
    origin = (request.headers.get("origin") or "").strip()
    referer = (request.headers.get("referer") or "").strip()
    source_url = origin or referer
    if not source_url:
        return True
    raw_host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or request.url.netloc
        or ""
    )
    req_host = raw_host.split(",")[0].strip().lower()
    source_host = (urlsplit(source_url).netloc or "").strip().lower()
    return bool(source_host) and bool(req_host) and source_host == req_host


def _api_unauthorized(detail: str) -> Response:
    return _apply_security_headers(
        Response(
            content=orjson.dumps({"detail": detail}),
            status_code=401,
            media_type="application/json",
        )
    )


@app.middleware("http")
async def require_google_session(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Protege rotas web via Google OAuth, CSRF Origin/Referer e API via Bearer.

    Args:
        request: Requisição HTTP recebida.
        call_next: Próximo manipulador na cadeia ASGI.

    Returns:
        Resposta HTTP autorizada ou de bloqueio (303/401/403) com headers de
        segurança aplicados.
    """
    path = request.url.path
    if path == API_V1_PREFIX or path.startswith(f"{API_V1_PREFIX}/"):
        token_configured = bool(config.MIDAS_API_TOKEN.strip())
        if token_configured:
            if not auth.verify_api_token(request.headers.get("Authorization")):
                return _api_unauthorized("Token de API ausente ou inválido.")
            return _apply_security_headers(await call_next(request))
        if config.is_auth_enabled():
            return _api_unauthorized("MIDAS_API_TOKEN não configurado no servidor.")
        return _apply_security_headers(await call_next(request))

    if (
        config.is_auth_enabled()
        and request.method.upper() in _MUTATING_METHODS
        and not path.startswith(_CSRF_EXEMPT_PREFIXES)
        and not _is_csrf_origin_valid(request)
    ):
        return _apply_security_headers(
            Response(
                content=orjson.dumps(
                    {"detail": "Origem da requisição não autorizada (CSRF)."}
                ),
                status_code=403,
                media_type="application/json",
            )
        )

    if not config.is_auth_enabled() or path.startswith(PUBLIC_PREFIXES):
        return _apply_security_headers(await call_next(request))

    user = auth.verify_session_token(request.cookies.get(auth.SESSION_COOKIE_NAME))
    if user is None:
        if request.headers.get("HX-Request") == "true":
            return _apply_security_headers(
                Response(status_code=401, headers={"HX-Redirect": "/login"})
            )
        return _apply_security_headers(RedirectResponse("/login", status_code=303))

    request.state.user = user
    return _apply_security_headers(await call_next(request))


app.mount(
    "/static",
    StaticFiles(directory=config.BASE_DIR / "app" / "web" / "static"),
    name="static",
)
app.include_router(auth_router)
app.include_router(pluggy_router)
app.include_router(v1_router)
app.include_router(web_router)
