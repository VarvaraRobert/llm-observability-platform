# ADR 0001: SDK-generated IDs

Status: Accepted

## Context

The SDK sends spans in batches and retries failed batches, so the backend can
receive the same span more than once. Spans of one trace can also arrive in
different batches, and a child span may be sent before its parent. The backend
needs a stable key to recognise a span it has already stored, and a child needs
its parent's ID before the parent has been sent.

## Decision

The SDK generates every trace ID and span ID as a UUIDv4 string
(`str(uuid.uuid4())`) when the trace or span starts. The backend stores them as
sent: `traces.trace_id` is the primary key, and spans use the composite key
`(trace_id, span_id)`. The backend only requires both to be non-empty strings.

## Consequences

- Retries and overlapping batches are idempotent; see ADR 0007.
- A child span carries its `parent_span_id` without waiting for the server.
- The backend trusts client-supplied IDs. `trace_id` is unique across all
  projects, so a collision with another project's trace is rejected with 404
  instead of being merged.
- Random IDs carry no ordering; trace lists are ordered by `start_time`.

## Alternatives considered

- Server-generated IDs: a retried batch would get new IDs and be stored twice,
  and a child could not reference a parent before the server replied.
- Content hashes as IDs: two identical calls would collide.
- Time-ordered IDs (UUIDv7, ULID): better index locality, but not in the
  Python 3.12 standard library, and ordering already comes from `start_time`.
