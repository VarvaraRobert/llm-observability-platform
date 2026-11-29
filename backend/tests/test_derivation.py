from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.derivation import derive_trace


def ts(value):
    # Timezone-aware, matching what PostgreSQL TIMESTAMPTZ returns.
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


def make_span(status, start, end):
    return SimpleNamespace(
        status=status,
        start_time=ts(start),
        end_time=ts(end),
    )


def test_single_span():
    spans = [
        make_span("success", "2026-01-01T10:00:00", "2026-01-01T10:00:03"),
    ]

    result = derive_trace(spans)

    assert result.status == "success"
    assert result.start_time == ts("2026-01-01T10:00:00")
    assert result.end_time == ts("2026-01-01T10:00:03")
    assert result.latency == timedelta(seconds=3)


def test_successful_trace():
    spans = [
        make_span("success", "2026-01-01T10:00:00", "2026-01-01T10:00:02"),
        make_span("success", "2026-01-01T10:00:01", "2026-01-01T10:00:04"),
    ]

    result = derive_trace(spans)

    assert result.status == "success"
    assert result.start_time == ts("2026-01-01T10:00:00")
    assert result.end_time == ts("2026-01-01T10:00:04")
    assert result.latency == timedelta(seconds=4)


def test_trace_with_error_span():
    spans = [
        make_span("success", "2026-01-01T10:00:00", "2026-01-01T10:00:02"),
        make_span("error", "2026-01-01T10:00:01", "2026-01-01T10:00:03"),
    ]

    result = derive_trace(spans)

    assert result.status == "error"


@pytest.mark.parametrize("error_index", [0, 1, 2])
def test_error_status_independent_of_position(error_index):
    statuses = ["success", "success", "success"]
    statuses[error_index] = "error"
    spans = [
        make_span(statuses[0], "2026-01-01T10:00:00", "2026-01-01T10:00:05"),
        make_span(statuses[1], "2026-01-01T10:00:01", "2026-01-01T10:00:02"),
        make_span(statuses[2], "2026-01-01T10:00:03", "2026-01-01T10:00:04"),
    ]

    result = derive_trace(spans)

    assert result.status == "error"


def test_child_span_ends_after_root():
    spans = [
        make_span("success", "2026-01-01T10:00:00", "2026-01-01T10:00:04"),
        make_span("success", "2026-01-01T10:00:01", "2026-01-01T10:00:07"),
    ]

    result = derive_trace(spans)

    assert result.end_time == ts("2026-01-01T10:00:07")
    assert result.latency == timedelta(seconds=7)


def test_earliest_start_not_first_in_list():
    # Guards against using spans[0].start_time instead of the true minimum.
    spans = [
        make_span("success", "2026-01-01T10:00:02", "2026-01-01T10:00:04"),
        make_span("success", "2026-01-01T10:00:00", "2026-01-01T10:00:05"),
        make_span("success", "2026-01-01T10:00:01", "2026-01-01T10:00:03"),
    ]

    result = derive_trace(spans)

    assert result.start_time == ts("2026-01-01T10:00:00")
    assert result.end_time == ts("2026-01-01T10:00:05")
    assert result.latency == timedelta(seconds=5)


def test_accepts_tuple():
    spans = (
        make_span("success", "2026-01-01T10:00:00", "2026-01-01T10:00:01"),
    )

    assert derive_trace(spans).latency == timedelta(seconds=1)


def test_empty_spans():
    with pytest.raises(ValueError):
        derive_trace([])
