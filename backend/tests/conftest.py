"""Shared pytest fixtures, including a disposable PostgreSQL database.

Database source (resolved once per test session, on first use):
    1. ``TEST_DATABASE_URL`` if set (CI points it at a PostgreSQL service
       container). It must be a disposable database: the schema is created in
       it and ``committed_db`` truncates every table.
    2. Otherwise one ``testcontainers`` PostgreSQL container
       (``postgres:16-alpine``) is started for the whole session and stopped
       at the end; the URL uses the ``postgresql+psycopg`` driver.

The container is started lazily: only when a test first requests a DB
fixture. Tests that request none never touch Docker.

If neither source is available (no ``TEST_DATABASE_URL`` and Docker is not
reachable), DB tests are skipped with the reason. With ``REQUIRE_DB_TESTS=1``
they error instead, so CI can never skip them silently.

Fixtures:
    pg_url        session  URL of the test database.
    pg_engine     session  Engine on that database; schema created once with
                           ``create_schema`` (the same code path as startup).
    db_session    function Session inside an outer transaction that is rolled
                           back after the test. The session joins it with
                           ``join_transaction_mode="create_savepoint"``, so
                           ``session.commit()`` in code under test releases a
                           SAVEPOINT and never commits for real.
    api_client    function ``TestClient`` for ``create_app`` with the
                           ``get_session`` dependency overridden to yield
                           ``db_session``. Schema creation is skipped in the
                           app (``pg_engine`` already did it).
    committed_db  function ``CommittedDB(url, engine, sessionmaker)`` with
                           normal commits, for data that must be visible to
                           other connections (e.g. a real server process or
                           thread). Every table is truncated with
                           ``RESTART IDENTITY CASCADE`` after the test. Cannot
                           be combined with ``db_session``/``api_client`` in
                           one test: their open transaction would block the
                           TRUNCATE.

Hypothesis tests: ``@given`` reuses one function-scoped fixture value across
all generated examples, so use ``rollback_session(pg_engine)`` inside the test
body to get a fresh rolled-back session per example.

``db`` marker: applied automatically (see ``pytest_collection_modifyitems``)
to every test that requests a DB fixture, directly or through another
fixture. Explicit ``@pytest.mark.db`` is allowed but not required. Run
``pytest -m "not db"`` to exclude DB tests.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from backend.deps import get_session
from backend.main import create_app, create_schema
from backend.models import Base

TEST_DATABASE_URL_ENV = "TEST_DATABASE_URL"
REQUIRE_DB_TESTS_ENV = "REQUIRE_DB_TESTS"
POSTGRES_IMAGE = "postgres:16-alpine"

DB_FIXTURES = frozenset(
    {"pg_url", "pg_engine", "db_session", "api_client", "committed_db"}
)


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    # ``fixturenames`` is the transitive closure, so a test that only
    # requests ``api_client`` is still marked.
    for item in items:
        if DB_FIXTURES.intersection(getattr(item, "fixturenames", ())):
            item.add_marker(pytest.mark.db)


def _docker_unreachable_reason() -> str | None:
    """Return why Docker cannot be used, or ``None`` if it responds."""
    try:
        import docker

        client = docker.from_env(timeout=5)
        try:
            client.ping()
        finally:
            client.close()
    except Exception as exc:  # any failure means "no Docker" here
        return f"{type(exc).__name__}: {exc}"
    return None


@pytest.fixture(scope="session")
def pg_url() -> Iterator[str]:
    url = os.environ.get(TEST_DATABASE_URL_ENV)
    if url:
        yield url
        return

    reason = _docker_unreachable_reason()
    if reason is not None:
        message = (
            f"Database tests need PostgreSQL: set {TEST_DATABASE_URL_ENV} or "
            f"make Docker reachable. Docker is not reachable ({reason})."
        )
        if os.environ.get(REQUIRE_DB_TESTS_ENV) == "1":
            pytest.fail(
                f"{message} {REQUIRE_DB_TESTS_ENV}=1 is set, so database "
                "tests may not be skipped.",
                pytrace=False,
            )
        pytest.skip(message)

    from testcontainers.community.postgres import PostgresContainer

    container = PostgresContainer(POSTGRES_IMAGE, driver="psycopg")
    try:
        container.start()
        yield container.get_connection_url()
    finally:
        container.stop()


@pytest.fixture(scope="session")
def pg_engine(pg_url: str) -> Iterator[Engine]:
    engine = create_engine(pg_url, pool_pre_ping=True)
    try:
        create_schema(engine)
        yield engine
    finally:
        engine.dispose()


@contextmanager
def rollback_session(engine: Engine) -> Iterator[Session]:
    """Yield a session whose work is rolled back when the block exits.

    The outer transaction belongs to the connection; the session runs inside
    a SAVEPOINT, so ``commit()`` and ``rollback()`` (including recovery after
    an ``IntegrityError``) stay inside it.
    """
    connection = engine.connect()
    outer = connection.begin()
    session = Session(
        bind=connection,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
    )
    try:
        yield session
    finally:
        session.close()
        if outer.is_active:
            outer.rollback()
        connection.close()


@pytest.fixture
def db_session(pg_engine: Engine) -> Iterator[Session]:
    with rollback_session(pg_engine) as session:
        yield session


@pytest.fixture
def api_client(db_session: Session) -> Iterator[TestClient]:
    app = create_app(schema_initializer=lambda: None)

    def _override_get_session() -> Iterator[Session]:
        yield db_session

    app.dependency_overrides[get_session] = _override_get_session
    with TestClient(app) as client:
        yield client


@dataclass(frozen=True)
class CommittedDB:
    url: str
    engine: Engine
    sessionmaker: sessionmaker[Session]


def _truncate_all_tables(engine: Engine) -> None:
    quote = engine.dialect.identifier_preparer.quote
    tables = ", ".join(quote(t.name) for t in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        # Fail instead of hanging if a leaked transaction still holds a lock.
        conn.execute(text("SET LOCAL lock_timeout = '10s'"))
        conn.execute(text(f"TRUNCATE TABLE {tables} RESTART IDENTITY CASCADE"))


@pytest.fixture
def committed_db(
    request: pytest.FixtureRequest, pg_url: str, pg_engine: Engine
) -> Iterator[CommittedDB]:
    if "db_session" in request.fixturenames:
        pytest.fail(
            "committed_db cannot be combined with db_session or api_client: "
            "their open transaction would block the cleanup TRUNCATE.",
            pytrace=False,
        )
    try:
        yield CommittedDB(
            url=pg_url,
            engine=pg_engine,
            sessionmaker=sessionmaker(bind=pg_engine, expire_on_commit=False),
        )
    finally:
        _truncate_all_tables(pg_engine)
