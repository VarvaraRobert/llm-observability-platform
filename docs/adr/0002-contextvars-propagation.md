# ADR 0002: contextvars propagation

Status: Accepted

## Context

The decorator and the LLM wrapper must know the active span to set
`parent_span_id` (Req 1.4) without the developer passing it around. Host
applications mix plain functions, asyncio and threads (Req 1.10). Concurrent
asyncio tasks share one thread, so a global or thread-local variable would mix
up their spans.

## Decision

The active trace ID and the active span live in two `contextvars.ContextVar`s.
`start_span` sets them and restores the previous values with `reset(token)` in
a `finally` block. asyncio copies the context into every task, and
`asyncio.to_thread` copies it into the worker thread. `threading.Thread` and
`ThreadPoolExecutor.submit` do not, so the SDK provides `wrap_context(fn)`: it
captures the context when called and runs each invocation in a fresh copy of
it, so one wrapped function can run in several threads at once.

## Consequences

- Parents are correct in sync code, async code and `asyncio.to_thread` with no
  changes to the host code.
- A plain thread that is not wrapped with `wrap_context` starts a new trace.
  This must be documented for users.
- If a span ends in a different context than the one it started in, its token
  cannot be reset. The SDK ignores that error instead of raising into the host.

## Alternatives considered

- Thread-local storage: wrong for concurrent asyncio tasks on one thread.
- Passing a context object explicitly: correct, but every instrumented
  function would need an extra parameter.
- A global span stack: wrong under any concurrency.
- The OpenTelemetry context API: adds a dependency and more than the MVP needs.
