"""Query API: ``GET /v1/traces/{trace_id}`` (Req 5.8-5.10, 5.12, 6.7).

Every route authenticates with ``require_project`` and reads only rows of the
resolved project (Req 6.6). A trace that does not exist and a trace owned by
another project give the same 404 body, so the response never reveals that a
trace id exists elsewhere (Req 5.9, 5.10, 6.7).

Trace status, time range, latency and cost are derived from the stored spans
at read time (Req 5.12, 4.5). Wire formats shared by every query route:

- ``cost``: decimal string in plain notation, trailing zeros removed
  (``"0.008755"``, zero is ``"0"``), never a float (Req 4.1).
- ``latency_ms``: integer milliseconds, rounded half up.
- timestamps: ISO 8601 in UTC.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.auth import require_project
from backend.cost import trace_cost
from backend.deps import get_session
from backend.derivation import derive_trace
from backend.errors import ApiError
from backend.ingest import NOT_FOUND_CODE, NOT_FOUND_MESSAGE
from backend.models import Project, Span, Trace

router = APIRouter()

_ONE_MICROSECOND = timedelta(microseconds=1)


def format_cost(value: Decimal) -> str:
    """Render a cost as a plain decimal string without trailing zeros."""
    normalized = value.normalize()
    # normalize() turns 0E-10 into 0, but keeps the sign of negative zero.
    if normalized.is_zero():
        return "0"
    return format(normalized, "f")


def latency_ms(start: datetime, end: datetime) -> int:
    """Whole milliseconds between two instants, rounded half up.

    Integer arithmetic on microseconds avoids float rounding on long spans.
    """
    micros = (end - start) // _ONE_MICROSECOND
    millis, remainder = divmod(micros, 1000)
    return millis + (1 if remainder >= 500 else 0)


def to_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc)


class TraceSummary(BaseModel):
    trace_id: str
    start_time: datetime
    end_time: datetime
    status: str
    latency_ms: int
    cost: str
    span_count: int


class SpanOut(BaseModel):
    span_id: str
    parent_span_id: str | None
    name: str
    span_type: str
    status: str
    input: Any | None
    output: Any | None
    start_time: datetime
    end_time: datetime
    latency_ms: int
    error: str | None
    model: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    cost: str
    price_unknown: bool
    metadata: Any | None


class TraceDetail(TraceSummary):
    spans: list[SpanOut]


def summarize_trace(trace: Trace, spans: list[Span]) -> TraceSummary:
    """Derive the trace-level fields from its stored spans (Req 5.3, 5.12)."""
    if spans:
        derived = derive_trace(spans)
        status = derived.status
        start, end = derived.start_time, derived.end_time
    else:
        # Ingest never creates a trace without spans; stay defined anyway.
        status = "success"
        start, end = trace.start_time, trace.end_time
    return TraceSummary(
        trace_id=trace.trace_id,
        start_time=to_utc(start),
        end_time=to_utc(end),
        status=status,
        latency_ms=latency_ms(start, end),
        cost=format_cost(trace_cost(span.cost for span in spans)),
        span_count=len(spans),
    )


def span_out(span: Span) -> SpanOut:
    return SpanOut(
        span_id=span.span_id,
        parent_span_id=span.parent_span_id,
        name=span.name,
        span_type=span.span_type,
        status=span.status,
        input=span.input,
        output=span.output,
        start_time=to_utc(span.start_time),
        end_time=to_utc(span.end_time),
        latency_ms=latency_ms(span.start_time, span.end_time),
        error=span.error,
        model=span.model,
        prompt_tokens=span.prompt_tokens,
        completion_tokens=span.completion_tokens,
        cost=format_cost(span.cost),
        price_unknown=span.price_unknown,
        metadata=span.metadata_,
    )


@router.get("/v1/traces/{trace_id}", response_model=TraceDetail)
def get_trace(
    trace_id: str,
    project: Annotated[Project, Depends(require_project)],
    session: Annotated[Session, Depends(get_session)],
) -> TraceDetail:
    trace = session.scalars(
        select(Trace).where(Trace.trace_id == trace_id, Trace.project_id == project.id)
    ).one_or_none()
    if trace is None:
        # Same body for unknown and cross-project ids (Req 5.9, 5.10, 6.7).
        raise ApiError(404, NOT_FOUND_CODE, NOT_FOUND_MESSAGE)

    spans = list(
        session.scalars(
            select(Span)
            .where(Span.trace_id == trace_id, Span.project_id == project.id)
            .order_by(Span.start_time, Span.span_id)
        )
    )
    summary = summarize_trace(trace, spans)
    return TraceDetail(**summary.model_dump(), spans=[span_out(span) for span in spans])
