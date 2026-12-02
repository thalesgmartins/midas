"""Ponto de entrada da aplicação FastAPI."""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress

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


def _api_unauthorized(detail: str) -> Response:
    return Response(
        content=orjson.dumps({"detail": detail}),
        status_code=401,
        media_type="application/json",
    )


@app.middleware("http")
async def require_google_session(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Protege rotas web via Google OAuth e rotas ``/api/v1/*`` via Bearer token.

    Args:
        request: Requisição HTTP recebida.
        call_next: Próximo manipulador na cadeia ASGI.

    Returns:
        Resposta HTTP autorizada ou de bloqueio (303/401).
    """
    path = request.url.path
    if path == API_V1_PREFIX or path.startswith(f"{API_V1_PREFIX}/"):
        token_configured = bool(config.MIDAS_API_TOKEN.strip())
        if token_configured:
            if not auth.verify_api_token(request.headers.get("Authorization")):
                return _api_unauthorized("Token de API ausente ou inválido.")
            return await call_next(request)
        if config.is_auth_enabled():
            return _api_unauthorized("MIDAS_API_TOKEN não configurado no servidor.")
        return await call_next(request)

    if not config.is_auth_enabled() or path.startswith(PUBLIC_PREFIXES):
        return await call_next(request)

    user = auth.verify_session_token(request.cookies.get(auth.SESSION_COOKIE_NAME))
    if user is None:
        if request.headers.get("HX-Request") == "true":
            return Response(status_code=401, headers={"HX-Redirect": "/login"})
        return RedirectResponse("/login", status_code=303)

    request.state.user = user
    return await call_next(request)


app.mount(
    "/static",
    StaticFiles(directory=config.BASE_DIR / "app" / "web" / "static"),
    name="static",
)
app.include_router(auth_router)
app.include_router(pluggy_router)
app.include_router(v1_router)
app.include_router(web_router)
