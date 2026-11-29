"""Ingestion request DTOs and validation (Req 3.1, 3.4, 3.5, 3.9, 3.11).

The ingestion endpoint calls :func:`validate_ingest_payload` with the parsed
JSON body. Validation runs in the design's fail-fast order so a rejected
request never reaches the database:

1. Shape and span count  -> 400 (``bad_request`` / ``span_count_out_of_range``)
2. Per-field size limits -> 413 (``payload_too_large``)
3. Field validation      -> 422 (``validation_error``)

Every failure raises :class:`IngestValidationError`, which renders the shared
error envelope ``{"error": {"code", "message", "span_index", "field"}}``.
"""

import json
import os
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
)

DEFAULT_MAX_SPAN_FIELD_BYTES = 65536
MAX_SPAN_FIELD_BYTES_ENV = "MAX_SPAN_FIELD_BYTES"
MIN_SPANS = 1
MAX_SPANS = 1000

SIZE_CHECKED_FIELDS = ("input", "output")
# Token counts are stored in PostgreSQL INTEGER columns; larger values would
# pass validation and then fail at insert time.
MAX_TOKEN_COUNT = 2**31 - 1

NonEmptyStr = Annotated[str, Field(min_length=1)]
TokenCount = Annotated[int, Field(ge=0, le=MAX_TOKEN_COUNT, strict=True)]


class IngestSpan(BaseModel):
    model_config = ConfigDict(extra="ignore")

    span_id: NonEmptyStr
    parent_span_id: str | None = None
    name: NonEmptyStr
    span_type: Literal["llm", "tool", "agent", "other"]
    input: Any = None
    output: Any = None
    start_time: AwareDatetime
    end_time: AwareDatetime
    status: Literal["success", "error"]
    error: str | None = None
    model: str | None = None
    prompt_tokens: TokenCount | None = None
    completion_tokens: TokenCount | None = None
    metadata: dict[str, Any] | None = None

    @field_validator("end_time")
    @classmethod
    def _end_not_before_start(cls, end_time: datetime, info: ValidationInfo) -> datetime:
        start_time = info.data.get("start_time")
        # If start_time failed its own validation it is absent here; that
        # error is reported on start_time instead.
        if start_time is not None and end_time < start_time:
            raise ValueError("end_time must be greater than or equal to start_time")
        return end_time


class IngestRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    trace_id: NonEmptyStr
    spans: list[IngestSpan]


class IngestValidationError(Exception):
    """A rejected ingest payload, carrying the HTTP status and error envelope fields."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        span_index: int | None = None,
        field: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.span_index = span_index
        self.field = field

    def to_envelope(self) -> dict[str, dict[str, Any]]:
        return error_envelope(self.code, self.message, self.span_index, self.field)


def error_envelope(
    code: str,
    message: str,
    span_index: int | None = None,
    field: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Render the shared error envelope, omitting keys whose value is None."""
    body = {"code": code, "message": message, "span_index": span_index, "field": field}
    return {"error": {k: v for k, v in body.items() if v is not None}}


def get_max_span_field_bytes() -> int:
    """Read the per-field size limit from ``MAX_SPAN_FIELD_BYTES`` (default 65536)."""
    raw = os.environ.get(MAX_SPAN_FIELD_BYTES_ENV)
    if raw is None or raw.strip() == "":
        return DEFAULT_MAX_SPAN_FIELD_BYTES
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{MAX_SPAN_FIELD_BYTES_ENV} must be a positive integer, got {raw!r}")
    if value <= 0:
        raise ValueError(f"{MAX_SPAN_FIELD_BYTES_ENV} must be a positive integer, got {raw!r}")
    return value


def serialized_size(value: Any) -> int:
    """UTF-8 byte length of the compact JSON serialization of ``value``."""
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def validate_ingest_payload(
    raw: Any,
    max_payload_bytes: int = DEFAULT_MAX_SPAN_FIELD_BYTES,
) -> IngestRequest:
    """Validate a parsed ingest body, raising :class:`IngestValidationError` on the first failure."""
    _check_shape(raw)
    _check_field_sizes(raw["spans"], max_payload_bytes)
    try:
        return IngestRequest.model_validate(raw)
    except ValidationError as exc:
        raise _to_validation_error(exc) from None


def _check_shape(raw: Any) -> None:
    if not isinstance(raw, dict):
        raise IngestValidationError(400, "bad_request", "Request body must be a JSON object")
    if "spans" not in raw:
        raise IngestValidationError(400, "bad_request", "Request body is missing 'spans'")
    spans = raw["spans"]
    if not isinstance(spans, list):
        raise IngestValidationError(400, "bad_request", "'spans' must be a list")
    if not MIN_SPANS <= len(spans) <= MAX_SPANS:
        raise IngestValidationError(
            400,
            "span_count_out_of_range",
            f"'spans' must contain between {MIN_SPANS} and {MAX_SPANS} spans, got {len(spans)}",
        )
    for index, span in enumerate(spans):
        if not isinstance(span, dict):
            raise IngestValidationError(
                400, "bad_request", f"spans[{index}] must be a JSON object"
            )


def _check_field_sizes(spans: list[dict[str, Any]], max_payload_bytes: int) -> None:
    for index, span in enumerate(spans):
        for field in SIZE_CHECKED_FIELDS:
            if field not in span or span[field] is None:
                continue
            try:
                size = serialized_size(span[field])
            except (TypeError, ValueError):
                raise IngestValidationError(
                    400, "bad_request", f"spans[{index}].{field} is not JSON-serializable"
                )
            if size > max_payload_bytes:
                raise IngestValidationError(
                    413,
                    "payload_too_large",
                    f"spans[{index}].{field} is {size} bytes, exceeding the "
                    f"{max_payload_bytes}-byte limit",
                    span_index=index,
                    field=field,
                )


def _to_validation_error(exc: ValidationError) -> IngestValidationError:
    first = exc.errors()[0]
    loc = first["loc"]
    span_index: int | None = None
    field: str | None = None
    if len(loc) >= 2 and loc[0] == "spans" and isinstance(loc[1], int):
        span_index = loc[1]
        field = str(loc[2]) if len(loc) > 2 else None
        where = f"spans[{span_index}]" + (f".{field}" if field else "")
    else:
        field = str(loc[0]) if loc else None
        where = field or "body"
    return IngestValidationError(
        422,
        "validation_error",
        f"{where}: {first['msg']}",
        span_index=span_index,
        field=field,
    )
