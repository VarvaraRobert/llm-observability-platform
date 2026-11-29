"""Multi-batch ingestion of one trace (Task 7.6; Req 3.6, 3.10, 5.12, 10).

One trace is sent in two batches, in several arrival orders. After every
batch the trace row's ``start_time``/``end_time`` must equal the min/max over
all spans ingested so far (LEAST/GREATEST upsert), the status derived from the
persisted spans must be ``error`` once any errored span is stored, and the
span tree rebuilt from the persisted ``parent_span_id`` values must match the
expected structure once both batches are in. Re-sending a batch changes
nothing.

Span layout (offsets in seconds from ``T0``)::

    root        agent  parent=None    0 ->  8   success   earliest start
    ├── llm     llm    parent=root    1 ->  3   success
    └── tool    tool   parent=root    4 ->  9   error
        └── leaf other parent=tool    5 -> 10   success   latest end

Whole trace: 0 -> 10. Every batch below covers a narrower range on its own.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.auth import API_KEY_HEADER, hash_api_key
from backend.cost import PriceTable
from backend.deps import get_price_table
from backend.derivation import derive_trace
from backend.models import Project, Span, Trace

TRACE_ID = "trace-multibatch"
T0 = datetime(2025, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class SpanSpec:
    span_id: str
    parent_span_id: str | None
    span_type: str
    start: int  # seconds after T0
    end: int
    status: str = "success"

    @property
    def start_time(self) -> datetime:
        return T0 + timedelta(seconds=self.start)

    @property
    def end_time(self) -> datetime:
        return T0 + timedelta(seconds=self.end)

    def payload(self) -> dict[str, Any]:
        span: dict[str, Any] = {
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "name": f"span-{self.span_id}",
            "span_type": self.span_type,
            "start_time": self.start_time.isoformat().replace("+00:00", "Z"),
            "end_time": self.end_time.isoformat().replace("+00:00", "Z"),
            "status": self.status,
        }
        if self.status == "error":
            span["error"] = f"{self.span_id} failed"
        return span


SPANS: dict[str, SpanSpec] = {
    s.span_id: s
    for s in (
        SpanSpec("root", None, "agent", 0, 8),
        SpanSpec("llm", "root", "llm", 1, 3),
        SpanSpec("tool", "root", "tool", 4, 9, status="error"),
        SpanSpec("leaf", "tool", "other", 5, 10),
    )
}

# Children in Req 10.7 order: ascending start time, then span_id.
EXPECTED_CHILDREN: dict[str, list[str]] = {
    "root": ["llm", "tool"],
    "llm": [],
    "tool": ["leaf"],
    "leaf": [],
}

EARLY = ["root", "llm"]  # 0 -> 8, all success
LATE = ["tool", "leaf"]  # 4 -> 10, holds the error span and the last end

SCENARIOS = {
    # Root and early spans first; the error and the last end arrive second.
    "in_order": [EARLY, LATE],
    # Later spans first: "tool" (error) is stored before its parent "root",
    # and the second batch is all success.
    "out_of_order": [LATE, EARLY],
    # Error span in the first batch with the root; second batch all success
    # and holds "leaf", whose parent arrived earlier.
    "error_first": [["root", "tool"], ["llm", "leaf"]],  # 0 -> 9, then 1 -> 10
}


@pytest.fixture
def project_key(db_session: Session) -> str:
    """Create a committed project and return its raw API key."""
    raw_key = "lop_test-key-multibatch"
    db_session.add(Project(project_key="multibatch", api_key_hash=hash_api_key(raw_key)))
    db_session.commit()
    return raw_key


@pytest.fixture
def client(api_client: TestClient) -> TestClient:
    api_client.app.dependency_overrides[get_price_table] = lambda: PriceTable({})
    return api_client


def _post_batch(client: TestClient, raw_key: str, span_ids: list[str]) -> dict[str, Any]:
    body = {"trace_id": TRACE_ID, "spans": [SPANS[s].payload() for s in span_ids]}
    response = client.post(
        "/v1/ingest",
        content=json.dumps(body),
        headers={"Content-Type": "application/json", API_KEY_HEADER: raw_key},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _persisted(session: Session) -> tuple[Trace, list[Span]]:
    # The endpoint writes with Core statements; drop cached ORM state first.
    session.expire_all()
    trace = session.get(Trace, TRACE_ID)
    assert trace is not None
    spans = list(session.scalars(select(Span).where(Span.trace_id == TRACE_ID)))
    return trace, spans


def _rebuild_tree(spans: list[Span]) -> tuple[list[str], dict[str, list[str]]]:
    """Return (roots, children) from parent_span_id, children ordered per Req 10.7."""
    by_id = {s.span_id: s for s in spans}
    children: dict[str, list[Span]] = {s.span_id: [] for s in spans}
    roots: list[Span] = []
    for span in spans:
        parent = span.parent_span_id
        if parent is None or parent == span.span_id or parent not in by_id:
            roots.append(span)
        else:
            children[parent].append(span)

    def order(group: list[Span]) -> list[str]:
        return [s.span_id for s in sorted(group, key=lambda s: (s.start_time, s.span_id))]

    return order(roots), {sid: order(kids) for sid, kids in children.items()}


def _walk(roots: list[str], children: dict[str, list[str]]) -> list[str]:
    visited: list[str] = []
    stack = list(reversed(roots))
    while stack:
        span_id = stack.pop()
        visited.append(span_id)
        stack.extend(reversed(children[span_id]))
    return visited


def _snapshot(spans: list[Span]) -> dict[str, tuple[Any, ...]]:
    return {
        s.span_id: (s.parent_span_id, s.status, s.start_time, s.end_time, s.error, s.cost)
        for s in spans
    }


@pytest.mark.parametrize("batches", SCENARIOS.values(), ids=SCENARIOS.keys())
def test_trace_assembled_from_two_batches(
    client: TestClient, db_session: Session, project_key: str, batches: list[list[str]]
) -> None:
    # Each batch alone is strictly narrower than the whole trace.
    whole = derive_trace(list(SPANS.values()))
    for batch in batches:
        part = derive_trace([SPANS[s] for s in batch])
        assert (part.start_time, part.end_time) != (whole.start_time, whole.end_time)

    ingested: list[str] = []
    for batch in batches:
        body = _post_batch(client, project_key, batch)
        assert body == {
            "trace_id": TRACE_ID,
            "spans_received": len(batch),
            "spans_persisted": len(batch),
            "spans_ignored_duplicate": 0,
        }
        ingested.extend(batch)
        so_far = [SPANS[s] for s in ingested]

        trace, spans = _persisted(db_session)
        assert sorted(s.span_id for s in spans) == sorted(ingested)
        # The range only ever widens to cover every span stored so far.
        assert trace.start_time == min(s.start_time for s in so_far)
        assert trace.end_time == max(s.end_time for s in so_far)
        # Status is derived from persisted spans, never from batch order.
        expected_status = "error" if any(s.status == "error" for s in so_far) else "success"
        assert derive_trace(spans).status == expected_status
        # parent_span_id is stored as sent, even when the parent is not stored yet.
        for span in spans:
            assert span.parent_span_id == SPANS[span.span_id].parent_span_id

    trace, spans = _persisted(db_session)
    assert (trace.start_time, trace.end_time) == (whole.start_time, whole.end_time)
    assert trace.start_time == SPANS["root"].start_time
    assert trace.end_time == SPANS["leaf"].end_time

    derived = derive_trace(spans)
    assert derived.status == "error"
    assert (derived.start_time, derived.end_time) == (trace.start_time, trace.end_time)
    assert derived.latency == timedelta(seconds=10)

    roots, children = _rebuild_tree(spans)
    assert roots == ["root"]
    assert children == EXPECTED_CHILDREN
    visited = _walk(roots, children)
    assert sorted(visited) == sorted(SPANS)
    assert len(visited) == len(set(visited))

    # Re-sending the first batch is a no-op.
    before = _snapshot(spans)
    body = _post_batch(client, project_key, batches[0])
    assert body == {
        "trace_id": TRACE_ID,
        "spans_received": len(batches[0]),
        "spans_persisted": 0,
        "spans_ignored_duplicate": len(batches[0]),
    }
    trace_after, spans_after = _persisted(db_session)
    assert (trace_after.start_time, trace_after.end_time) == (whole.start_time, whole.end_time)
    assert len(spans_after) == len(SPANS)
    assert _snapshot(spans_after) == before
