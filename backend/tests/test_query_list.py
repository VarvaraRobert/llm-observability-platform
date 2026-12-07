"""Tests for ``GET /v1/traces`` (Task 13.2; Req 5.1-5.7, 5.11, 5.12, 6.6).

DB tests run through ``api_client``: data is ingested with ``POST /v1/ingest``
using a fixed price table, then listed as a client would see it.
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
from backend.cursor import encode_cursor
from backend.deps import get_price_table
from backend.models import Project

KNOWN_MODEL = "test-model"
PRICE_TABLE = PriceTable(
    {
        KNOWN_MODEL: ModelPrice(
            prompt_price=Decimal("0.0000025"), completion_price=Decimal("0.00001")
        )
    }
)
SUMMARY_FIELDS = {
    "trace_id", "start_time", "end_time", "status", "latency_ms", "cost", "span_count",
}
TIME_FIELDS = ("start_time", "end_time")

ProjectFactory = Callable[[str], tuple[Project, str]]


# --- helpers copied from test_query_detail.py --------------------------------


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


def _ingest(client: TestClient, raw_key: str, spans: list[dict[str, Any]], trace_id: str) -> None:
    response = client.post(
        "/v1/ingest",
        content=json.dumps({"trace_id": trace_id, "spans": spans}),
        headers={"Content-Type": "application/json", "X-API-Key": raw_key},
    )
    assert response.status_code == 200, response.text


def _utc(value: str) -> datetime:
    """Parse a response timestamp, requiring an explicit zero UTC offset."""
    parsed = datetime.fromisoformat(value)
    assert parsed.utcoffset() == timedelta(0), value
    return parsed


def _t(time: str) -> datetime:
    return datetime.fromisoformat(f"2025-01-01T{time}").replace(tzinfo=timezone.utc)


def _with_parsed_times(item: dict[str, Any]) -> dict[str, Any]:
    return {k: _utc(v) if k in TIME_FIELDS else v for k, v in item.items()}


# --- helpers for this endpoint -------------------------------------------------


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _ingest_trace(
    client: TestClient,
    raw_key: str,
    trace_id: str,
    start: datetime,
    status: str = "success",
) -> None:
    """Ingest a one-span trace lasting one second from ``start``."""
    _ingest(
        client,
        raw_key,
        [
            _span(
                "s1",
                start_time=_iso(start),
                end_time=_iso(start + timedelta(seconds=1)),
                status=status,
                error="boom" if status == "error" else None,
            )
        ],
        trace_id=trace_id,
    )


def _list(client: TestClient, raw_key: str | None, **params: str) -> Any:
    headers = {} if raw_key is None else {"X-API-Key": raw_key}
    # "from" is a Python keyword, so tests pass it as from_.
    query = {("from" if k == "from_" else k): v for k, v in params.items()}
    return client.get("/v1/traces", params=query, headers=headers)


def _ok(client: TestClient, raw_key: str, **params: str) -> dict[str, Any]:
    response = _list(client, raw_key, **params)
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"traces", "next_cursor"}
    return body


def _ids(body: dict[str, Any]) -> list[str]:
    return [trace["trace_id"] for trace in body["traces"]]


def _all_pages(client: TestClient, raw_key: str, **params: str) -> list[list[str]]:
    """Follow next_cursor to the end, resending the same params on every page."""
    pages: list[list[str]] = []
    cursor: str | None = None
    while True:
        extra = {} if cursor is None else {"cursor": cursor}
        body = _ok(client, raw_key, **params, **extra)
        pages.append(_ids(body))
        cursor = body["next_cursor"]
        if cursor is None:
            return pages
        assert len(pages) < 100, "pagination did not terminate"


# --- ordering and pagination -----------------------------------------------------


def test_ordered_by_start_time_desc_with_trace_id_desc_tiebreak(
    client: TestClient, make_project: ProjectFactory
) -> None:
    _, key = make_project("proj-a")
    starts = {
        "t-a": "00:00:05", "t-c": "00:00:05", "t-b": "00:00:05",
        "t-z": "00:00:01", "t-0": "00:00:09",
    }
    for trace_id, start in starts.items():
        _ingest_trace(client, key, trace_id, _t(start))

    body = _ok(client, key)

    assert _ids(body) == ["t-0", "t-c", "t-b", "t-a", "t-z"]
    assert body["next_cursor"] is None


def test_pages_of_three_cover_all_traces_without_gaps_or_duplicates(
    client: TestClient, make_project: ProjectFactory
) -> None:
    _, key = make_project("proj-a")
    # Ties on start_time straddle the page boundaries.
    starts = {
        "t1": "00:00:03", "t2": "00:00:03", "t3": "00:00:03", "t4": "00:00:03",
        "t5": "00:00:02", "t6": "00:00:02", "t7": "00:00:01",
    }
    for trace_id, start in starts.items():
        _ingest_trace(client, key, trace_id, _t(start))

    first = _ok(client, key, limit="3")
    second = _ok(client, key, limit="3", cursor=first["next_cursor"])
    third = _ok(client, key, limit="3", cursor=second["next_cursor"])

    assert [_ids(first), _ids(second), _ids(third)] == [
        ["t4", "t3", "t2"],
        ["t1", "t6", "t5"],
        ["t7"],
    ]
    assert first["next_cursor"] is not None
    assert second["next_cursor"] is not None
    assert third["next_cursor"] is None


def test_default_page_size_is_50(client: TestClient, make_project: ProjectFactory) -> None:
    _, key = make_project("proj-a")
    for i in range(51):
        _ingest_trace(client, key, f"t-{i:02d}", _t("00:00:00") + timedelta(seconds=i))

    first = _ok(client, key)
    second = _ok(client, key, cursor=first["next_cursor"])

    assert _ids(first) == [f"t-{i:02d}" for i in range(50, 0, -1)]
    assert first["next_cursor"] is not None
    assert _ids(second) == ["t-00"]
    assert second["next_cursor"] is None


def test_limit_of_exactly_the_remaining_rows_gives_no_cursor(
    client: TestClient, make_project: ProjectFactory
) -> None:
    _, key = make_project("proj-a")
    for i in range(3):
        _ingest_trace(client, key, f"t-{i}", _t("00:00:00") + timedelta(seconds=i))

    body = _ok(client, key, limit="3")

    assert _ids(body) == ["t-2", "t-1", "t-0"]
    assert body["next_cursor"] is None


def test_empty_result(client: TestClient, make_project: ProjectFactory) -> None:
    _, key = make_project("proj-a")

    assert _ok(client, key) == {"traces": [], "next_cursor": None}


# --- row values ------------------------------------------------------------------


def _nested_spans() -> list[dict[str, Any]]:
    return [
        _span("root", span_type="agent",
              start_time="2025-01-01T00:00:00.000Z", end_time="2025-01-01T00:00:05.000Z"),
        _span("llm-known", parent_span_id="root", span_type="llm", model=KNOWN_MODEL,
              prompt_tokens=1234, completion_tokens=567,
              start_time="2025-01-01T00:00:00.100Z", end_time="2025-01-01T00:00:01.350Z"),
        _span("llm-small", parent_span_id="root", span_type="llm", model=KNOWN_MODEL,
              prompt_tokens=100, completion_tokens=10,
              start_time="2025-01-01T00:00:01.400Z", end_time="2025-01-01T00:00:01.450Z"),
        _span("llm-unknown", parent_span_id="root", span_type="llm", model="unpriced-model",
              prompt_tokens=10, completion_tokens=20, status="error", error="boom",
              start_time="2025-01-01T00:00:01.500Z", end_time="2025-01-01T00:00:06.2496Z"),
    ]


def test_row_has_every_summary_field_and_matches_detail(
    client: TestClient, make_project: ProjectFactory
) -> None:
    _, key = make_project("proj-a")
    # Two batches, so the trace row's time range is widened by the second one.
    spans = _nested_spans()
    _ingest(client, key, spans[:2], trace_id="nested")
    _ingest(client, key, spans[2:], trace_id="nested")
    _ingest_trace(client, key, "plain", _t("00:00:00"))

    body = _ok(client, key)
    rows = {row["trace_id"]: row for row in body["traces"]}

    assert set(rows) == {"nested", "plain"}
    for row in rows.values():
        assert set(row) == SUMMARY_FIELDS
    assert _with_parsed_times(rows["nested"]) == {
        "trace_id": "nested",
        "start_time": _t("00:00:00"),
        "end_time": _t("00:00:06.249600"),
        "status": "error",
        "latency_ms": 6250,
        # 0.008755 + 0.00035
        "cost": "0.009105",
        "span_count": 4,
    }
    assert _with_parsed_times(rows["plain"]) == {
        "trace_id": "plain",
        "start_time": _t("00:00:00"),
        "end_time": _t("00:00:01"),
        "status": "success",
        "latency_ms": 1000,
        "cost": "0",
        "span_count": 1,
    }
    for trace_id, row in rows.items():
        detail = client.get(f"/v1/traces/{trace_id}", headers={"X-API-Key": key}).json()
        detail.pop("spans")
        assert row == detail


# --- filters ---------------------------------------------------------------------


@pytest.fixture
def mixed_traces(client: TestClient, make_project: ProjectFactory) -> str:
    """Six traces one minute apart; t1, t3 and t5 contain an error span."""
    _, key = make_project("proj-a")
    for i in range(6):
        _ingest_trace(
            client, key, f"t{i}", _t(f"00:0{i}:00"), status="error" if i % 2 else "success"
        )
    # A multi-span trace whose only error is a child span.
    _ingest(
        client,
        key,
        [
            _span("a", start_time="2025-01-01T00:06:00Z", end_time="2025-01-01T00:06:02Z"),
            _span("b", parent_span_id="a", status="error", error="x",
                  start_time="2025-01-01T00:06:01Z", end_time="2025-01-01T00:06:02Z"),
            _span("c", parent_span_id="a",
                  start_time="2025-01-01T00:06:01Z", end_time="2025-01-01T00:06:02Z"),
        ],
        trace_id="t6",
    )
    return key


@pytest.mark.parametrize(
    ("status", "expected"),
    [("success", ["t4", "t2", "t0"]), ("error", ["t6", "t5", "t3", "t1"])],
)
def test_status_filter(
    client: TestClient, mixed_traces: str, status: str, expected: list[str]
) -> None:
    body = _ok(client, mixed_traces, status=status)

    assert _ids(body) == expected
    assert {row["status"] for row in body["traces"]} == {status}


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        # Both bounds equal a trace start time and are inclusive.
        ({"from_": "2025-01-01T00:02:00Z", "to": "2025-01-01T00:04:00Z"}, ["t4", "t3", "t2"]),
        # Same instants written with a non-UTC offset.
        (
            {"from_": "2025-01-01T01:02:00+01:00", "to": "2024-12-31T23:04:00-01:00"},
            ["t4", "t3", "t2"],
        ),
        ({"from_": "2025-01-01T00:02:00.000001Z", "to": "2025-01-01T00:03:59.999999Z"}, ["t3"]),
        ({"from_": "2025-01-01T00:04:00Z", "to": "2025-01-01T00:04:00Z"}, ["t4"]),
        ({"from_": "2025-01-01T00:05:00Z"}, ["t6", "t5"]),
        ({"to": "2025-01-01T00:01:00Z"}, ["t1", "t0"]),
        ({"from_": "2025-01-01T01:00:00Z"}, []),
    ],
)
def test_time_range_filter_is_inclusive_on_start_time(
    client: TestClient, mixed_traces: str, params: dict[str, str], expected: list[str]
) -> None:
    assert _ids(_ok(client, mixed_traces, **params)) == expected


def test_status_and_time_range_combine_conjunctively(
    client: TestClient, mixed_traces: str
) -> None:
    window = {"from_": "2025-01-01T00:01:00Z", "to": "2025-01-01T00:04:00Z"}

    assert _ids(_ok(client, mixed_traces, status="error", **window)) == ["t3", "t1"]
    assert _ids(_ok(client, mixed_traces, status="success", **window)) == ["t4", "t2"]


def test_cursor_keeps_filters_applied_on_later_pages(
    client: TestClient, mixed_traces: str
) -> None:
    pages = _all_pages(client, mixed_traces, status="error", to="2025-01-01T00:05:00Z", limit="1")

    assert pages == [["t5"], ["t3"], ["t1"]]


# --- 400 cases -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("params", "code", "field"),
    [
        ({"status": "failed"}, "invalid_filter", "status"),
        ({"status": ""}, "invalid_filter", "status"),
        ({"status": "ERROR"}, "invalid_filter", "status"),
        ({"from_": "yesterday"}, "invalid_filter", "from"),
        ({"from_": "2025-13-01T00:00:00Z"}, "invalid_filter", "from"),
        ({"to": "2025-01-01T00:00:00"}, "invalid_filter", "to"),
        ({"to": "2025-01-01"}, "invalid_filter", "to"),
        (
            {"from_": "2025-01-01T00:00:01Z", "to": "2025-01-01T00:00:00Z"},
            "invalid_filter",
            "from",
        ),
        ({"limit": "0"}, "invalid_filter", "limit"),
        ({"limit": "101"}, "invalid_filter", "limit"),
        ({"limit": "abc"}, "invalid_filter", "limit"),
        ({"limit": "-1"}, "invalid_filter", "limit"),
        ({"limit": "+5"}, "invalid_filter", "limit"),
        ({"limit": ""}, "invalid_filter", "limit"),
        ({"cursor": "not a cursor!"}, "invalid_cursor", None),
        ({"cursor": "eyJ4IjoxfQ"}, "invalid_cursor", None),
    ],
)
def test_invalid_query_params_are_400_with_code_and_field(
    client: TestClient,
    make_project: ProjectFactory,
    params: dict[str, str],
    code: str,
    field: str | None,
) -> None:
    _, key = make_project("proj-a")
    _ingest_trace(client, key, "t0", _t("00:00:00"))

    response = _list(client, key, **params)

    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == code
    assert error.get("field") == field
    assert error["message"]
    assert "t0" not in response.text


def test_limit_bounds_are_accepted(client: TestClient, make_project: ProjectFactory) -> None:
    _, key = make_project("proj-a")
    _ingest_trace(client, key, "t0", _t("00:00:00"))
    _ingest_trace(client, key, "t1", _t("00:00:01"))

    assert _ids(_ok(client, key, limit="1")) == ["t1"]
    assert _ids(_ok(client, key, limit="100")) == ["t1", "t0"]


# --- auth and project isolation -------------------------------------------------


@pytest.mark.parametrize(
    ("raw_key", "code"),
    [(None, "missing_credentials"), ("lop_not-a-real-key", "invalid_credentials")],
    ids=["missing", "invalid"],
)
def test_missing_or_invalid_api_key_is_401(
    client: TestClient, make_project: ProjectFactory, raw_key: str | None, code: str
) -> None:
    _, key = make_project("proj-a")
    _ingest_trace(client, key, "secret-trace", _t("00:00:00"))

    response = _list(client, raw_key)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == code
    assert "traces" not in response.json()
    assert "secret-trace" not in response.text


def test_other_projects_traces_never_appear_including_through_a_cursor(
    client: TestClient, make_project: ProjectFactory
) -> None:
    _, key_a = make_project("proj-a")
    _, key_b = make_project("proj-b")
    # Interleaved start times, so a leak would land inside B's pages.
    for i in range(6):
        owner, key = ("a", key_a) if i % 2 == 0 else ("b", key_b)
        _ingest_trace(client, key, f"{owner}-{i}", _t(f"00:0{i}:00"))

    assert _all_pages(client, key_b, limit="1") == [["b-5"], ["b-3"], ["b-1"]]
    assert _all_pages(client, key_a, limit="2") == [["a-4", "a-2"], ["a-0"]]

    # A cursor positioned on a project A row still lists only project B rows.
    cursor_at_a = encode_cursor(_t("00:04:00"), "a-4")
    body = _ok(client, key_b, cursor=cursor_at_a)
    assert _ids(body) == ["b-3", "b-1"]
    assert body["next_cursor"] is None
