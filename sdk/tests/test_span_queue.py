import threading
import time

import pytest

from observability.span_queue import (
    DEFAULT_CAPACITY,
    MAX_CAPACITY,
    MIN_CAPACITY,
    BoundedQueue,
)


# --- capacity -------------------------------------------------------------

@pytest.mark.parametrize("bad", [MIN_CAPACITY - 1, MAX_CAPACITY + 1, 0, -5])
def test_capacity_out_of_range_rejected(bad):
    with pytest.raises(ValueError):
        BoundedQueue(bad)


@pytest.mark.parametrize("bad", [True, False, 100.0, "100", None])
def test_capacity_wrong_type_rejected(bad):
    with pytest.raises(ValueError):
        BoundedQueue(bad)


@pytest.mark.parametrize("ok", [MIN_CAPACITY, MAX_CAPACITY])
def test_capacity_bounds_accepted(ok):
    assert BoundedQueue(ok).capacity == ok


def test_default_capacity():
    assert BoundedQueue().capacity == DEFAULT_CAPACITY == 10_000


# --- ordering and draining -----------------------------------------------

def test_drain_is_fifo():
    q = BoundedQueue(100)
    for i in range(10):
        q.put(i)
    assert q.drain(10) == list(range(10))
    assert len(q) == 0


def test_full_queue_drops_oldest():
    q = BoundedQueue(100)
    for i in range(250):
        q.put(i)
    assert len(q) == 100
    assert q.dropped == 150
    assert q.drain(1_000) == list(range(150, 250))


def test_drain_partial_leaves_rest():
    q = BoundedQueue(100)
    for i in range(25):
        q.put(i)
    assert q.drain(10) == list(range(10))
    assert len(q) == 15
    assert q.drain(100) == list(range(10, 25))


def test_drain_empty_returns_empty_list():
    q = BoundedQueue(100)
    assert q.drain(10) == []
    assert q.dropped == 0


def test_drain_non_positive_returns_empty():
    q = BoundedQueue(100)
    q.put("a")
    assert q.drain(0) == []
    assert q.drain(-1) == []
    assert len(q) == 1


# --- threads -------------------------------------------------------------

def _fill_from_threads(q, threads=4, per_thread=1_000):
    start = threading.Barrier(threads)

    def producer(tid):
        start.wait()
        for i in range(per_thread):
            q.put((tid, i))

    workers = [threading.Thread(target=producer, args=(t,)) for t in range(threads)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()


def test_concurrent_puts_no_loss_when_room():
    q = BoundedQueue(MAX_CAPACITY)
    _fill_from_threads(q)
    assert len(q) == 4_000
    assert q.dropped == 0
    items = q.drain(10_000)
    assert len(set(items)) == 4_000
    # each producer's items keep their relative order
    for tid in range(4):
        seq = [i for t, i in items if t == tid]
        assert seq == list(range(1_000))


def test_concurrent_puts_drop_when_full():
    q = BoundedQueue(100)
    _fill_from_threads(q)
    assert len(q) == 100
    assert q.dropped == 3_900


# --- wait_for_items ------------------------------------------------------

def test_wait_for_items_wakes_when_enough_arrive():
    q = BoundedQueue(100)

    def producer():
        time.sleep(0.02)
        for i in range(5):
            q.put(i)

    t = threading.Thread(target=producer)
    t.start()
    assert q.wait_for_items(5, timeout=2.0) is True
    t.join()
    assert len(q) == 5


def test_wait_for_items_times_out():
    q = BoundedQueue(100)
    started = time.monotonic()
    assert q.wait_for_items(1, timeout=0.05) is False
    assert time.monotonic() - started >= 0.04


def test_wait_for_items_returns_immediately_if_already_enough():
    q = BoundedQueue(100)
    for i in range(3):
        q.put(i)
    assert q.wait_for_items(3, timeout=0) is True
