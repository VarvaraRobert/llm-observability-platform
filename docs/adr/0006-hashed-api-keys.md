# ADR 0006: hashed API keys

Status: Accepted

## Context

Each project has one API key, sent in the `X-API-Key` header on every ingest
and query request. If the database leaked, the stored keys must not be usable,
and Req 6.1 forbids storing the raw key. Checking a key happens on every
request, so it must be one fast indexed lookup.

## Decision

- A key is `lop_` followed by `secrets.token_urlsafe(32)`, about 256 random
  bits.
- Only the SHA-256 hex digest of the whole key, prefix included, is stored, in
  `projects.api_key_hash` with a UNIQUE index.
- On each request the presented key is hashed and the project is looked up by
  that hash.
- A missing key returns 401 `missing_credentials`; an unknown key returns 401
  `invalid_credentials` with a generic message that does not say whether the
  key or the project is the problem. The raw key is never logged.
- The Admin CLI shows a new raw key once, at creation.

## Consequences

- A database leak does not expose usable keys.
- A lost key cannot be recovered, only replaced (the `rotate-key` command).
- A fast hash without a salt is acceptable only because keys are long random
  values, not passwords chosen by people. Guessing a 256-bit key is not
  feasible.
- The `lop_` prefix helps secret scanners recognise a leaked key.

## Alternatives considered

- Storing keys in plain text: a leak would give full access to every project.
- bcrypt or argon2: slow by design on every request, and a salted hash cannot
  be found with a direct index lookup.
- HMAC with a server-side secret (pepper): stronger against a database-only
  leak, but adds a secret to manage. Possible later.
