"""Background sender: drains the span queue and posts batches to /v1/ingest.

Covers Req 2.2 (batching by size or interval), 2.3 (backend unreachable),
2.5 (bounded retries, then discard), 2.6 (no error reaches the host) and
2.7 (API key on every request).
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from typing import TYPE_CHECKING, Literal

import httpx

if TYPE_CHECKING:
    from observability.span import SpanData
    from observability.span_queue import BoundedQueue

logger = logging.getLogger("observability")

_INGEST_PATH = "/v1/ingest"
_NON_RETRYABLE = frozenset({400, 401, 404, 413, 422})

REQUEST_TIMEOUT = 10.0  # seconds per HTTP request when no deadline applies
MAX_BACKOFF = 30.0  # seconds; caps retry_backoff * 2**attempt
IDLE_TICK = 0.2  # seconds; how often a waiting sender checks for stop()

# Result of sending one trace's spans:
#   sent        - the backend accepted them
#   dropped     - rejected (4xx) or not serializable; resending would fail again
#   unavailable - backend unreachable, retries exhausted, deadline passed or stopping
Outcome = Literal["sent", "dropped", "unavailable"]


def _require_int(name: str, value: object, low: int, high: int) -> int:
    # bool is a subclass of int, so True would otherwise pass as 1.
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{name} must be an int in {low}..{high}, got {value!r}")
    return value


def _require_number(name: str, value: object, low: float, high: float | None = None) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < low
        or (high is not None and value > high)
    ):
        limits = f"{low}..{high}" if high is not None else f">= {low}"
        raise ValueError(f"{name} must be a finite number {limits}, got {value!r}")
    return float(value)


class BackgroundSender:
    def __init__(
        self,
        queue: "BoundedQueue[SpanData]",
        *,
        endpoint: str,
        api_key: str,
        batch_size: int = 100,
        flush_interval: float = 5.0,
        max_retries: int = 3,
        retry_backoff: float = 0.5,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._batch_size = _require_int("batch_size", batch_size, 1, 1000)
        self._flush_interval = _require_number("flush_interval", flush_interval, 1, 60)
        self._max_retries = _require_int("max_retries", max_retries, 0, 10)
        self._retry_backoff = _require_number("retry_backoff", retry_backoff, 0)

        self._queue = queue
        self._api_key = api_key
        self._client = httpx.Client(base_url=endpoint, transport=transport, timeout=REQUEST_TIMEOUT)
        self._stop = threading.Event()
        self._lock = threading.Lock()  # one "drain + send" at a time (thread or flush)
        self._thread: threading.Thread | None = None
        self._warned_unauthorized = False

    # ------------------------------------------------------------------ API

    def start(self) -> None:
        """Start the daemon thread (no-op if it is already running)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="observability-sender", daemon=True)
        self._thread.start()

    def flush(self, timeout: float) -> bool:
        """Send everything queued now, within `timeout` seconds. Never raises.

        Traces the backend rejects (4xx) are dropped and logged, and flushing
        continues with the rest. Returns True if the queue was emptied with the
        backend reachable; False if the backend was unavailable or the deadline
        passed first. Spans not yet drained stay in the queue.
        """
        try:
            timeout = max(0.0, float(timeout))
            deadline = time.monotonic() + timeout
            if not self._lock.acquire(timeout=timeout):
                return False
            try:
                while time.monotonic() < deadline:
                    batch = self._queue.drain(self._batch_size)
                    if not batch:
                        return True
                    if self._send_batch(batch, deadline) == "unavailable":
                        return False
                return len(self._queue) == 0
            finally:
                self._lock.release()
        except Exception:
            logger.debug("flush failed", exc_info=True)
            return False

    def stop(self, timeout: float) -> None:
        """Stop the thread. An idle wait or a retry backoff ends within ~IDLE_TICK. Never raises."""
        try:
            self._stop.set()
            thread = self._thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout)
                if not thread.is_alive():
                    self._thread = None
        except Exception:
            logger.debug("stop failed", exc_info=True)

    def close(self) -> None:
        """Close the HTTP client. Call after flush() and stop(). Never raises."""
        try:
            self._client.close()
        except Exception:
            logger.debug("closing the HTTP client failed", exc_info=True)

    # ------------------------------------------------------------- internals

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._wait_for_batch()
                if self._stop.is_set():
                    break
                with self._lock:
                    batch = self._queue.drain(self._batch_size)
                    if batch:
                        self._send_batch(batch, deadline=None)
            except Exception:
                logger.debug("sender loop error", exc_info=True)
                # Avoid a tight loop if the same error repeats immediately.
                self._stop.wait(0.1)

    def _wait_for_batch(self) -> None:
        """Return when a full batch is queued, flush_interval passes, or stop() is called.

        Waits in short ticks because the queue's condition is not woken by stop().
        """
        deadline = time.monotonic() + self._flush_interval
        while not self._stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if self._queue.wait_for_items(self._batch_size, min(remaining, IDLE_TICK)):
                return

    def _send_batch(self, batch: list["SpanData"], deadline: float | None) -> Outcome:
        """Post one request per trace. Returns the worst outcome across the traces."""
        groups: dict[str, list[SpanData]] = {}
        for span in batch:
            groups.setdefault(span.trace_id, []).append(span)

        outcomes = [self._post_group(trace_id, spans, deadline) for trace_id, spans in groups.items()]
        if "unavailable" in outcomes:
            return "unavailable"
        if "dropped" in outcomes:
            return "dropped"
        return "sent"

    def _request_timeout(self, deadline: float | None) -> float | None:
        """Per-request timeout; None if the deadline has already passed.

        httpx applies the timeout to each phase (connect, write, read), so one
        request can take somewhat longer than this value in the worst case.
        """
        if deadline is None:
            return REQUEST_TIMEOUT
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        return max(0.1, min(REQUEST_TIMEOUT, remaining))

    def _post_group(self, trace_id: str, spans: list["SpanData"], deadline: float | None) -> Outcome:
        # Serialize here, inside a try: one bad span must not lose the whole batch.
        try:
            payload = {"trace_id": trace_id, "spans": [s.to_payload() for s in spans]}
            body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        except Exception:
            logger.debug("could not serialize trace %s; dropping it", trace_id, exc_info=True)
            return "dropped"

        headers = {"X-API-Key": self._api_key, "Content-Type": "application/json"}
        attempts = 1 + self._max_retries

        for attempt in range(attempts):
            request_timeout = self._request_timeout(deadline)
            if request_timeout is None:
                return "unavailable"
            try:
                response = self._client.post(
                    _INGEST_PATH, content=body.encode("utf-8"), headers=headers, timeout=request_timeout
                )
            except httpx.TransportError as exc:
                logger.debug("transport error (attempt %d/%d): %r", attempt + 1, attempts, exc)
            except Exception:
                logger.debug("unexpected error sending trace %s", trace_id, exc_info=True)
                return "unavailable"
            else:
                status = response.status_code
                if 200 <= status < 300:
                    return "sent"
                if status == 401:
                    if not self._warned_unauthorized:
                        self._warned_unauthorized = True
                        logger.warning("observability: API key rejected (401); dropping spans")
                    return "dropped"
                if status in _NON_RETRYABLE or not (status == 429 or status >= 500):
                    logger.debug("non-retryable status %d for trace %s; dropping it", status, trace_id)
                    return "dropped"
                logger.debug("retryable status %d (attempt %d/%d)", status, attempt + 1, attempts)

            if attempt == attempts - 1:
                break
            delay = min(self._retry_backoff * (2**attempt), MAX_BACKOFF)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return "unavailable"
                delay = min(delay, remaining)
            if self._stop.wait(delay):  # stop() was called
                return "unavailable"

        logger.debug("giving up on trace %s after %d attempts", trace_id, attempts)
        return "unavailable"
