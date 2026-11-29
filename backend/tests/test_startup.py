"""Database-free tests for the guarded schema-creation startup step.

Real-database behavior (no partial schema after a failed create_all) is
covered by Task 4.3 using the disposable PostgreSQL fixture from Task 4.4.
"""

import logging
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from backend import main
from backend.models import Base

NOT_READY_BODY = {
    "error": {"code": main.NOT_READY_CODE, "message": main.NOT_READY_MESSAGE}
}


def _app_with_probe(initializer):
    app = main.create_app(schema_initializer=initializer)

    @app.get("/probe")
    def probe():
        return {"ok": True}

    return app


def _failing_initializer():
    raise RuntimeError("connection refused")


def test_healthz_ready_after_successful_schema_creation():
    calls = []
    app = _app_with_probe(lambda: calls.append(1))

    with TestClient(app) as client:
        health = client.get("/healthz")
        probe = client.get("/probe")

    assert calls == [1]
    assert health.status_code == 200
    assert health.json() == {"status": "ready"}
    assert probe.status_code == 200


def test_schema_failure_keeps_app_not_ready_and_logs(caplog):
    app = _app_with_probe(_failing_initializer)

    with caplog.at_level(logging.ERROR, logger=main.logger.name):
        with TestClient(app) as client:
            health = client.get("/healthz")
            probe = client.get("/probe")
            ingest = client.post("/v1/traces", json={})

    assert health.status_code == 503
    assert health.json() == NOT_READY_BODY
    assert probe.status_code == 503
    assert probe.json() == NOT_READY_BODY
    assert ingest.status_code == 503

    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "Schema creation failed" in m and "connection refused" in m
        for m in messages
    )
    assert app.state.readiness.ready is False


def test_not_ready_response_does_not_leak_error_detail():
    app = _app_with_probe(_failing_initializer)

    with TestClient(app) as client:
        body = client.get("/healthz").text

    assert "connection refused" not in body


def test_create_schema_runs_create_all_on_transactional_connection():
    engine = MagicMock()
    conn = engine.begin.return_value.__enter__.return_value

    with patch.object(Base.metadata, "create_all") as create_all:
        main.create_schema(engine)

    engine.begin.assert_called_once_with()
    create_all.assert_called_once_with(conn)
    # The transaction context exited cleanly, i.e. it commits.
    engine.begin.return_value.__exit__.assert_called_once_with(None, None, None)


def test_create_schema_failure_exits_transaction_with_exception():
    engine = MagicMock()
    # Returning False from __exit__ lets the exception propagate, as
    # SQLAlchemy's begin() does after rolling back.
    engine.begin.return_value.__exit__.return_value = False
    boom = RuntimeError("ddl failed")

    with patch.object(Base.metadata, "create_all", side_effect=boom):
        with pytest.raises(RuntimeError, match="ddl failed"):
            main.create_schema(engine)

    exc_type, exc_value, _ = engine.begin.return_value.__exit__.call_args.args
    assert exc_type is RuntimeError
    assert exc_value is boom


def test_default_initializer_failure_without_database_url(monkeypatch, caplog):
    # With no DATABASE_URL, get_engine() raises inside the guarded step; the
    # app must still start, report the failure, and stay not-ready.
    monkeypatch.delenv("DATABASE_URL", raising=False)
    main.get_engine.cache_clear()
    app = main.create_app()

    try:
        with caplog.at_level(logging.ERROR, logger=main.logger.name):
            with TestClient(app) as client:
                health = client.get("/healthz")
    finally:
        main.get_engine.cache_clear()

    assert health.status_code == 503
    assert any("Schema creation failed" in r.getMessage() for r in caplog.records)
