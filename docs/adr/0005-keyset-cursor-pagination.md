# ADR 0005: keyset cursor pagination

Status: Accepted

## Context

`GET /v1/traces` returns a project's traces newest first, at most 100 per
page (default 50), with a continuation token when more traces remain
(Req 5.1). A request with that token must return the next page after the
position it marks (Req 5.11). Traces keep arriving while a user pages
through the list. Pages must stay stable under these inserts: no trace
repeated on the next page and none skipped because rows were added in front
of it.

## Decision

The list uses keyset pagination over the trace row's
`(start_time DESC, trace_id DESC)`.

- `traces.start_time` is kept equal to the earliest span start at ingest.
  `trace_id` breaks ties, so the order is total.
- The next page is the rows strictly after the last row of the current page,
  written as a row comparison:
  `(traces.start_time, traces.trace_id) < (:st, :id)`.
- The query fetches `limit + 1` rows. If the extra row exists, the response
  carries `next_cursor` for the last returned row; otherwise `next_cursor`
  is `null`.
- The cursor is an opaque token: compact JSON `{"st", "id"}` encoded as
  base64url without padding (`backend/cursor.py`). Clients must not parse it.
- The cursor holds only the position. It does not carry the `status`, `from`
  and `to` filters, so clients resend the same filters with every cursor.
- The index `ix_traces_project_start_time` on
  `(project_id, start_time DESC, trace_id DESC)` serves the scoping, ordering
  and cursor condition. Per-row status, cost and span count come from one
  aggregate query over the page's trace ids.

## Consequences

- A page costs the same however deep the client has paged.
- Traces ingested after the first page was read never shift later pages.
  A new trace that sorts before the cursor is not shown until the client
  starts again from the first page.
- A later ingest batch can move a trace's start time earlier. Such a trace
  can then appear again on a later page.
- There are no page numbers and no jumping to page N; clients can only move
  forward from a cursor.
- The response has no total count.
- A malformed or tampered cursor gives 400 `invalid_cursor`.
- Tokens are limited to 1024 characters, which bounds a `trace_id` to about
  700 bytes. Ingest does not enforce that bound yet, so a longer id on a page
  boundary cannot be encoded as a cursor.
- Changing filters while keeping a cursor continues from that position under
  the new filters. That is not an error, but it is rarely what a client wants.

## Alternatives considered

- OFFSET/LIMIT: inserts in front of the offset repeat or skip rows between
  pages, and deep pages scan and discard every earlier row.
- A cursor on `start_time` alone: traces sharing a start time would be
  skipped or repeated at a page boundary.
- Server-side cursor sessions: the backend would hold state per client and
  need expiry, which a stateless token avoids.
