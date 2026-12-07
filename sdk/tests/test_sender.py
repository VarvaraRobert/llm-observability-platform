import logging
import threading
import time
import httpx
import pytest
from observability.sender import MAX_BACKOFF, BackgroundSender
from observability.span_queue import BoundedQueue


# --- Puncte de adaptare la clasele reale din `observability` --------------------
class FakeSpan:
    """Dublură minimă: sender-ul folosește doar `trace_id` și `to_payload()`."""

    def __init__(self, trace_id: str, name: str = "span") -> None:
        self.trace_id = trace_id
        self.name = name

    def to_payload(self) -> dict:
        return {"trace_id": self.trace_id, "name": self.name}


def make_queue(maxlen: int = 1000) -> BoundedQueue:
    return BoundedQueue(maxlen)


def put(queue: BoundedQueue, span: FakeSpan) -> None:
    queue.put(span)
# --------------------------------------------------------------------------------


class Backend:
    """Backend fals: înregistrează cererile și răspunde printr-un handler."""

    def __init__(self, respond=None) -> None:
        self.requests: list[httpx.Request] = []
        self.respond = respond or (lambda request, n: httpx.Response(200))
        self._lock = threading.Lock()
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        with self._lock:
            self.requests.append(request)
            n = len(self.requests)
        return self.respond(request, n)

    def bodies(self) -> list[dict]:
        import json

        return [json.loads(r.content) for r in self.requests]


def wait_until(cond, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


@pytest.fixture
def senders():
    created: list[BackgroundSender] = []

    def build(queue, backend, **kwargs) -> BackgroundSender:
        kwargs.setdefault("retry_backoff", 0)
        s = BackgroundSender(
            queue,
            endpoint="http://backend.test",
            api_key="secret",
            transport=backend.transport,
            **kwargs,
        )
        created.append(s)
        return s

    yield build
    for s in created:
        s.stop(1)
        s.close()


def test_full_batch_is_sent_with_api_key(senders):
    q, backend = make_queue(), Backend()
    sender = senders(q, backend, batch_size=3, flush_interval=30)
    for i in range(3):
        put(q, FakeSpan("t1", f"s{i}"))
    sender.start()

    assert wait_until(lambda: len(backend.requests) == 1)
    req = backend.requests[0]
    assert req.url.path == "/v1/ingest"
    assert req.headers["X-API-Key"] == "secret"
    body = backend.bodies()[0]
    assert body["trace_id"] == "t1"
    assert [s["name"] for s in body["spans"]] == ["s0", "s1", "s2"]


def test_partial_batch_is_sent_after_flush_interval(senders):
    q, backend = make_queue(), Backend()
    sender = senders(q, backend, batch_size=100, flush_interval=1)
    put(q, FakeSpan("t1"))
    started = time.monotonic()
    sender.start()

    assert wait_until(lambda: len(backend.requests) == 1, timeout=3)
    assert time.monotonic() - started < 2.5


def test_two_traces_produce_two_requests(senders):
    q, backend = make_queue(), Backend()
    sender = senders(q, backend, batch_size=3, flush_interval=30)
    put(q, FakeSpan("a", "a1"))
    put(q, FakeSpan("b", "b1"))
    put(q, FakeSpan("a", "a2"))
    sender.start()

    assert wait_until(lambda: len(backend.requests) == 2)
    by_trace = {b["trace_id"]: b["spans"] for b in backend.bodies()}
    assert set(by_trace) == {"a", "b"}
    assert [s["name"] for s in by_trace["a"]] == ["a1", "a2"]
    assert [s["name"] for s in by_trace["b"]] == ["b1"]
    assert all(s["trace_id"] == "a" for s in by_trace["a"])


def test_503_then_200_is_exactly_two_attempts(senders):
    backend = Backend(lambda r, n: httpx.Response(503 if n == 1 else 200))
    q = make_queue()
    sender = senders(q, backend, batch_size=1, flush_interval=30)
    put(q, FakeSpan("t1"))
    sender.start()

    assert wait_until(lambda: len(backend.requests) == 2)
    time.sleep(0.2)
    assert len(backend.requests) == 2


def test_permanent_503_drops_batch_after_three_attempts_then_continues(senders):
    def respond(request, n):
        import json

        tid = json.loads(request.content)["trace_id"]
        return httpx.Response(503 if tid == "bad" else 200)

    backend = Backend(respond)
    q = make_queue()
    sender = senders(q, backend, batch_size=2, flush_interval=30, max_retries=2)
    put(q, FakeSpan("bad", "x1"))
    put(q, FakeSpan("bad", "x2"))
    put(q, FakeSpan("good", "y1"))
    put(q, FakeSpan("good", "y2"))
    sender.start()

    assert wait_until(lambda: len(backend.requests) == 4)
    time.sleep(0.2)
    traces = [b["trace_id"] for b in backend.bodies()]
    assert traces == ["bad", "bad", "bad", "good"]


@pytest.mark.parametrize("status", [400, 401, 404, 413, 422])
def test_non_retryable_status_is_single_attempt(senders, status):
    backend = Backend(lambda r, n: httpx.Response(status))
    q = make_queue()
    sender = senders(q, backend, batch_size=1, flush_interval=30, max_retries=5)
    put(q, FakeSpan("t1"))
    sender.start()

    assert wait_until(lambda: len(backend.requests) == 1)
    time.sleep(0.2)
    assert len(backend.requests) == 1


def test_429_is_retried(senders):
    backend = Backend(lambda r, n: httpx.Response(429 if n < 3 else 200))
    q = make_queue()
    sender = senders(q, backend, batch_size=1, flush_interval=30)
    put(q, FakeSpan("t1"))
    sender.start()

    assert wait_until(lambda: len(backend.requests) == 3)


def test_401_warns_only_once(senders, caplog):
    backend = Backend(lambda r, n: httpx.Response(401))
    q = make_queue()
    sender = senders(q, backend, batch_size=1, flush_interval=30)
    with caplog.at_level(logging.DEBUG, logger="observability"):
        sender.start()
        put(q, FakeSpan("t1"))
        assert wait_until(lambda: len(backend.requests) == 1)
        put(q, FakeSpan("t2"))
        assert wait_until(lambda: len(backend.requests) == 2)
        time.sleep(0.2)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1


@pytest.mark.parametrize("exc", [httpx.ConnectError("refused"), RuntimeError("boom")])
def test_transport_exceptions_do_not_kill_thread(senders, exc):
    def respond(request, n):
        if n <= 2:
            raise exc
        return httpx.Response(200)

    backend = Backend(respond)
    q = make_queue()
    sender = senders(q, backend, batch_size=1, flush_interval=30, max_retries=0)
    sender.start()
    put(q, FakeSpan("t1"))
    assert wait_until(lambda: len(backend.requests) == 1)
    put(q, FakeSpan("t2"))
    assert wait_until(lambda: len(backend.requests) == 2)

    assert sender._thread.is_alive()
    put(q, FakeSpan("t3"))  # backend-ul și-a revenit: lotul ajunge
    assert wait_until(lambda: len(backend.requests) == 3)
    assert sender._thread.is_alive()


def test_flush_drains_queue_and_returns_true(senders):
    q, backend = make_queue(), Backend()
    sender = senders(q, backend, batch_size=100, flush_interval=30)
    for i in range(250):
        put(q, FakeSpan("t1", f"s{i}"))

    assert sender.flush(2) is True
    assert q.drain(1000) == []
    assert sum(len(b["spans"]) for b in backend.bodies()) == 250


def test_flush_returns_false_within_timeout_when_backend_down(senders):
    def respond(request, n):
        raise httpx.ConnectError("refused")

    backend = Backend(respond)
    q = make_queue()
    sender = senders(q, backend, batch_size=1, flush_interval=30,
                     max_retries=10, retry_backoff=0.5)
    put(q, FakeSpan("t1"))

    started = time.monotonic()
    assert sender.flush(2) is False
    assert time.monotonic() - started < 3


def test_stop_returns_quickly_during_backoff(senders):
    backend = Backend(lambda r, n: httpx.Response(503))
    q = make_queue()
    sender = senders(q, backend, batch_size=1, flush_interval=30,
                     max_retries=5, retry_backoff=30)
    sender.start()
    thread = sender._thread
    put(q, FakeSpan("t1"))
    assert wait_until(lambda: len(backend.requests) >= 1)  # acum e în backoff

    started = time.monotonic()
    sender.stop(5)
    assert time.monotonic() - started < 1
    assert not thread.is_alive()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"batch_size": 0}, {"batch_size": 1001},
        {"flush_interval": 0.5}, {"flush_interval": 61},
        {"max_retries": -1}, {"max_retries": 11},
        {"retry_backoff": -0.1},
        {"batch_size": True}, {"max_retries": False}, {"flush_interval": True},
        {"retry_backoff": float("nan")}, {"flush_interval": float("inf")},
    ],
)
def test_invalid_config_raises_value_error(kwargs):
    with pytest.raises(ValueError):
        BackgroundSender(make_queue(), endpoint="http://x", api_key="k", **kwargs)


# --- corrections: stop while idle, flush deadline, rejected traces, backoff cap


def test_stop_while_idle_returns_quickly(senders):
    q, backend = make_queue(), Backend()
    sender = senders(q, backend, batch_size=100, flush_interval=30)
    sender.start()
    thread = sender._thread
    time.sleep(0.1)  # the thread is now waiting for items

    started = time.monotonic()
    sender.stop(5)
    assert time.monotonic() - started < 1
    assert not thread.is_alive()


def test_flush_request_timeout_follows_deadline(senders):
    q, backend = make_queue(), Backend()
    sender = senders(q, backend, batch_size=100, flush_interval=30)
    put(q, FakeSpan("t1"))

    assert sender.flush(1) is True
    timeouts = backend.requests[0].extensions["timeout"]
    assert 0 < timeouts["read"] <= 1


def test_flush_continues_after_rejected_trace(senders):
    import json

    def respond(request, n):
        tid = json.loads(request.content)["trace_id"]
        return httpx.Response(422 if tid == "bad" else 200)

    backend = Backend(respond)
    q = make_queue()
    sender = senders(q, backend, batch_size=1, flush_interval=30)
    for tid in ["bad", "good1", "good2"]:
        put(q, FakeSpan(tid))

    assert sender.flush(2) is True
    assert len(q) == 0
    assert [b["trace_id"] for b in backend.bodies()] == ["bad", "good1", "good2"]


def test_unserializable_trace_is_dropped_and_others_still_sent(senders):
    class BrokenSpan(FakeSpan):
        def to_payload(self):
            raise RuntimeError("cannot serialize")

    q, backend = make_queue(), Backend()
    sender = senders(q, backend, batch_size=100, flush_interval=30)
    put(q, BrokenSpan("broken"))
    put(q, FakeSpan("ok"))

    assert sender.flush(2) is True
    assert [b["trace_id"] for b in backend.bodies()] == ["ok"]


def test_retry_backoff_is_capped(senders):
    backend = Backend(lambda r, n: httpx.Response(503))
    q = make_queue()
    sender = senders(q, backend, batch_size=1, flush_interval=30,
                     max_retries=5, retry_backoff=10)
    delays = []

    class RecordingStop:
        def wait(self, delay):
            delays.append(delay)
            return False  # not stopping

        def is_set(self):
            return False

    sender._stop = RecordingStop()
    assert sender._post_group("t1", [FakeSpan("t1")], deadline=None) == "unavailable"
    assert len(backend.requests) == 6
    assert delays == [10, 20, MAX_BACKOFF, MAX_BACKOFF, MAX_BACKOFF]


def test_close_is_safe_to_call_twice(senders):
    sender = senders(make_queue(), Backend())
    sender.close()
    sender.close()
