"""FastAPI application with guarded schema creation on startup.

Startup runs ``Base.metadata.create_all()`` inside one transaction before the
app serves traffic (Req 11.4). PostgreSQL DDL is transactional, so a failure
rolls back every table/index created in that step and leaves no partial schema
(Req 11.5). After a failure the app stays up but not-ready: ``GET /healthz``
returns 503 and every other route is rejected with 503, so neither ingestion
nor query requests are accepted.

Mounting later routers (ingestion, Task 7; query API, Task 13):
    Add them inside ``create_app`` with ``app.include_router(router)``.
    No per-router dependency is needed: ``ReadinessGate`` is ASGI middleware
    that wraps the whole app, so every route except ``/healthz`` is gated
    automatically.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import Engine
from starlette.types import ASGIApp, Receive, Scope, Send

from backend.db import get_engine
from backend.errors import register_error_handlers
from backend.ingest import router as ingest_router
from backend.models import Base
from backend.query import router as query_router

logger = logging.getLogger(__name__)

HEALTHZ_PATH = "/healthz"

NOT_READY_CODE = "not_ready"
NOT_READY_MESSAGE = (
    "Backend is not ready: database schema creation did not succeed."
)

SchemaInitializer = Callable[[], None]


def create_schema(engine: Engine) -> None:
    """Create all tables and indexes atomically.

    ``engine.begin()`` opens one transaction that commits only if
    ``create_all`` returns normally; any exception rolls the whole DDL batch
    back. ``create_all`` skips existing objects, so restarts against an
    already-initialized database succeed.
    """
    with engine.begin() as conn:
        Base.metadata.create_all(conn)


def default_schema_initializer() -> None:
    create_schema(get_engine())


@dataclass
class Readiness:
    ready: bool = False
    error: str | None = None


def _not_ready_response() -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"error": {"code": NOT_READY_CODE, "message": NOT_READY_MESSAGE}},
    )


class ReadinessGate:
    """Reject every HTTP request except ``/healthz`` with 503 while not ready."""

    def __init__(self, app: ASGIApp, readiness: Readiness) -> None:
        self.app = app
        self.readiness = readiness

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and not self.readiness.ready
            and scope["path"] != HEALTHZ_PATH
        ):
            await _not_ready_response()(scope, receive, send)
            return
        await self.app(scope, receive, send)


def create_app(schema_initializer: SchemaInitializer | None = None) -> FastAPI:
    """Build the application.

    ``schema_initializer`` defaults to creating the schema on the engine from
    ``DATABASE_URL``; tests pass their own callable to simulate success or
    failure without a database.
    """
    initializer = schema_initializer or default_schema_initializer
    readiness = Readiness()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            initializer()
        except Exception as exc:  # any failure must leave the app not-ready
            readiness.ready = False
            readiness.error = f"{type(exc).__name__}: {exc}"
            logger.exception(
                "Schema creation failed; the backend will not accept "
                "ingestion or query requests: %s",
                readiness.error,
            )
        else:
            readiness.ready = True
            readiness.error = None
            logger.info("Database schema is ready.")
        yield

    app = FastAPI(title="LLM Observability Platform", lifespan=lifespan)
    app.state.readiness = readiness
    app.add_middleware(ReadinessGate, readiness=readiness)
    register_error_handlers(app)
    app.include_router(ingest_router)
    app.include_router(query_router)

    @app.get(HEALTHZ_PATH)
    def healthz() -> JSONResponse:
        # The error detail is logged, not returned, so database connection
        # details never leak to HTTP clients.
        if not readiness.ready:
            return _not_ready_response()
        return JSONResponse(status_code=200, content={"status": "ready"})

    return app


app = create_app()
