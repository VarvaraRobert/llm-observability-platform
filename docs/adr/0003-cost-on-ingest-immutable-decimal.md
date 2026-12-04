# ADR 0003: cost on ingest, immutable (decimal)

Status: Accepted

## Context

Span cost is token count times a per-token price. Prices are tiny (for example
0.0000025) and are summed over many spans, so binary floating point would
drift (Req 4.1). Prices change over time, and Req 4.6 says new prices apply to
spans ingested after the change while earlier spans keep their cost.

## Decision

The backend computes each span's cost once, at ingest, from the configured
price table (a JSON file named by `PRICE_TABLE_PATH`), using
`decimal.Decimal`. The result is stored in `spans.cost` as `NUMERIC(20,10)`
together with a `price_unknown` flag, and is never recomputed.

- Only `llm` spans are priced; every other span type costs 0.
- A model missing from the price table costs 0 and sets `price_unknown`.
- A span without a model or without both token counts costs 0.
- Trace cost is the sum of the stored span costs.

## Consequences

- Sums are exact, and stored costs stay the same when prices change.
- Queries do not need the price table.
- A wrong price cannot be corrected for past spans without a manual backfill.
- The price table is loaded once per process, so a price change takes effect
  after the backend restarts.
- `price_unknown` spans add 0, so a trace total can understate the real cost.
  The dashboard shows "unknown price" for them.
- Costs are stored with 10 decimal places.

## Alternatives considered

- Computing cost at query time: past costs would change whenever a price is
  edited, which breaks Req 4.6.
- Floats: rounding drift in sums.
- Versioned price tables with recomputation: more machinery than the MVP needs.
- Computing cost in the SDK: every client would need the price table, and
  clients could send any cost they like.
