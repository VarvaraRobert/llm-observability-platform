from __future__ import annotations

import functools
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from typing import Any, Callable, Iterator, TypeVar

from .span import SpanData, new_id, to_json_safe, utcnow

T = TypeVar("T")

_active_trace_id: ContextVar[str | None] = ContextVar("lop_trace_id", default=None)
_active_span: ContextVar[SpanData | None] = ContextVar("lop_span", default=None)

MAX_ERROR_CHARS = 4_000


def _noop_sink(span: SpanData) -> None:
    pass


_sink: Callable[[SpanData], None] = _noop_sink


def set_span_sink(sink: Callable[[SpanData], None] | None) -> None:
    """Replace the function that receives finished spans (None = drop them).

    Until the queue (10.1) exists, this is where finished spans go.
    """
    global _sink
    _sink = sink if sink is not None else _noop_sink


def current_span() -> SpanData | None:
    return _active_span.get()


def current_trace_id() -> str | None:
    return _active_trace_id.get()


def _describe_error(exc: BaseException) -> str:
    try:
        message = str(exc)
    except Exception:
        message = ""
    name = type(exc).__name__
    text = f"{name}: {message}" if message else name
    return text[:MAX_ERROR_CHARS]


def _finish(span: SpanData) -> None:
    """Close the span and hand it to the sink. Never raises."""
    try:
        span.end_time = utcnow()
        span.input = to_json_safe(span.input)
        span.output = to_json_safe(span.output)
        span.metadata = to_json_safe(span.metadata)
    except Exception:
        pass
    try:
        _sink(span)
    except Exception:
        pass


def _reset(var: ContextVar, token: Any) -> None:
    try:
        var.reset(token)
    except (ValueError, RuntimeError):
        # Token from another Context (e.g. a generator resumed in a different
        # task) or already used. Nothing safe to restore here; never raise.
        pass


@contextmanager
def start_span(
    name: str, span_type: str = "other", input: Any = None
) -> Iterator[SpanData]:
    """Open a span, make it the active one, and emit it to the sink on exit.

    Works the same inside sync and async functions: each asyncio task has
    its own copy of the context, so concurrent tasks do not see each other's
    spans.
    """
    trace_id = _active_trace_id.get()
    parent = _active_span.get()
    if trace_id is None:
        trace_id = new_id()
        parent_span_id = None
    else:
        parent_span_id = parent.span_id if parent is not None else None

    span = SpanData(
        trace_id=trace_id,
        span_id=new_id(),
        parent_span_id=parent_span_id,
        name=name,
        span_type=span_type,
        start_time=utcnow(),
        # Snapshot now: the host function may mutate its arguments later.
        input=to_json_safe(input),
    )

    trace_token = _active_trace_id.set(trace_id)
    span_token = _active_span.set(span)
    try:
        yield span
    except BaseException as exc:  # includes asyncio.CancelledError
        try:
            span.status = "error"
            span.error = _describe_error(exc)
        except Exception:
            pass
        raise  # same object, same traceback
    finally:
        _reset(_active_span, span_token)
        _reset(_active_trace_id, trace_token)
        _finish(span)


def wrap_context(fn: Callable[..., T]) -> Callable[..., T]:
    """Carry the current trace/span into threading.Thread or an executor.

    The context is captured when wrap_context() is called (in the parent
    thread). Each call of the returned function runs in a fresh copy of that
    snapshot, because one Context cannot be entered from two threads at once.

        threading.Thread(target=wrap_context(work)).start()
        executor.submit(wrap_context(work), arg)
    """
    captured = copy_context()

    @functools.wraps(fn)
    def runner(*args: Any, **kwargs: Any) -> T:
        return captured.copy().run(fn, *args, **kwargs)

    return runner