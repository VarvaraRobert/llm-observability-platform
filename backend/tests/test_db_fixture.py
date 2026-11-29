"""Self-tests for the disposable PostgreSQL fixtures in ``conftest.py``.

The paired isolation tests are order-independent: each one asserts the table
starts empty and inserts the same unique ``project_key``. If either test's
data leaked, the other would fail on the emptiness check or the UNIQUE
constraint, whichever order they run in.
"""

from datetime import datetime, timezone

import pytest
from fastapi import Depends
from sqlalchemy import func, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.deps import get_session
from backend.models import Project, Span, Trace

pytestmark = pytest.mark.db

ROLLBACK_KEY = "fixture-rollback-probe"
COMMITTED_KEY = "fixture-committed-probe"
T0 = datetime(2024, 1, 1, tzinfo=timezone.utc)


def _project_count(conn_or_session) -> int:
    return conn_or_session.scalar(select(func.count()).select_from(Project))


def test_schema_tables_exist(pg_engine):
    tables = set(inspect(pg_engine).get_table_names())
    assert {"projects", "traces", "spans"} <= tables


def _insert_committed_in_rollback_session(db_session: Session, pg_engine) -> None:
    assert _project_count(db_session) == 0
    db_session.add(Project(project_key=ROLLBACK_KEY, api_key_hash="hash-rb"))
    db_session.commit()

    assert _project_count(db_session) == 1
    # The commit released a SAVEPOINT only; other connections see nothing.
    with pg_engine.connect() as other:
        assert _project_count(other) == 0


def test_rollback_isolation_first(db_session, pg_engine):
    _insert_committed_in_rollback_session(db_session, pg_engine)


def test_rollback_isolation_second(db_session, pg_engine):
    _insert_committed_in_rollback_session(db_session, pg_engine)


def test_span_status_check_constraint_is_enforced(db_session):
    project = Project(project_key="check-probe", api_key_hash="hash-check")
    db_session.add(project)
    db_session.flush()
    db_session.add(
        Trace(trace_id="trace-check", project_id=project.id, start_time=T0, end_time=T0)
    )
    db_session.flush()

    db_session.add(
        Span(
            trace_id="trace-check",
            span_id="span-1",
            project_id=project.id,
            name="probe",
            span_type="llm",
            status="bogus",
            start_time=T0,
            end_time=T0,
        )
    )
    with pytest.raises(IntegrityError) as exc_info:
        db_session.flush()

    assert "ck_spans_status" in str(exc_info.value)
    db_session.rollback()


def test_api_client_healthz_ready(api_client):
    response = api_client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_api_client_routes_receive_db_session(api_client, db_session):
    @api_client.app.get("/_probe/session")
    def probe(session: Session = Depends(get_session)):
        return {"same_session": session is db_session}

    response = api_client.get("/_probe/session")

    assert response.status_code == 200
    assert response.json() == {"same_session": True}


def _insert_committed_for_real(committed_db) -> None:
    with committed_db.sessionmaker() as session:
        assert _project_count(session) == 0
        session.add(Project(project_key=COMMITTED_KEY, api_key_hash="hash-cm"))
        session.commit()

    # A real commit: visible from a separate connection.
    with committed_db.engine.connect() as other:
        assert _project_count(other) == 1


def test_committed_db_truncates_first(committed_db):
    _insert_committed_for_real(committed_db)


def test_committed_db_truncates_second(committed_db):
    _insert_committed_for_real(committed_db)
