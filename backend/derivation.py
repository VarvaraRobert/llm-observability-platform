from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol


class SpanLike(Protocol):
    # Read-only members so frozen dataclasses, frozen Pydantic models, and ORM
    # rows all satisfy the protocol under a type checker.
    @property
    def status(self) -> str: ...

    @property
    def start_time(self) -> datetime: ...

    @property
    def end_time(self) -> datetime: ...


@dataclass(frozen=True)
class TraceDerivation:
    status: str
    start_time: datetime
    end_time: datetime
    latency: timedelta


def derive_trace(spans: Sequence[SpanLike]) -> TraceDerivation:
    if not spans:
        raise ValueError("A trace must contain at least one span")

    status = (
        "error"
        if any(span.status == "error" for span in spans)
        else "success"
    )

    start_time = min(span.start_time for span in spans)
    end_time = max(span.end_time for span in spans)
    latency = end_time - start_time

    return TraceDerivation(
        status=status,
        start_time=start_time,
        end_time=end_time,
        latency=latency,
    )
