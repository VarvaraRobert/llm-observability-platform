import copy

import pytest

from backend.schemas import (
    DEFAULT_MAX_SPAN_FIELD_BYTES,
    IngestRequest,
    IngestValidationError,
    error_envelope,
    get_max_span_field_bytes,
    serialized_size,
    validate_ingest_payload,
)


def make_span(**overrides):
    span = {
        "span_id": "span-1",
        "parent_span_id": None,
        "name": "retrieve_docs",
        "span_type": "tool",
        "input": {"query": "hello"},
        "output": "world",
        "start_time": "2025-01-01T00:00:00.000Z",
        "end_time": "2025-01-01T00:00:01.000Z",
        "status": "success",
        "error": None,
        "model": None,
        "prompt_tokens": None,
        "completion_tokens": None,
        "metadata": {"k": "v"},
    }
    span.update(overrides)
    return span


def make_payload(*spans, **overrides):
    payload = {"trace_id": "trace-1", "spans": list(spans) or [make_span()]}
    payload.update(overrides)
    return payload


def expect_error(payload, max_payload_bytes=DEFAULT_MAX_SPAN_FIELD_BYTES):
    with pytest.raises(IngestValidationError) as info:
        validate_ingest_payload(payload, max_payload_bytes)
    return info.value


# --- valid payloads ---------------------------------------------------------


def test_valid_payload_parses():
    llm_span = make_span(
        span_id="span-2",
        parent_span_id="span-1",
        span_type="llm",
        model="gpt-4o",
        prompt_tokens=10,
        completion_tokens=0,
        status="error",
        error="boom",
    )
    result = validate_ingest_payload(make_payload(make_span(), llm_span))

    assert isinstance(result, IngestRequest)
    assert result.trace_id == "trace-1"
    assert len(result.spans) == 2
    assert result.spans[1].parent_span_id == "span-1"
    assert result.spans[1].prompt_tokens == 10
    assert result.spans[0].start_time.tzinfo is not None


def test_unknown_extra_fields_are_ignored():
    payload = make_payload(make_span(extra_span_field=1), extra_trace_field="x")
    result = validate_ingest_payload(payload)
    assert result.spans[0].name == "retrieve_docs"


def test_equal_start_and_end_time_is_valid():
    span = make_span(end_time="2025-01-01T00:00:00.000Z")
    validate_ingest_payload(make_payload(span))


def test_optional_fields_may_be_omitted():
    span = {
        "span_id": "s",
        "name": "n",
        "span_type": "other",
        "start_time": "2025-01-01T00:00:00Z",
        "end_time": "2025-01-01T00:00:00Z",
        "status": "success",
    }
    result = validate_ingest_payload(make_payload(span))
    assert result.spans[0].input is None
    assert result.spans[0].metadata is None


# --- 400: shape and span count ---------------------------------------------


@pytest.mark.parametrize("body", [None, [], "text", 42])
def test_non_object_body_is_bad_request(body):
    err = expect_error(body)
    assert (err.status_code, err.code) == (400, "bad_request")


def test_missing_spans_is_bad_request():
    err = expect_error({"trace_id": "trace-1"})
    assert (err.status_code, err.code) == (400, "bad_request")


def test_spans_not_a_list_is_bad_request():
    err = expect_error({"trace_id": "trace-1", "spans": {"a": 1}})
    assert (err.status_code, err.code) == (400, "bad_request")


def test_zero_spans_is_out_of_range():
    err = expect_error({"trace_id": "trace-1", "spans": []})
    assert (err.status_code, err.code) == (400, "span_count_out_of_range")


def test_1001_spans_is_out_of_range():
    spans = [make_span(span_id=f"s{i}") for i in range(1001)]
    err = expect_error(make_payload(*spans))
    assert (err.status_code, err.code) == (400, "span_count_out_of_range")


def test_1000_spans_is_accepted():
    spans = [make_span(span_id=f"s{i}") for i in range(1000)]
    assert len(validate_ingest_payload(make_payload(*spans)).spans) == 1000


# --- 413: per-field size ----------------------------------------------------


@pytest.mark.parametrize("field", ["input", "output"])
def test_oversized_field_is_payload_too_large(field):
    limit = 100
    spans = [make_span(span_id="ok"), make_span(span_id="big", **{field: "x" * limit})]
    err = expect_error(make_payload(*spans), max_payload_bytes=limit)

    assert (err.status_code, err.code) == (413, "payload_too_large")
    assert err.span_index == 1
    assert err.field == field


def test_payload_exactly_at_limit_passes():
    value = {"text": "é" * 20}
    limit = serialized_size(value)
    span = make_span(input=value, output=value)
    validate_ingest_payload(make_payload(span), max_payload_bytes=limit)

    err = expect_error(make_payload(span), max_payload_bytes=limit - 1)
    assert err.status_code == 413


def test_size_is_measured_in_utf8_bytes():
    # 1 character, 2 UTF-8 bytes, plus 2 bytes for the JSON quotes.
    assert serialized_size("é") == 4
    assert serialized_size({"a": [1, 2]}) == len('{"a":[1,2]}')


def test_oversized_and_invalid_returns_413_not_422():
    span = make_span(name="", span_type="bogus", output="x" * 200)
    err = expect_error(make_payload(span), max_payload_bytes=100)
    assert err.status_code == 413


# --- 422: field validation --------------------------------------------------


def test_missing_trace_id():
    payload = make_payload()
    del payload["trace_id"]
    err = expect_error(payload)

    assert (err.status_code, err.code) == (422, "validation_error")
    assert err.span_index is None
    assert err.field == "trace_id"


@pytest.mark.parametrize(
    "overrides, field",
    [
        ({"span_id": ""}, "span_id"),
        ({"name": ""}, "name"),
        ({"span_type": "chain"}, "span_type"),
        ({"status": "ok"}, "status"),
        ({"start_time": "2025-01-01T00:00:00"}, "start_time"),
        ({"end_time": "2025-01-01T00:00:00"}, "end_time"),
        ({"end_time": "2024-12-31T23:59:59Z"}, "end_time"),
        ({"prompt_tokens": -1}, "prompt_tokens"),
        ({"completion_tokens": -5}, "completion_tokens"),
    ],
)
def test_invalid_span_field(overrides, field):
    spans = [make_span(span_id="ok"), make_span(**{"span_id": "bad", **overrides})]
    err = expect_error(make_payload(*spans))

    assert (err.status_code, err.code) == (422, "validation_error")
    assert err.span_index == 1
    assert err.field == field


@pytest.mark.parametrize("field", ["span_id", "start_time", "end_time", "name", "status"])
def test_missing_required_span_field(field):
    span = make_span()
    del span[field]
    err = expect_error(make_payload(span))

    assert (err.status_code, err.code) == (422, "validation_error")
    assert err.span_index == 0
    assert err.field == field


@pytest.mark.parametrize("field", ["prompt_tokens", "completion_tokens"])
def test_token_count_bounded_by_postgres_integer_range(field):
    # The columns are PostgreSQL INTEGER (max 2**31 - 1).
    accepted = validate_ingest_payload(make_payload(make_span(**{field: 2**31 - 1})))
    assert getattr(accepted.spans[0], field) == 2**31 - 1

    err = expect_error(make_payload(make_span(**{field: 2**31})))
    assert (err.status_code, err.code) == (422, "validation_error")
    assert err.span_index == 0
    assert err.field == field


def test_first_failing_field_is_reported():
    spans = [make_span(span_id="a", name=""), make_span(span_id="b", status="nope")]
    err = expect_error(make_payload(*spans))
    assert (err.span_index, err.field) == (0, "name")


def test_validation_does_not_mutate_input():
    payload = make_payload()
    snapshot = copy.deepcopy(payload)
    validate_ingest_payload(payload)
    assert payload == snapshot


# --- error envelope and configuration --------------------------------------


def test_error_envelope_omits_none_keys():
    assert error_envelope("bad_request", "nope") == {
        "error": {"code": "bad_request", "message": "nope"}
    }
    assert error_envelope("validation_error", "m", span_index=0, field="name") == {
        "error": {"code": "validation_error", "message": "m", "span_index": 0, "field": "name"}
    }


def test_exception_renders_envelope():
    span = make_span(name="")
    err = expect_error(make_payload(make_span(span_id="ok"), span))
    envelope = err.to_envelope()["error"]

    assert envelope["code"] == "validation_error"
    assert envelope["span_index"] == 1
    assert envelope["field"] == "name"
    assert envelope["message"]


def test_max_span_field_bytes_from_env(monkeypatch):
    monkeypatch.delenv("MAX_SPAN_FIELD_BYTES", raising=False)
    assert get_max_span_field_bytes() == 65536

    monkeypatch.setenv("MAX_SPAN_FIELD_BYTES", "1024")
    assert get_max_span_field_bytes() == 1024

    monkeypatch.setenv("MAX_SPAN_FIELD_BYTES", "0")
    with pytest.raises(ValueError):
        get_max_span_field_bytes()
