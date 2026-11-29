"""Database tests for ``POST /v1/ingest`` (Task 7.1).

Each test runs against the disposable PostgreSQL database through
``api_client``; ``db_session`` is the same session the endpoint uses, and all
writes are rolled back after the test.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from backend import ingest as ingest_module
from backend.auth import hash_api_key
from backend.cost import ModelPrice, PriceTable
from backend.deps import get_price_table
from backend.models import Project, Span, Trace

TRACE_ID = "trace-0001"
KNOWN_MODEL = "test-model"
PRICE_TABLE = PriceTable(
    {
        KNOWN_MODEL: ModelPrice(
            prompt_price=Decimal("0.0000025"), completion_price=Decimal("0.00001")
        )
    }
)

ProjectFactory = Callable[[str], tuple[Project, str]]


@pytest.fixture
def make_project(db_session: Session) -> ProjectFactory:
    """Create a committed project and return it with its raw API key."""

    def _make(project_key: str) -> tuple[Project, str]:
        raw_key = f"lop_test-key-{project_key}"
        project = Project(project_key=project_key, api_key_hash=hash_api_key(raw_key))
        db_session.add(project)
        # Releases the fixture's savepoint, so an endpoint rollback keeps the project.
        db_session.commit()
        return project, raw_key

    return _make


@pytest.fixture
def client(api_client: TestClient) -> TestClient:
    api_client.app.dependency_overrides[get_price_table] = lambda: PRICE_TABLE
    return api_client


def _span(span_id: str, **overrides: Any) -> dict[str, Any]:
    span = {
        "span_id": span_id,
        "parent_span_id": None,
        "name": f"span-{span_id}",
        "span_type": "other",
        "start_time": "2025-01-01T00:00:00.000Z",
        "end_time": "2025-01-01T00:00:01.000Z",
        "status": "success",
    }
    span.update(overrides)
    return span


def _payload(spans: list[dict[str, Any]], trace_id: str = TRACE_ID) -> dict[str, Any]:
    return {"trace_id": trace_id, "spans": spans}


def _post(client: TestClient, raw_key: str | None, body: Any) -> Any:
    headers = {"Content-Type": "application/json"}
    if raw_key is not None:
        headers["X-API-Key"] = raw_key
    content = body if isinstance(body, (bytes, str)) else json.dumps(body)
    return client.post("/v1/ingest", content=content, headers=headers)


def _count(session: Session, model: type) -> int:
    return session.scalar(select(func.count()).select_from(model))


def _spans(session: Session, trace_id: str = TRACE_ID) -> dict[str, Span]:
    # The endpoint writes with Core statements; drop cached ORM state first.
    session.expire_all()
    rows = session.scalars(select(Span).where(Span.trace_id == trace_id)).all()
    return {row.span_id: row for row in rows}


def _trace(session: Session, trace_id: str = TRACE_ID) -> Trace | None:
    session.expire_all()
    return session.get(Trace, trace_id)


def _assert_nothing_persisted(session: Session) -> None:
    assert _count(session, Trace) == 0
    assert _count(session, Span) == 0


def _tree_payload() -> dict[str, Any]:
    return _payload(
        [
            _span(
                "root",
                span_type="agent",
                start_time="2025-01-01T00:00:00.000Z",
                end_time="2025-01-01T00:00:05.000Z",
                input={"question": "hi"},
                metadata={"user": "u1"},
            ),
            _span(
                "llm-known",
                parent_span_id="root",
                span_type="llm",
                model=KNOWN_MODEL,
                prompt_tokens=1234,
                completion_tokens=567,
                output="answer",
            ),
            _span(
                "llm-unknown",
                parent_span_id="root",
                span_type="llm",
                model="unpriced-model",
                prompt_tokens=10,
                completion_tokens=20,
                status="error",
                error="boom",
                end_time="2025-01-01T00:00:06.000Z",
            ),
            _span(
                "tool",
                parent_span_id="llm-known",
                span_type="tool",
                # Priced model on a non-llm span must not be charged.
                model=KNOWN_MODEL,
                prompt_tokens=1000,
                completion_tokens=1000,
            ),
        ]
    )


def test_valid_payload_persists_trace_spans_and_costs(
    client: TestClient, db_session: Session, make_project: ProjectFactory
) -> None:
    project, key = make_project("proj-a")

    response = _post(client, key, _tree_payload())

    assert response.status_code == 200
    assert response.json() == {
        "trace_id": TRACE_ID,
        "spans_received": 4,
        "spans_persisted": 4,
        "spans_ignored_duplicate": 0,
    }

    trace = _trace(db_session)
    assert trace is not None
    assert trace.project_id == project.id
    assert trace.start_time.isoformat() == "2025-01-01T00:00:00+00:00"
    assert trace.end_time.isoformat() == "2025-01-01T00:00:06+00:00"

    spans = _spans(db_session)
    assert set(spans) == {"root", "llm-known", "llm-unknown", "tool"}
    assert {sid: s.parent_span_id for sid, s in spans.items()} == {
        "root": None,
        "llm-known": "root",
        "llm-unknown": "root",
        "tool": "llm-known",
    }
    assert all(s.project_id == project.id for s in spans.values())

    # 1234 * 0.0000025 + 567 * 0.00001 = 0.003085 + 0.00567
    assert spans["llm-known"].cost == Decimal("0.008755")
    assert spans["llm-known"].price_unknown is False
    assert spans["llm-unknown"].cost == Decimal("0")
    assert spans["llm-unknown"].price_unknown is True
    assert spans["tool"].cost == Decimal("0")
    assert spans["tool"].price_unknown is False
    assert spans["root"].cost == Decimal("0")

    assert spans["root"].input == {"question": "hi"}
    assert spans["root"].metadata_ == {"user": "u1"}
    assert spans["llm-known"].output == "answer"
    assert spans["llm-unknown"].status == "error"
    assert spans["llm-unknown"].error == "boom"

    # Absent JSON fields are SQL NULL, not the JSON literal null.
    json_nulls = db_session.scalar(
        text("SELECT count(*) FROM spans WHERE input = 'null'::jsonb")
    )
    assert json_nulls == 0


def test_missing_api_key_is_401_before_body_parsing(
    client: TestClient, db_session: Session, make_project: ProjectFactory
) -> None:
    make_project("proj-a")

    valid = _post(client, None, _tree_payload())
    unparseable = _post(client, None, b"{not json")

    for response in (valid, unparseable):
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "missing_credentials"
    _assert_nothing_persisted(db_session)


@pytest.mark.parametrize(
    ("body", "status", "code", "span_index", "field"),
    [
        (b"{not json", 400, "bad_request", None, None),
        (b'{"trace_id": "t", "spans": [NaN]}', 400, "bad_request", None, None),
        (
            _payload([_span("a"), _span("b", input="x" * 200)]),
            413,
            "payload_too_large",
            1,
            "input",
        ),
        (
            _payload([_span("a"), _span("b", span_type="bogus")]),
            422,
            "validation_error",
            1,
            "span_type",
        ),
    ],
    ids=["unparseable-json", "nan-constant", "oversized-input", "invalid-field"],
)
def test_rejected_request_persists_nothing(
    client: TestClient,
    db_session: Session,
    make_project: ProjectFactory,
    monkeypatch: pytest.MonkeyPatch,
    body: Any,
    status: int,
    code: str,
    span_index: int | None,
    field: str | None,
) -> None:
    monkeypatch.setenv("MAX_SPAN_FIELD_BYTES", "100")
    _, key = make_project("proj-a")

    response = _post(client, key, body)

    assert response.status_code == status
    error = response.json()["error"]
    assert error["code"] == code
    assert error.get("span_index") == span_index
    assert error.get("field") == field
    _assert_nothing_persisted(db_session)


def test_resending_same_payload_ignores_duplicates_and_keeps_values(
    client: TestClient, db_session: Session, make_project: ProjectFactory
) -> None:
    _, key = make_project("proj-a")
    payload = _tree_payload()
    assert _post(client, key, payload).status_code == 200
    before = {sid: (s.cost, s.name, s.end_time) for sid, s in _spans(db_session).items()}

    # Same span ids with changed content: must not overwrite stored spans.
    for span in payload["spans"]:
        span["name"] = "changed"
    response = _post(client, key, payload)

    assert response.status_code == 200
    assert response.json() == {
        "trace_id": TRACE_ID,
        "spans_received": 4,
        "spans_persisted": 0,
        "spans_ignored_duplicate": 4,
    }
    after = {sid: (s.cost, s.name, s.end_time) for sid, s in _spans(db_session).items()}
    assert after == before
    assert _count(db_session, Span) == 4
    assert _count(db_session, Trace) == 1


def test_duplicate_span_id_within_request_keeps_first(
    client: TestClient, db_session: Session, make_project: ProjectFactory
) -> None:
    _, key = make_project("proj-a")
    payload = _payload([_span("a", name="first"), _span("b"), _span("a", name="second")])

    response = _post(client, key, payload)

    assert response.status_code == 200
    body = response.json()
    assert body["spans_received"] == 3
    assert body["spans_persisted"] == 2
    assert body["spans_ignored_duplicate"] == 1
    spans = _spans(db_session)
    assert set(spans) == {"a", "b"}
    assert spans["a"].name == "first"


def test_cross_project_trace_id_is_404_and_stores_nothing(
    client: TestClient, db_session: Session, make_project: ProjectFactory
) -> None:
    _, key_a = make_project("proj-a")
    project_b, key_b = make_project("proj-b")
    assert _post(client, key_a, _tree_payload()).status_code == 200
    trace_before = _trace(db_session)
    times_before = (trace_before.start_time, trace_before.end_time)

    intruding = _payload(
        [
            _span(
                "b-span",
                start_time="2024-01-01T00:00:00.000Z",
                end_time="2026-01-01T00:00:00.000Z",
            )
        ]
    )
    response = _post(client, key_b, intruding)

    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "not_found"
    assert "proj-a" not in error["message"]
    spans = _spans(db_session)
    assert "b-span" not in spans
    assert len(spans) == 4
    assert all(s.project_id != project_b.id for s in spans.values())
    trace_after = _trace(db_session)
    assert (trace_after.start_time, trace_after.end_time) == times_before


class _SpanInsertFailure(Exception):
    pass


def test_failure_during_span_insert_rolls_back_trace_row(
    client: TestClient,
    db_session: Session,
    make_project: ProjectFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, key = make_project("proj-a")
    real_insert_spans = ingest_module._insert_spans
    inserted: list[int] = []

    # Run the real span INSERT (after the trace upsert), then fail before commit.
    def _insert_then_fail(session: Session, rows: list[dict[str, Any]]) -> int:
        inserted.append(real_insert_spans(session, rows))
        raise _SpanInsertFailure("simulated failure during span insert")

    monkeypatch.setattr(ingest_module, "_insert_spans", _insert_then_fail)

    with pytest.raises(_SpanInsertFailure):
        _post(client, key, _payload([_span("a"), _span("b")]))

    assert inserted == [2]
    _assert_nothing_persisted(db_session)
