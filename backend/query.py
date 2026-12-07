"""Query API: ``GET /v1/traces`` and ``GET /v1/traces/{trace_id}``.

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

Trace list (``GET /v1/traces``, Req 5.1, 5.3-5.7, 5.11, 5.12; ADR 0005):

- Ordered by the trace row's ``(start_time DESC, trace_id DESC)``, served by
  the index ``ix_traces_project_start_time``. Ingest keeps the row's times
  equal to the span min/max, so this is the trace start time of Req 5.1.
- Query parameters are read as raw strings and validated here, so bad values
  give 400 with the shared error envelope instead of FastAPI's 422:

  - ``status``: ``success`` or ``error``; a trace is ``error`` when any of its
    spans has status ``error``.
  - ``from`` / ``to``: ISO 8601 timestamps with a UTC offset (``Z`` accepted),
    inclusive bounds on the trace start time. A ``+`` offset must be
    percent-encoded (``%2B``) in the URL.
  - ``limit``: integer 1-100, default 50.
  - ``cursor``: the ``next_cursor`` of the previous page.

- Filters combine with AND.
- The cursor only records the position of the last row of the previous page.
  It does not carry the filters: clients must resend the same ``status``,
  ``from`` and ``to`` with every cursor. Changing filters mid-way continues
  from that position under the new filters.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import Boolean, ColumnElement, and_, exists, func, select, tuple_
from sqlalchemy.orm import Session

from backend.auth import require_project
from backend.cost import trace_cost
from backend.cursor import decode_cursor, encode_cursor
from backend.deps import get_session
from backend.derivation import derive_trace
from backend.errors import ApiError
from backend.ingest import NOT_FOUND_CODE, NOT_FOUND_MESSAGE
from backend.models import Project, Span, Trace

router = APIRouter()

_ONE_MICROSECOND = timedelta(microseconds=1)

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 100
TRACE_STATUSES = ("success", "error")
INVALID_FILTER_CODE = "invalid_filter"

# ASCII digits only: int() alone would also accept "+5", " 5", "1_0" and
# non-ASCII digits.
_LIMIT_PATTERN = re.compile(r"[0-9]{1,4}")
# Longest slice of a rejected value echoed back in an error message.
_ECHO_LIMIT = 64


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


class TraceList(BaseModel):
    traces: list[TraceSummary]
    next_cursor: str | None


def build_summary(
    trace_id: str,
    status: str,
    start: datetime,
    end: datetime,
    cost: Decimal,
    span_count: int,
) -> TraceSummary:
    """Render derived trace values in the wire format shared by list and detail."""
    return TraceSummary(
        trace_id=trace_id,
        start_time=to_utc(start),
        end_time=to_utc(end),
        status=status,
        latency_ms=latency_ms(start, end),
        cost=format_cost(cost),
        span_count=span_count,
    )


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
    return build_summary(
        trace.trace_id,
        status,
        start,
        end,
        trace_cost(span.cost for span in spans),
        len(spans),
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


# --- trace list ------------------------------------------------------------------


def _invalid_filter(field: str, message: str) -> ApiError:
    return ApiError(400, INVALID_FILTER_CODE, message, field=field)


def _echo(value: str) -> str:
    return repr(value[:_ECHO_LIMIT])


def parse_status_filter(value: str | None) -> str | None:
    if value is None or value in TRACE_STATUSES:
        return value
    raise _invalid_filter("status", f"status must be 'success' or 'error', got {_echo(value)}")


def parse_time_bound(field: str, value: str | None) -> datetime | None:
    """Parse an ISO 8601 timestamp that carries a UTC offset (``Z`` accepted)."""
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        parsed = None
    if parsed is None or parsed.tzinfo is None or parsed.utcoffset() is None:
        raise _invalid_filter(
            field,
            f"{field} must be an ISO 8601 timestamp with a UTC offset, got {_echo(value)}",
        )
    return parsed


def parse_limit(value: str | None) -> int:
    if value is None:
        return DEFAULT_PAGE_SIZE
    if _LIMIT_PATTERN.fullmatch(value) is None or not 1 <= int(value) <= MAX_PAGE_SIZE:
        raise _invalid_filter(
            "limit", f"limit must be an integer from 1 to {MAX_PAGE_SIZE}, got {_echo(value)}"
        )
    return int(value)


def _has_error_span() -> ColumnElement[bool]:
    """``EXISTS`` an error span of the outer trace row, served by the span PK."""
    return exists().where(
        Span.trace_id == Trace.trace_id,
        Span.project_id == Trace.project_id,
        Span.status == "error",
    )


@router.get("/v1/traces", response_model=TraceList)
def list_traces(
    project: Annotated[Project, Depends(require_project)],
    session: Annotated[Session, Depends(get_session)],
    status: Annotated[str | None, Query()] = None,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: Annotated[str | None, Query()] = None,
    limit: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> TraceList:
    status_filter = parse_status_filter(status)
    from_bound = parse_time_bound("from", from_)
    to_bound = parse_time_bound("to", to)
    if from_bound is not None and to_bound is not None and from_bound > to_bound:
        raise _invalid_filter("from", "from must not be later than to")
    page_size = parse_limit(limit)
    position = decode_cursor(cursor) if cursor is not None else None

    conditions: list[ColumnElement[bool]] = [Trace.project_id == project.id]
    if status_filter == "error":
        conditions.append(_has_error_span())
    elif status_filter == "success":
        conditions.append(~_has_error_span())
    if from_bound is not None:
        conditions.append(Trace.start_time >= from_bound)
    if to_bound is not None:
        conditions.append(Trace.start_time <= to_bound)
    if position is not None:
        # Row comparison: strictly after the last row of the previous page in
        # (start_time DESC, trace_id DESC) order.
        conditions.append(tuple_(Trace.start_time, Trace.trace_id) < position)

    rows = session.execute(
        select(Trace.trace_id, Trace.start_time, Trace.end_time)
        .where(and_(*conditions))
        .order_by(Trace.start_time.desc(), Trace.trace_id.desc())
        .limit(page_size + 1)
    ).all()
    page, has_more = rows[:page_size], len(rows) > page_size

    aggregates = _span_aggregates(session, project, [row.trace_id for row in page])
    traces = []
    for row in page:
        agg = aggregates.get(row.trace_id)
        if agg is None:
            # Ingest never creates a trace without spans; match summarize_trace.
            traces.append(
                build_summary(row.trace_id, "success", row.start_time, row.end_time, Decimal(0), 0)
            )
        else:
            traces.append(
                build_summary(
                    row.trace_id,
                    "error" if agg.has_error else "success",
                    agg.start_time,
                    agg.end_time,
                    agg.cost,
                    agg.span_count,
                )
            )

    next_cursor = encode_cursor(page[-1].start_time, page[-1].trace_id) if has_more else None
    return TraceList(traces=traces, next_cursor=next_cursor)


def _span_aggregates(session: Session, project: Project, trace_ids: list[str]) -> dict[str, Any]:
    """Per-trace span count, cost, error flag and time range in one query."""
    if not trace_ids:
        return {}
    rows = session.execute(
        select(
            Span.trace_id,
            func.count().label("span_count"),
            # SUM over NUMERIC stays NUMERIC, read back as Decimal.
            func.sum(Span.cost).label("cost"),
            func.bool_or(Span.status == "error", type_=Boolean).label("has_error"),
            func.min(Span.start_time).label("start_time"),
            func.max(Span.end_time).label("end_time"),
        )
        .where(Span.project_id == project.id, Span.trace_id.in_(trace_ids))
        .group_by(Span.trace_id)
    ).all()
    return {row.trace_id: row for row in rows}
