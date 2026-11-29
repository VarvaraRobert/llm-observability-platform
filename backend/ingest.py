"""Ingestion endpoint ``POST /v1/ingest`` (Req 3, 4.2-4.4, 6.6, 6.7).

Processing order, failing before any write:

1. Auth: ``require_project`` resolves the project or raises 401.
2. Parse/shape, per-field size, field validation: the raw body is parsed here
   and handed to ``validate_ingest_payload`` (400 / 413 / 422).
3. Cost: computed per span from the price table and stored at ingest.
4. Atomic persist on the request session, committed once:
   - The trace row is upserted with ``ON CONFLICT (trace_id) DO UPDATE`` that
     widens ``start_time``/``end_time`` with LEAST/GREATEST, guarded by
     ``WHERE traces.project_id = excluded.project_id``. No returned row means
     the trace belongs to another project: roll back and answer 404.
   - Spans are inserted with ``ON CONFLICT (trace_id, span_id) DO NOTHING``,
     so existing spans are never duplicated or overwritten.
5. Respond 200 with the received / persisted / ignored-duplicate counts.

Trace status is not stored; the query layer derives it from persisted spans,
so it is correct whatever order batches arrive in.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy import func, null
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from backend.auth import require_project
from backend.cost import CostResult, PriceTable, compute_span_cost
from backend.deps import get_price_table, get_session
from backend.derivation import derive_trace
from backend.errors import ApiError
from backend.models import Project, Span, Trace
from backend.schemas import (
    IngestRequest,
    IngestSpan,
    IngestValidationError,
    get_max_span_field_bytes,
    validate_ingest_payload,
)

router = APIRouter()

NOT_FOUND_CODE = "not_found"
# Generic on purpose: it must not reveal that the trace exists in another
# project (Req 6.7).
NOT_FOUND_MESSAGE = "Trace not found."

_NO_COST = CostResult(cost=Decimal("0"), price_unknown=False)


class IngestResponse(BaseModel):
    trace_id: str
    spans_received: int
    spans_persisted: int
    spans_ignored_duplicate: int


def _reject_non_standard_constant(name: str) -> Any:
    # json.loads accepts NaN/Infinity, which are not JSON and which JSONB
    # rejects at insert time; treat them as an unparseable body.
    raise ValueError(f"{name} is not valid JSON")


async def parse_ingest_request(
    request: Request,
    # Depending on require_project guarantees auth runs before the body is read.
    _project: Annotated[Project, Depends(require_project)],
) -> IngestRequest:
    """Parse the raw body and validate it (400 / 413 / 422 via IngestValidationError)."""
    body = await request.body()
    try:
        raw = json.loads(body, parse_constant=_reject_non_standard_constant)
    except (UnicodeDecodeError, ValueError):
        raise IngestValidationError(
            400, "bad_request", "Request body is not valid JSON"
        ) from None
    return validate_ingest_payload(raw, get_max_span_field_bytes())


def _span_cost(span: IngestSpan, table: PriceTable) -> CostResult:
    # Only llm spans are priced; every other span type costs 0 (Req 3.7, 4.4).
    if span.span_type != "llm":
        return _NO_COST
    return compute_span_cost(span.model, span.prompt_tokens, span.completion_tokens, table)


def _json_or_null(value: Any) -> Any:
    # Store absent JSON fields as SQL NULL rather than the JSON literal null.
    return null() if value is None else value


def _first_occurrences(spans: list[IngestSpan]) -> list[IngestSpan]:
    """Drop repeated span_ids within one request, keeping the first occurrence."""
    seen: set[str] = set()
    unique: list[IngestSpan] = []
    for span in spans:
        if span.span_id not in seen:
            seen.add(span.span_id)
            unique.append(span)
    return unique


def _span_row(
    trace_id: str, project: Project, span: IngestSpan, table: PriceTable
) -> dict[str, Any]:
    cost = _span_cost(span, table)
    return {
        "trace_id": trace_id,
        "span_id": span.span_id,
        "project_id": project.id,
        "parent_span_id": span.parent_span_id,
        "name": span.name,
        "span_type": span.span_type,
        "status": span.status,
        "input": _json_or_null(span.input),
        "output": _json_or_null(span.output),
        "start_time": span.start_time,
        "end_time": span.end_time,
        "error": span.error,
        "model": span.model,
        "prompt_tokens": span.prompt_tokens,
        "completion_tokens": span.completion_tokens,
        "cost": cost.cost,
        "price_unknown": cost.price_unknown,
        "metadata": _json_or_null(span.metadata),
    }


def _upsert_trace(session: Session, trace_id: str, project: Project, spans: list[IngestSpan]) -> bool:
    """Insert the trace or widen its time range; False if another project owns it."""
    bounds = derive_trace(spans)
    traces = Trace.__table__
    stmt = insert(traces).values(
        trace_id=trace_id,
        project_id=project.id,
        start_time=bounds.start_time,
        end_time=bounds.end_time,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[traces.c.trace_id],
        set_={
            "start_time": func.least(traces.c.start_time, stmt.excluded.start_time),
            "end_time": func.greatest(traces.c.end_time, stmt.excluded.end_time),
        },
        where=traces.c.project_id == stmt.excluded.project_id,
    ).returning(traces.c.trace_id)
    return session.execute(stmt).first() is not None


def _insert_spans(session: Session, rows: list[dict[str, Any]]) -> int:
    """Insert spans, skipping existing (trace_id, span_id); return the number inserted."""
    spans = Span.__table__
    stmt = (
        insert(spans)
        .values(rows)
        .on_conflict_do_nothing(index_elements=[spans.c.trace_id, spans.c.span_id])
        .returning(spans.c.span_id)
    )
    return len(session.execute(stmt).all())


@router.post("/v1/ingest", response_model=IngestResponse)
def ingest(
    project: Annotated[Project, Depends(require_project)],
    payload: Annotated[IngestRequest, Depends(parse_ingest_request)],
    session: Annotated[Session, Depends(get_session)],
    price_table: Annotated[PriceTable, Depends(get_price_table)],
) -> IngestResponse:
    spans = _first_occurrences(payload.spans)
    rows = [_span_row(payload.trace_id, project, span, price_table) for span in spans]

    # One transaction: any failure, including the cross-project 404, rolls
    # back everything this request wrote.
    try:
        if not _upsert_trace(session, payload.trace_id, project, spans):
            raise ApiError(404, NOT_FOUND_CODE, NOT_FOUND_MESSAGE)
        persisted = _insert_spans(session, rows)
        session.commit()
    except Exception:
        session.rollback()
        raise

    received = len(payload.spans)
    return IngestResponse(
        trace_id=payload.trace_id,
        spans_received=received,
        spans_persisted=persisted,
        spans_ignored_duplicate=received - persisted,
    )
