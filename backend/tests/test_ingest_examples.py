"""Example tests for ``POST /v1/ingest``: the Requirement 12 gate (Task 7.5).

Covers Req 12.1 (valid, missing-field and malformed payloads), 12.2 (rejected
payloads name the failed field and persist nothing) and 12.6 (re-ingesting an
existing span id stores no second copy and answers 2xx).

Each test runs against the disposable PostgreSQL database through
``api_client``; ``db_session`` is the session the endpoint uses, and all
writes are rolled back after the test.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from backend.auth import hash_api_key
from backend.cost import ModelPrice, PriceTable
from backend.deps import get_price_table
from backend.models import Project, Span, Trace

TRACE_ID = "trace-examples-0001"
KNOWN_MODEL = "test-model"
PRICE_TABLE = PriceTable(
    {
        KNOWN_MODEL: ModelPrice(
            prompt_price=Decimal("0.0000025"), completion_price=Decimal("0.00001")
        )
    }
)

# Span columns whose stored value must equal what the SDK sent.
STORED_FIELDS = (
    "name",
    "span_type",
    "status",
    "start_time",
    "end_time",
    "parent_span_id",
    "input",
    "output",
    "metadata",
    "model",
    "prompt_tokens",
    "completion_tokens",
    "error",
)

ProjectFactory = Callable[[str], tuple[Project, str]]


# --- fixtures and helpers ---------------------------------------------------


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


def _utc(text_value: str) -> datetime:
    return datetime.fromisoformat(text_value.replace("Z", "+00:00")).astimezone(timezone.utc)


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


def _nested_payload() -> dict[str, Any]:
    """agent root -> llm child -> tool grandchild, with every field populated."""
    return _payload(
        [
            {
                "span_id": "agent-1",
                "parent_span_id": None,
                "name": "plan_trip",
                "span_type": "agent",
                "input": {"question": "Where should I go?", "history": []},
                "output": {"answer": "Lisbon"},
                "start_time": "2025-03-01T10:00:00.000Z",
                "end_time": "2025-03-01T10:00:05.250Z",
                "status": "success",
                "error": None,
                "model": None,
                "prompt_tokens": None,
                "completion_tokens": None,
                "metadata": {"user_id": "u-42", "tags": ["demo"]},
            },
            {
                "span_id": "llm-1",
                "parent_span_id": "agent-1",
                "name": "chat_completion",
                "span_type": "llm",
                "input": [{"role": "user", "content": "Where should I go?"}],
                "output": "Lisbon",
                "start_time": "2025-03-01T10:00:00.125Z",
                "end_time": "2025-03-01T10:00:03.500Z",
                "status": "success",
                "error": None,
                "model": KNOWN_MODEL,
                "prompt_tokens": 1234,
                "completion_tokens": 567,
                "metadata": {"temperature": 0.2},
            },
            {
                "span_id": "tool-1",
                "parent_span_id": "llm-1",
                "name": "weather_lookup",
                "span_type": "tool",
                "input": "Lisbon",
                "output": None,
                "start_time": "2025-03-01T10:00:01.000Z",
                "end_time": "2025-03-01T10:00:02.000Z",
                "status": "error",
                "error": "TimeoutError: weather service did not respond",
                "model": None,
                "prompt_tokens": None,
                "completion_tokens": None,
                "metadata": None,
            },
        ]
    )


def _post(client: TestClient, raw_key: str, body: Any) -> Any:
    content = body if isinstance(body, (bytes, str)) else json.dumps(body)
    return client.post(
        "/v1/ingest",
        content=content,
        headers={"Content-Type": "application/json", "X-API-Key": raw_key},
    )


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


def _stored_fields(span: Span) -> dict[str, Any]:
    return {
        field: getattr(span, "metadata_" if field == "metadata" else field)
        for field in STORED_FIELDS
    }


def _sent_fields(span: dict[str, Any]) -> dict[str, Any]:
    expected = {field: span.get(field) for field in STORED_FIELDS}
    expected["start_time"] = _utc(span["start_time"])
    expected["end_time"] = _utc(span["end_time"])
    return expected


def _duplicate_span_keys(session: Session) -> list[Any]:
    return session.execute(
        text(
            "SELECT trace_id, span_id FROM spans "
            "GROUP BY trace_id, span_id HAVING count(*) > 1"
        )
    ).all()


def _assert_nothing_persisted(session: Session) -> None:
    assert _count(session, Trace) == 0
    assert _count(session, Span) == 0


def _assert_2xx(response: Any) -> None:
    assert 200 <= response.status_code < 300, response.text


# --- valid payload (Req 12.1) ----------------------------------------------


def test_valid_nested_payload_persists_trace_and_every_span_field(
    client: TestClient, db_session: Session, make_project: ProjectFactory
) -> None:
    project, key = make_project("proj-a")
    other_project, _ = make_project("proj-b")
    payload = _nested_payload()

    response = _post(client, key, payload)

    assert response.status_code == 200
    assert response.json() == {
        "trace_id": TRACE_ID,
        "spans_received": 3,
        "spans_persisted": 3,
        "spans_ignored_duplicate": 0,
    }

    trace = _trace(db_session)
    assert trace is not None
    assert trace.project_id == project.id
    assert trace.project_id != other_project.id

    spans = _spans(db_session)
    assert set(spans) == {"agent-1", "llm-1", "tool-1"}
    for sent in payload["spans"]:
        stored = spans[sent["span_id"]]
        assert stored.project_id == project.id
        assert _stored_fields(stored) == _sent_fields(sent), sent["span_id"]


# --- missing required fields (Req 12.1, 12.2) ------------------------------


@pytest.mark.parametrize(
    "field",
    ["trace_id", "span_id", "name", "span_type", "start_time", "end_time", "status"],
)
def test_missing_required_field_is_422_naming_the_field(
    client: TestClient, db_session: Session, make_project: ProjectFactory, field: str
) -> None:
    _, key = make_project("proj-a")
    payload = _nested_payload()
    if field == "trace_id":
        del payload["trace_id"]
    else:
        # Remove it from the second span so span_index identifies the right span.
        del payload["spans"][1][field]

    response = _post(client, key, payload)

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["field"] == field
    assert error["message"]
    if field == "trace_id":
        assert "span_index" not in error
    else:
        assert error["span_index"] == 1
    _assert_nothing_persisted(db_session)


# --- malformed bodies (Req 12.1, 12.2) -------------------------------------


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (b"\x00\xffnot json at all", "bad_request"),
        (json.dumps([_payload([_span("a")])]), "bad_request"),
        (json.dumps({"trace_id": TRACE_ID, "spans": {"span_id": "a"}}), "bad_request"),
        (json.dumps(_payload([])), "span_count_out_of_range"),
        (
            json.dumps(_payload([_span(f"s{i}") for i in range(1001)])),
            "span_count_out_of_range",
        ),
    ],
    ids=["non-json-bytes", "json-array", "spans-not-a-list", "zero-spans", "1001-spans"],
)
def test_malformed_body_is_400_and_persists_nothing(
    client: TestClient,
    db_session: Session,
    make_project: ProjectFactory,
    body: bytes | str,
    code: str,
) -> None:
    _, key = make_project("proj-a")

    response = _post(client, key, body)

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == code
    assert error["message"]
    _assert_nothing_persisted(db_session)


# --- idempotency (Req 12.6) -------------------------------------------------


def test_reingesting_same_payload_creates_no_second_copy(
    client: TestClient, db_session: Session, make_project: ProjectFactory
) -> None:
    _, key = make_project("proj-a")
    payload = _nested_payload()
    span_count = len(payload["spans"])
    _assert_2xx(_post(client, key, payload))
    traces_before = _count(db_session, Trace)
    spans_before = _count(db_session, Span)

    response = _post(client, key, payload)

    _assert_2xx(response)
    body = response.json()
    assert body["spans_received"] == span_count
    assert body["spans_persisted"] == 0
    assert body["spans_ignored_duplicate"] == span_count
    assert _count(db_session, Trace) == traces_before == 1
    assert _count(db_session, Span) == spans_before == span_count
    assert _duplicate_span_keys(db_session) == []


def test_partial_overlap_persists_only_the_new_span(
    client: TestClient, db_session: Session, make_project: ProjectFactory
) -> None:
    _, key = make_project("proj-a")
    first = _nested_payload()
    _assert_2xx(_post(client, key, first))
    original = {sid: _stored_fields(s) for sid, s in _spans(db_session).items()}

    # Reuse llm-1's id with different content alongside a brand-new span.
    changed_existing = dict(first["spans"][1], name="renamed", status="error", error="late")
    new_span = _span("tool-2", parent_span_id="agent-1", span_type="tool")
    response = _post(client, key, _payload([changed_existing, new_span]))

    _assert_2xx(response)
    body = response.json()
    assert body["spans_received"] == 2
    assert body["spans_persisted"] == 1
    assert body["spans_ignored_duplicate"] == 1

    spans = _spans(db_session)
    assert set(spans) == {"agent-1", "llm-1", "tool-1", "tool-2"}
    assert _stored_fields(spans["llm-1"]) == original["llm-1"]
    assert _stored_fields(spans["tool-2"]) == _sent_fields(new_span)
    assert _count(db_session, Span) == 4
    assert _duplicate_span_keys(db_session) == []
