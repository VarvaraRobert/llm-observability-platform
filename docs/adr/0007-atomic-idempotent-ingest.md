# ADR 0007: atomic, idempotent ingest

Status: Accepted

## Context

The SDK retries failed batches, so the same span can arrive more than once.
Spans of one trace can arrive in several batches, in any order. A partial write
would leave a broken trace (Req 3.6), and a duplicate span must not be stored
twice (Req 3.10).

## Decision

- IDs come from the SDK (ADR 0001), and spans have the primary key
  `(trace_id, span_id)`.
- Each ingest request runs in one transaction, and all validation finishes
  before anything is written.
- The trace row is written with `INSERT ... ON CONFLICT (trace_id) DO UPDATE`,
  widening `start_time` and `end_time` with `LEAST`/`GREATEST`. A
  `WHERE traces.project_id = excluded.project_id` guard makes a trace owned by
  another project return no row; the request is then rolled back and answered
  with 404.
- Spans are written with `INSERT ... ON CONFLICT DO NOTHING RETURNING`, so the
  first write of a span wins. The response reports how many spans were stored
  and how many were ignored as duplicates.
- Trace status is not stored; it is derived from the stored spans.

## Consequences

- Retries are safe, and a trace never ends up half-written.
- Concurrent batches are resolved by the database, so there is no race between
  a read and a write in Python.
- A stored span never changes: a duplicate with different content is ignored.
- Known limitation: a span re-sent with different times can widen the trace's
  time range even though the span itself is ignored. Identical retries, the
  normal case, change nothing.
- `ON CONFLICT` ties the ingest path to PostgreSQL.

## Alternatives considered

- Checking for existing rows in Python and then inserting: two concurrent
  requests can both pass the check.
- Overwriting on conflict (last write wins): a retry carrying old data would
  replace newer data.
- Server-generated IDs: a retried batch would be stored twice.
- One transaction per span: a failure would leave a partial trace.
