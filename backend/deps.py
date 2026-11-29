"""Shared FastAPI dependencies.

Tests replace :func:`get_session` through ``app.dependency_overrides`` so
routes can run without a database.
"""

from __future__ import annotations

from collections.abc import Iterator
from functools import lru_cache

from sqlalchemy.orm import Session

from backend.cost import PriceTable, load_price_table_from_env
from backend.db import get_sessionmaker


def get_session() -> Iterator[Session]:
    """Yield one session per request and close it when the request ends."""
    session = get_sessionmaker()()
    try:
        yield session
    finally:
        session.close()


@lru_cache(maxsize=1)
def _load_price_table() -> PriceTable:
    return load_price_table_from_env()


def get_price_table() -> PriceTable:
    """Return the price table from ``PRICE_TABLE_PATH``, loaded once per process.

    Tests replace this dependency through ``app.dependency_overrides``.
    """
    return _load_price_table()
