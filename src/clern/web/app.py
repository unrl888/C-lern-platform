"""Application factory.

Run with `uvicorn clern.web.app:create_app --factory` or `python -m clern.web`.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy import make_url
from starlette.exceptions import HTTPException as StarletteHTTPException

from clern import __version__
from clern.config import Settings, get_settings
from clern.db.session import create_engine, create_sessionmaker
from clern.log import configure_logging, get_logger
from clern.services.listen import CompletionWatcher
from clern.web import api, health, ui
from clern.web.headers import SecurityHeadersMiddleware
from clern.web.middleware import RequestContextMiddleware
from clern.web.perimeter import PerimeterMiddleware

log = get_logger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(level=settings.log_level, json=settings.log_json)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(settings)
        app.state.engine = engine
        app.state.sessionmaker = create_sessionmaker(engine)
        # Wakes requests waiting for a submission; connects lazily, on first use.
        watcher = CompletionWatcher(settings.database_url)
        app.state.watcher = watcher
        log.info(
            "startup",
            env=settings.env,
            debug=settings.debug,
            database=make_url(settings.database_url).render_as_string(hide_password=True),
        )
        try:
            yield
        finally:
            await watcher.close()
            await engine.dispose()
            log.info("shutdown")

    # The interactive docs and the schema describe every endpoint: only expose them in debug.
    docs = settings.debug
    app = FastAPI(
        title="clern",
        version=__version__,
        debug=settings.debug,
        lifespan=lifespan,
        # We log through structlog, not OpenTelemetry. Turning FastAPI's OTel log bridge off
        # also sidesteps a crash on every request with fastapi 0.165.1 + opentelemetry-api
        # 1.46.0: FastAPI no longer recognises the API's default (unconfigured) logger
        # provider, enables the bridge and calls `get_logger` with a signature 1.46 removed.
        telemetry={"logs": False},
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.state.settings = settings
    # The middleware added last is the outermost. The request context wraps the perimeter,
    # so refusals are logged with a request id; the security headers wrap both, so every
    # response carries them: pages, fragments, static files, API answers, the perimeter's
    # refusals and the plain 500 sent after an unhandled exception.
    app.add_middleware(PerimeterMiddleware, allowed_hosts=settings.allowed_hosts)
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    # Unknown paths get an HTML page, except under /api (see `ui.http_error_page`).
    app.add_exception_handler(StarletteHTTPException, ui.http_error_page)
    app.include_router(health.router)
    app.include_router(api.router)
    app.include_router(ui.router)
    app.mount("/static", StaticFiles(directory=ui.STATIC_DIR), name="static")
    return app
