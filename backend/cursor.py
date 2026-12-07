"""Opaque keyset cursor for the trace list (``GET /v1/traces``).

The trace list is ordered by ``(start_time DESC, trace_id DESC)``. A cursor is
the position of the last row of the previous page in that order. The next page
is the rows strictly after that position::

    start_time < st OR (start_time = st AND trace_id < id)

This module only encodes and decodes the position; the query that applies it
lives in the query router.

Token format: compact JSON ``{"st": <ISO 8601 with offset, microsecond
precision>, "id": <trace_id>}``, UTF-8 encoded, then base64url without ``=``
padding. Clients must treat the token as opaque.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from datetime import datetime
from typing import Any

from backend.errors import ApiError

# Tokens longer than this are rejected before any decoding work. 1024 base64
# characters carry 768 bytes of JSON, leaving about 700 bytes for the trace id.
MAX_CURSOR_LENGTH = 1024

INVALID_CURSOR_CODE = "invalid_cursor"
_INVALID_CURSOR_MESSAGE = "cursor is malformed or not a valid continuation token"

_START_TIME_KEY = "st"
_TRACE_ID_KEY = "id"
_EXPECTED_KEYS = frozenset({_START_TIME_KEY, _TRACE_ID_KEY})

# base64url alphabet with optional trailing padding. Checked explicitly because
# the stdlib decoder either discards unknown characters or, with altchars,
# still accepts the standard "+" and "/" characters.
_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]*={0,2}")


def _is_aware(value: datetime) -> bool:
    return value.tzinfo is not None and value.tzinfo.utcoffset(value) is not None


def encode_cursor(start_time: datetime, trace_id: str) -> str:
    """Encode the position ``(start_time, trace_id)`` as an opaque cursor.

    Raises ``ValueError`` for a naive ``start_time``, an empty ``trace_id``, or
    a ``trace_id`` so long that the token would exceed ``MAX_CURSOR_LENGTH``
    (and so be rejected by :func:`decode_cursor`).
    """
    if not _is_aware(start_time):
        raise ValueError("start_time must be timezone-aware")
    if not trace_id:
        raise ValueError("trace_id must be a non-empty string")

    payload = {
        _START_TIME_KEY: start_time.isoformat(timespec="microseconds"),
        _TRACE_ID_KEY: trace_id,
    }
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    token = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    if len(token) > MAX_CURSOR_LENGTH:
        raise ValueError(
            f"trace_id is too long to encode in a cursor of at most {MAX_CURSOR_LENGTH} characters"
        )
    return token


def decode_cursor(token: str) -> tuple[datetime, str]:
    """Decode a cursor produced by :func:`encode_cursor`.

    Returns the timezone-aware ``start_time`` and the ``trace_id``. Tokens are
    accepted with or without ``=`` padding. Any malformed token raises
    ``ApiError(400, "invalid_cursor", ...)``; the message never echoes the token.
    """
    if not isinstance(token, str) or len(token) > MAX_CURSOR_LENGTH:
        raise _invalid()
    if _TOKEN_PATTERN.fullmatch(token) is None:
        raise _invalid()

    body = token.rstrip("=")
    padded = body + "=" * (-len(body) % 4)
    try:
        raw = base64.b64decode(padded, altchars=b"-_", validate=True)
        text = raw.decode("utf-8")
        payload = json.loads(text, object_pairs_hook=_reject_duplicate_keys)
    except (binascii.Error, ValueError):
        # UnicodeDecodeError and json.JSONDecodeError are ValueError subclasses.
        raise _invalid() from None

    if not isinstance(payload, dict) or payload.keys() != _EXPECTED_KEYS:
        raise _invalid()

    start_time_text = payload[_START_TIME_KEY]
    trace_id = payload[_TRACE_ID_KEY]
    if type(start_time_text) is not str or type(trace_id) is not str or not trace_id:
        raise _invalid()

    try:
        start_time = datetime.fromisoformat(start_time_text)
    except ValueError:
        raise _invalid() from None
    if not _is_aware(start_time):
        raise _invalid()

    return start_time, trace_id


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in cursor payload")
        result[key] = value
    return result


def _invalid() -> ApiError:
    return ApiError(400, INVALID_CURSOR_CODE, _INVALID_CURSOR_MESSAGE)
