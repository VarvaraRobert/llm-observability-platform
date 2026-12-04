from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

# Backend rejects the whole batch (413) when one field exceeds 64 KB.
# Keep a margin below that limit.
MAX_FIELD_BYTES = 60_000
TRUNCATION_MARKER = "...[truncated]"


def new_id() -> str:
    """Return a new UUIDv4 as a string (used for trace ids and span ids)."""
    return str(uuid.uuid4())


def utcnow() -> datetime:
    """Timezone-aware UTC now. Never use datetime.utcnow() (naive -> 422)."""
    return datetime.now(timezone.utc)


def _json_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"))


def _safe_repr(value: Any) -> str:
    try:
        return repr(value)
    except Exception:
        try:
            return f"<unrepresentable {type(value).__name__}>"
        except Exception:
            return "<unrepresentable>"


def _truncate_text(text: str, limit: int) -> str:
    """Cut text so that its JSON encoding fits in `limit` bytes."""
    data = text.encode("utf-8")
    cut = max(limit - len(TRUNCATION_MARKER.encode("utf-8")), 0)
    while True:
        # errors="ignore" drops a multi-byte character split by the cut.
        candidate = data[:cut].decode("utf-8", errors="ignore") + TRUNCATION_MARKER
        # JSON escaping (quotes, backslashes, control chars) can make the
        # encoded string longer than the raw bytes, so check and shrink.
        if cut == 0 or _json_size(candidate) <= limit:
            return candidate
        cut = int(cut * 0.9)


def to_json_safe(value: Any, limit: int = MAX_FIELD_BYTES) -> Any:
    """Return a JSON-compatible snapshot of `value`, at most `limit` bytes.

    - JSON-serializable values come back as their decoded JSON (a snapshot,
      so later mutation of the original object does not change the span).
    - Anything else falls back to repr().
    - Values whose JSON is larger than `limit` become a truncated string.
    Never raises.
    """
    if value is None:
        return None
    try:
        try:
            encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        except Exception:
            text = _safe_repr(value)
            if _json_size(text) <= limit:
                return text
            return _truncate_text(text, limit)

        if len(encoded.encode("utf-8")) <= limit:
            return json.loads(encoded)
        if isinstance(value, str):
            return _truncate_text(value, limit)
        return _truncate_text(encoded, limit)
    except Exception:
        return "<unserializable>"


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:  # defensive: never send a naive timestamp
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


MAX_TOKEN_COUNT = 2**31 - 1

def _as_token_count(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        count = int(value)
    except Exception:
        return None
    return count if 0 <= count <= MAX_TOKEN_COUNT else None


SPAN_TYPES = frozenset({"llm", "tool", "agent", "other"})
DEFAULT_SPAN_NAME = "unnamed"

def _payload_name(name: Any) -> str:
    try:
        text = "" if name is None else str(name)
    except Exception:
        text = ""
    return text if text.strip() else DEFAULT_SPAN_NAME

def _payload_span_type(span_type: Any) -> str:
    # isinstance first: `["llm"] in SPAN_TYPES` raises TypeError (unhashable).
    return span_type if isinstance(span_type, str) and span_type in SPAN_TYPES else "other"

def _payload_metadata(value: Any) -> dict | None:
    safe = to_json_safe(value)
    if safe is None or isinstance(safe, dict):
        return safe
    return {"value": safe}   # repr fallback or truncated string


@dataclass
class SpanData:
    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str
    span_type: str  # "llm" | "tool" | "agent" | "other"
    start_time: datetime  # timezone-aware, UTC
    end_time: datetime | None = None
    status: str = "success"
    input: Any = None
    output: Any = None
    error: str | None = None
    model: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    metadata: dict | None = None

    def set_llm_usage(
        self,
        model: Any = None,
        prompt_tokens: Any = None,
        completion_tokens: Any = None,
    ) -> None:
        """Record LLM fields that were reported; missing/invalid ones stay None.

        Never raises (Req 1.8).
        """
        try:
            if model is not None:
                self.model = str(model)
            tokens = _as_token_count(prompt_tokens)
            if tokens is not None:
                self.prompt_tokens = tokens
            tokens = _as_token_count(completion_tokens)
            if tokens is not None:
                self.completion_tokens = tokens
        except Exception:
            pass

    def to_payload(self) -> dict:
        """One span as sent in POST /v1/ingest."""
        return {
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "name": _payload_name(self.name),
            "span_type": _payload_span_type(self.span_type),
            "start_time": _iso(self.start_time),
            "end_time": _iso(self.end_time),
            "status": self.status,
            "input": to_json_safe(self.input),
            "output": to_json_safe(self.output),
            "error": self.error,
            "model": self.model,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "metadata": _payload_metadata(self.metadata),
        }
