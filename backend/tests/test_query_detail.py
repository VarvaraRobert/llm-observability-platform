"""Tests for ``GET /v1/traces/{trace_id}`` (Task 13.3; Req 5.8-5.10, 5.12, 6.7).

DB tests run through ``api_client``: data is ingested with ``POST /v1/ingest``
using a fixed price table, then read back as a client would see it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from backend.auth import hash_api_key
from backend.cost import ModelPrice, PriceTable
from backend.deps import get_price_table
from backend.models import Project
from backend.query import format_cost, latency_ms

TRACE_ID = "trace-0001"
KNOWN_MODEL = "test-model"
PRICE_TABLE = PriceTable(
    {
        KNOWN_MODEL: ModelPrice(
            prompt_price=Decimal("0.0000025"), completion_price=Decimal("0.00001")
        )
    }
)
NOT_FOUND_BODY = {"error": {"code": "not_found", "message": "Trace not found."}}

TRACE_FIELDS = {
    "trace_id", "start_time", "end_time", "status", "latency_ms", "cost", "span_count", "spans",
}
SPAN_FIELDS = {
    "span_id", "parent_span_id", "name", "span_type", "status", "input", "output",
    "start_time", "end_time", "latency_ms", "error", "model", "prompt_tokens",
    "completion_tokens", "cost", "price_unknown", "metadata",
}
TIME_FIELDS = ("start_time", "end_time")

ProjectFactory = Callable[[str], tuple[Project, str]]


# --- helpers copied from test_ingest.py -------------------------------------


@pytest.fixture
def make_project(db_session: Session) -> ProjectFactory:
    """Create a committed project and return it with its raw API key."""

    def _make(project_key: str) -> tuple[Project, str]:
        raw_key = f"lop_test-key-{project_key}"
        project = Project(project_key=project_key, api_key_hash=hash_api_key(raw_key))
        db_session.add(project)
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


def _ingest(
    client: TestClient, raw_key: str, spans: list[dict[str, Any]], trace_id: str = TRACE_ID
) -> None:
    response = client.post(
        "/v1/ingest",
        content=json.dumps({"trace_id": trace_id, "spans": spans}),
        headers={"Content-Type": "application/json", "X-API-Key": raw_key},
    )
    assert response.status_code == 200, response.text


# --- helpers for this endpoint ------------------------------------------------


def _get(client: TestClient, raw_key: str | None, trace_id: str = TRACE_ID) -> Any:
    headers = {} if raw_key is None else {"X-API-Key": raw_key}
    return client.get(f"/v1/traces/{trace_id}", headers=headers)


def _utc(value: str) -> datetime:
    """Parse a response timestamp, requiring an explicit zero UTC offset."""
    parsed = datetime.fromisoformat(value)
    assert parsed.utcoffset() == timedelta(0), value
    return parsed


def _t(time: str) -> datetime:
    return datetime.fromisoformat(f"2025-01-01T{time}").replace(tzinfo=timezone.utc)


def _with_parsed_times(item: dict[str, Any]) -> dict[str, Any]:
    return {k: _utc(v) if k in TIME_FIELDS else v for k, v in item.items()}


# --- format helpers (no database) ----------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("0.0087550000"), "0.008755"),
        (Decimal("0E-10"), "0"),
        (Decimal("0"), "0"),
        (Decimal("100.0000000000"), "100"),
        (Decimal("0.0000000001"), "0.0000000001"),
    ],
)
def test_format_cost_is_plain_decimal_without_trailing_zeros(value: Decimal, expected: str) -> None:
    assert format_cost(value) == expected


@pytest.mark.parametrize(
    ("micros", "expected"),
    [(0, 0), (499, 0), (500, 1), (1_249_600, 1250), (3_250_000, 3250)],
)
def test_latency_ms_rounds_to_nearest_millisecond(micros: int, expected: int) -> None:
    start = _t("00:00:00")
    assert latency_ms(start, start + timedelta(microseconds=micros)) == expected


# --- endpoint ------------------------------------------------------------------


def _nested_spans() -> list[dict[str, Any]]:
    return [
        _span(
            "root",
            span_type="agent",
            start_time="2025-01-01T00:00:00.000Z",
            end_time="2025-01-01T00:00:05.000Z",
            input={"question": "hi"},
            metadata={"user": "u1"},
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
            start_time="2025-01-01T00:00:01.500Z",
            end_time="2025-01-01T00:00:06.2496Z",
        ),
        _span(
            "llm-known",
            parent_span_id="root",
            span_type="llm",
            model=KNOWN_MODEL,
            prompt_tokens=1234,
            completion_tokens=567,
            input=[{"role": "user", "content": "hi"}],
            output="answer",
            start_time="2025-01-01T00:00:00.100Z",
            end_time="2025-01-01T00:00:01.350Z",
        ),
        _span(
            "tool",
            parent_span_id="llm-known",
            span_type="tool",
            # A priced model on a non-llm span is not charged.
            model=KNOWN_MODEL,
            prompt_tokens=1000,
            completion_tokens=1000,
            input=[1, 2],
            output={"ok": True},
            metadata={"k": [1, "x"]},
            start_time="2025-01-01T00:00:00.200Z",
            end_time="2025-01-01T00:00:00.300Z",
        ),
        _span(
            "llm-small",
            parent_span_id="root",
            span_type="llm",
            model=KNOWN_MODEL,
            prompt_tokens=100,
            completion_tokens=10,
            start_time="2025-01-01T00:00:01.400Z",
            end_time="2025-01-01T00:00:01.450Z",
        ),
    ]


def _expected_span(span_id: str, **fields: Any) -> dict[str, Any]:
    base = {
        "span_id": span_id,
        "parent_span_id": None,
        "name": f"span-{span_id}",
        "span_type": "other",
        "status": "success",
        "input": None,
        "output": None,
        "error": None,
        "model": None,
        "prompt_tokens": None,
        "completion_tokens": None,
        "cost": "0",
        "price_unknown": False,
        "metadata": None,
    }
    base.update(fields)
    return base


def test_nested_trace_returns_every_field_with_sent_values(
    client: TestClient, make_project: ProjectFactory
) -> None:
    _, key = make_project("proj-a")
    _ingest(client, key, _nested_spans())

    response = _get(client, key)

    assert response.status_code == 200
    body = response.json()
    assert set(body) == TRACE_FIELDS
    for span in body["spans"]:
        assert set(span) == SPAN_FIELDS

    assert _with_parsed_times({k: v for k, v in body.items() if k != "spans"}) == {
        "trace_id": TRACE_ID,
        "start_time": _t("00:00:00"),
        "end_time": _t("00:00:06.249600"),
        "status": "error",
        "latency_ms": 6250,
        # 0.008755 + 0.00035
        "cost": "0.009105",
        "span_count": 5,
    }
    assert [_with_parsed_times(span) for span in body["spans"]] == [
        _expected_span(
            "root",
            span_type="agent",
            input={"question": "hi"},
            metadata={"user": "u1"},
            start_time=_t("00:00:00"),
            end_time=_t("00:00:05"),
            latency_ms=5000,
        ),
        _expected_span(
            "llm-known",
            parent_span_id="root",
            span_type="llm",
            model=KNOWN_MODEL,
            prompt_tokens=1234,
            completion_tokens=567,
            input=[{"role": "user", "content": "hi"}],
            output="answer",
            # 1234 * 0.0000025 + 567 * 0.00001
            cost="0.008755",
            start_time=_t("00:00:00.100"),
            end_time=_t("00:00:01.350"),
            latency_ms=1250,
        ),
        _expected_span(
            "tool",
            parent_span_id="llm-known",
            span_type="tool",
            model=KNOWN_MODEL,
            prompt_tokens=1000,
            completion_tokens=1000,
            input=[1, 2],
            output={"ok": True},
            metadata={"k": [1, "x"]},
            start_time=_t("00:00:00.200"),
            end_time=_t("00:00:00.300"),
            latency_ms=100,
        ),
        _expected_span(
            "llm-small",
            parent_span_id="root",
            span_type="llm",
            model=KNOWN_MODEL,
            prompt_tokens=100,
            completion_tokens=10,
            # 100 * 0.0000025 + 10 * 0.00001
            cost="0.00035",
            start_time=_t("00:00:01.400"),
            end_time=_t("00:00:01.450"),
            latency_ms=50,
        ),
        _expected_span(
            "llm-unknown",
            parent_span_id="root",
            span_type="llm",
            model="unpriced-model",
            prompt_tokens=10,
            completion_tokens=20,
            status="error",
            error="boom",
            cost="0",
            price_unknown=True,
            start_time=_t("00:00:01.500"),
            end_time=_t("00:00:06.249600"),
            latency_ms=4750,
        ),
    ]


def test_spans_are_ordered_by_start_time_then_span_id(
    client: TestClient, make_project: ProjectFactory
) -> None:
    _, key = make_project("proj-a")
    starts = {"z": "02", "m": "01", "b": "01", "a": "03", "c": "00"}
    _ingest(
        client,
        key,
        [
            _span(sid, start_time=f"2025-01-01T00:00:{s}.000Z", end_time="2025-01-01T00:00:04.000Z")
            for sid, s in starts.items()
        ],
    )

    body = _get(client, key).json()

    assert [span["span_id"] for span in body["spans"]] == ["c", "b", "m", "z", "a"]
    assert body["status"] == "success"


def test_unknown_and_cross_project_trace_give_identical_404(
    client: TestClient, make_project: ProjectFactory
) -> None:
    _, key_a = make_project("proj-a")
    _, key_b = make_project("proj-b")
    _ingest(client, key_a, _nested_spans())
    _ingest(client, key_b, [_span("b-only")], trace_id="trace-b")

    cross = _get(client, key_b, TRACE_ID)
    unknown = _get(client, key_b, "no-such-trace")

    for response in (cross, unknown):
        assert response.status_code == 404
        assert response.json() == NOT_FOUND_BODY
        assert "span-root" not in response.text
    assert cross.content == unknown.content
    # The owner still sees it, and project B still sees its own trace.
    assert _get(client, key_a, TRACE_ID).status_code == 200
    assert _get(client, key_b, "trace-b").json()["span_count"] == 1


@pytest.mark.parametrize(
    ("raw_key", "code"),
    [(None, "missing_credentials"), ("lop_not-a-real-key", "invalid_credentials")],
    ids=["missing", "invalid"],
)
def test_missing_or_invalid_api_key_is_401(
    client: TestClient, make_project: ProjectFactory, raw_key: str | None, code: str
) -> None:
    _, key = make_project("proj-a")
    _ingest(client, key, _nested_spans())

    response = _get(client, raw_key)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == code
    assert "spans" not in response.json()
    assert TRACE_ID not in response.text


def test_trace_ingested_in_two_batches_returns_all_spans_and_widened_range(
    client: TestClient, make_project: ProjectFactory
) -> None:
    _, key = make_project("proj-a")
    _ingest(
        client,
        key,
        [
            _span("a", start_time="2025-01-01T00:00:01.000Z", end_time="2025-01-01T00:00:02.000Z"),
            _span("b", parent_span_id="a", start_time="2025-01-01T00:00:01.500Z",
                  end_time="2025-01-01T00:00:02.000Z"),
        ],
    )
    first = _get(client, key).json()
    assert first["span_count"] == 2
    assert first["latency_ms"] == 1000

    _ingest(
        client,
        key,
        [
            _span("c", parent_span_id="a", start_time="2025-01-01T00:00:00.000Z",
                  end_time="2025-01-01T00:00:00.500Z", status="error", error="late"),
            _span("d", start_time="2025-01-01T00:00:03.000Z", end_time="2025-01-01T00:00:04.000Z"),
        ],
    )
    body = _get(client, key).json()

    assert [span["span_id"] for span in body["spans"]] == ["c", "a", "b", "d"]
    assert body["span_count"] == 4
    assert _utc(body["start_time"]) == _t("00:00:00")
    assert _utc(body["end_time"]) == _t("00:00:04")
    assert body["latency_ms"] == 4000
    assert body["status"] == "error"
