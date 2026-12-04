import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest

from observability.context import (
    current_span,
    current_trace_id,
    set_span_sink,
    start_span,
    wrap_context,
)
from observability.span import MAX_FIELD_BYTES, MAX_TOKEN_COUNT, SpanData


@pytest.fixture
def spans():
    collected: list[SpanData] = []
    lock = threading.Lock()

    def sink(span: SpanData) -> None:
        with lock:
            collected.append(span)

    set_span_sink(sink)
    yield collected
    set_span_sink(None)


def by_name(spans, name):
    matches = [s for s in spans if s.name == name]
    assert len(matches) == 1, f"expected one span named {name!r}, got {len(matches)}"
    return matches[0]


def test_nested_parents_and_sibling(spans):
    with start_span("root") as root:
        with start_span("child") as child:
            with start_span("grandchild") as grandchild:
                assert current_span() is grandchild
            assert current_span() is child
        with start_span("sibling") as sibling:
            pass
        assert current_span() is root

    assert root.parent_span_id is None
    assert child.parent_span_id == root.span_id
    assert grandchild.parent_span_id == child.span_id
    assert sibling.parent_span_id == root.span_id
    assert {s.trace_id for s in spans} == {root.trace_id}
    assert len({s.span_id for s in spans}) == 4
    assert current_span() is None
    assert current_trace_id() is None


def test_top_level_spans_start_new_traces(spans):
    assert current_trace_id() is None
    with start_span("first") as first:
        assert current_trace_id() == first.trace_id
    assert current_trace_id() is None
    with start_span("second") as second:
        pass

    assert first.parent_span_id is None
    assert second.parent_span_id is None
    assert first.trace_id != second.trace_id


def test_exception_recorded_and_reraised_unchanged(spans):
    original = ValueError("boom")

    with pytest.raises(ValueError) as info:
        with start_span("outer"):
            with start_span("failing"):
                raise original

    assert info.value is original
    failing = by_name(spans, "failing")
    outer = by_name(spans, "outer")
    assert failing.status == "error"
    assert "ValueError" in failing.error and "boom" in failing.error
    assert failing.end_time is not None
    # The exception passed through outer too, so it is also an error.
    assert outer.status == "error"
    assert current_span() is None
    assert current_trace_id() is None


def test_cancelled_error_marks_span_as_error(spans):
    async def main():
        async def worker():
            with start_span("cancelled"):
                await asyncio.sleep(10)

        task = asyncio.create_task(worker())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    span = by_name(spans, "cancelled")
    assert span.status == "error"
    assert "CancelledError" in span.error


def test_timestamps_are_timezone_aware(spans):
    with start_span("timed") as span:
        pass

    assert span.start_time.tzinfo is not None
    assert span.end_time.tzinfo is not None
    assert span.start_time.utcoffset() == timedelta(0)
    assert span.end_time >= span.start_time

    payload = span.to_payload()
    parsed = datetime.fromisoformat(payload["start_time"])
    assert parsed.tzinfo is not None


def test_gather_tasks_are_siblings(spans):
    async def worker(name):
        with start_span(name):
            await asyncio.sleep(0.01)

    async def main():
        with start_span("root") as root:
            await asyncio.gather(worker("a"), worker("b"))
        return root

    root = asyncio.run(main())
    a, b = by_name(spans, "a"), by_name(spans, "b")
    assert a.parent_span_id == root.span_id
    assert b.parent_span_id == root.span_id
    assert a.trace_id == b.trace_id == root.trace_id


def test_to_thread_inherits_context(spans):
    def work():
        with start_span("in_thread"):
            pass

    async def main():
        with start_span("root") as root:
            await asyncio.to_thread(work)
        return root

    root = asyncio.run(main())
    assert by_name(spans, "in_thread").parent_span_id == root.span_id


def test_plain_thread_without_helper_starts_new_trace(spans):
    def work():
        with start_span("in_thread"):
            pass

    with start_span("root") as root:
        t = threading.Thread(target=work)
        t.start()
        t.join()

    child = by_name(spans, "in_thread")
    assert child.parent_span_id is None
    assert child.trace_id != root.trace_id


def test_plain_thread_with_wrap_context_is_child(spans):
    def work():
        with start_span("in_thread"):
            pass

    with start_span("root") as root:
        t = threading.Thread(target=wrap_context(work))
        t.start()
        t.join()

    child = by_name(spans, "in_thread")
    assert child.parent_span_id == root.span_id
    assert child.trace_id == root.trace_id


def test_wrapped_function_can_run_concurrently_in_executor(spans):
    barrier = threading.Barrier(2, timeout=5)

    def work(name):
        with start_span(name):
            barrier.wait()  # both calls are inside the context at once

    with start_span("root") as root:
        wrapped = wrap_context(work)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(wrapped, "w1"), pool.submit(wrapped, "w2")]
            for f in futures:
                f.result()

    for name in ("w1", "w2"):
        assert by_name(spans, name).parent_span_id == root.span_id


def test_unserializable_input_does_not_raise(spans):
    class Thing:
        def __repr__(self):
            return "<Thing>"

    with start_span("odd", input={"obj": Thing()}) as span:
        span.output = {1, 2, 3}  # sets are not JSON

    assert isinstance(span.input, str) and "<Thing>" in span.input
    assert isinstance(span.output, str)
    json.dumps(span.to_payload())


def test_broken_repr_does_not_raise(spans):
    class Broken:
        def __repr__(self):
            raise RuntimeError("no repr")

    with start_span("broken", input=Broken()) as span:
        pass

    assert isinstance(span.input, str)
    json.dumps(span.to_payload())


def test_large_input_is_truncated(spans):
    big = {"text": "x" * 200_000}
    quotes = '"' * 100_000  # every char doubles when JSON-escaped

    with start_span("big", input=big) as span:
        span.output = quotes

    payload = span.to_payload()
    for field in ("input", "output"):
        encoded = json.dumps(payload[field], ensure_ascii=False).encode("utf-8")
        assert len(encoded) <= MAX_FIELD_BYTES
        assert payload[field].endswith("[truncated]")


def test_small_values_are_kept_as_json(spans):
    with start_span("small", input={"q": "hi", "n": [1, 2]}) as span:
        span.output = "answer"

    assert span.input == {"q": "hi", "n": [1, 2]}
    assert span.output == "answer"


def test_missing_llm_fields_stay_none(spans):
    with start_span("llm_call", span_type="llm") as span:
        span.set_llm_usage(model="gpt-x")  # tokens not reported

    payload = span.to_payload()
    assert payload["model"] == "gpt-x"
    assert payload["prompt_tokens"] is None
    assert payload["completion_tokens"] is None


def test_reported_llm_fields_are_captured(spans):
    with start_span("llm_call", span_type="llm") as span:
        span.set_llm_usage(model="gpt-x", prompt_tokens=12, completion_tokens="7")

    assert (span.model, span.prompt_tokens, span.completion_tokens) == ("gpt-x", 12, 7)


def test_invalid_token_values_are_ignored(spans):
    with start_span("llm_call", span_type="llm") as span:
        span.set_llm_usage(prompt_tokens="lots", completion_tokens=-3)

    assert span.prompt_tokens is None
    assert span.completion_tokens is None


def test_failing_sink_does_not_break_host():
    def bad_sink(span):
        raise RuntimeError("sink down")

    set_span_sink(bad_sink)
    try:
        with start_span("work"):
            result = 42
    finally:
        set_span_sink(None)
    assert result == 42
    assert current_span() is None


def test_payload_shape(spans):
    with start_span("p", span_type="tool", input={"a": 1}) as span:
        span.output = {"b": 2}

    payload = span.to_payload()
    assert set(payload) == {
        "trace_id", "span_id", "parent_span_id", "name", "span_type",
        "start_time", "end_time", "status", "input", "output", "error",
        "model", "prompt_tokens", "completion_tokens", "metadata",
    }
    assert payload["status"] == "success"
    json.dumps(payload)


# --- values the backend would reject must never leave the SDK -------------
# One rejected span makes the backend refuse the whole batch (422), so the
# payload must always be valid.


def test_token_count_above_postgres_integer_is_dropped(spans):
    with start_span("llm_call", span_type="llm") as span:
        span.set_llm_usage(prompt_tokens=MAX_TOKEN_COUNT, completion_tokens=MAX_TOKEN_COUNT + 1)

    assert span.prompt_tokens == MAX_TOKEN_COUNT
    assert span.completion_tokens is None


@pytest.mark.parametrize("name", ["", "   ", None])
def test_empty_name_gets_default(spans, name):
    with start_span(name) as span:
        pass

    assert span.to_payload()["name"] == "unnamed"


def test_non_empty_name_is_kept(spans):
    with start_span("retrieve_docs") as span:
        pass

    assert span.to_payload()["name"] == "retrieve_docs"


@pytest.mark.parametrize("span_type", ["chain", "", None, ["llm"]])
def test_unknown_span_type_becomes_other(spans, span_type):
    with start_span("x", span_type=span_type) as span:
        pass

    assert span.to_payload()["span_type"] == "other"


@pytest.mark.parametrize("span_type", ["llm", "tool", "agent", "other"])
def test_known_span_type_is_kept(spans, span_type):
    with start_span("x", span_type=span_type) as span:
        pass

    assert span.to_payload()["span_type"] == span_type


def test_span_type_changed_after_start_is_still_checked(spans):
    with start_span("x", span_type="tool") as span:
        span.span_type = "bogus"
        span.name = ""

    payload = span.to_payload()
    assert payload["span_type"] == "other"
    assert payload["name"] == "unnamed"


@pytest.mark.parametrize(
    "metadata, expected",
    [
        ({"a": 1}, {"a": 1}),
        (None, None),
        ("text", {"value": "text"}),
        ({1, 2}, {"value": "{1, 2}"}),
    ],
)
def test_metadata_is_always_a_dict_or_none(spans, metadata, expected):
    with start_span("m") as span:
        span.metadata = metadata

    assert span.to_payload()["metadata"] == expected


def test_oversized_metadata_is_wrapped_and_bounded(spans):
    with start_span("m") as span:
        span.metadata = {"blob": "x" * 200_000}

    metadata = span.to_payload()["metadata"]
    assert set(metadata) == {"value"}
    assert metadata["value"].endswith("[truncated]")
    json.dumps(span.to_payload())
