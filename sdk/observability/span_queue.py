from __future__ import annotations

import threading
from collections import deque
from typing import Generic, TypeVar

T = TypeVar("T")

DEFAULT_CAPACITY = 10_000
MIN_CAPACITY = 100
MAX_CAPACITY = 100_000


def _validate_capacity(capacity: object) -> int:
    # bool is a subclass of int, so True would otherwise pass as 1.
    if isinstance(capacity, bool) or not isinstance(capacity, int):
        raise ValueError(
            f"capacity must be an int, got {type(capacity).__name__}"
        )
    if not MIN_CAPACITY <= capacity <= MAX_CAPACITY:
        raise ValueError(
            f"capacity must be between {MIN_CAPACITY} and {MAX_CAPACITY}, "
            f"got {capacity}"
        )
    return capacity


class BoundedQueue(Generic[T]):
    """Thread-safe FIFO that never blocks producers.

    When full, put() drops the oldest item (Req 2.1, 2.4) and counts it.
    Only deque operations happen under the lock: no I/O, no serialization.
    """

    def __init__(self, capacity: int = DEFAULT_CAPACITY) -> None:
        self._capacity = _validate_capacity(capacity)
        self._items: deque[T] = deque(maxlen=self._capacity)
        self._cond = threading.Condition()
        self._dropped = 0

    @property
    def capacity(self) -> int:
        return self._capacity

    def put(self, item: T) -> None:
        """Add an item; if full, the oldest one is evicted. Never blocks or raises."""
        with self._cond:
            if len(self._items) == self._items.maxlen:
                self._dropped += 1
            self._items.append(item)  # deque(maxlen) evicts from the left
            self._cond.notify_all()

    def drain(self, max_items: int) -> list[T]:
        """Remove and return up to max_items items, oldest first."""
        with self._cond:
            n = min(max(max_items, 0), len(self._items))
            return [self._items.popleft() for _ in range(n)]

    def wait_for_items(self, count: int, timeout: float) -> bool:
        """Sleep until at least `count` items are queued or `timeout` passes.

        Returns True if enough items are available, False on timeout.
        """
        with self._cond:
            return self._cond.wait_for(lambda: len(self._items) >= count, timeout)

    def __len__(self) -> int:
        with self._cond:
            return len(self._items)

    @property
    def dropped(self) -> int:
        with self._cond:
            return self._dropped
