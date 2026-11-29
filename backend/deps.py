"""Shared FastAPI dependencies.

Tests replace :func:`get_session` through ``app.dependency_overrides`` so
routes can run without a database.
"""

from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy.orm import Session

from backend.db import get_sessionmaker


def get_session() -> Iterator[Session]:
    """Yield one session per request and close it when the request ends."""
    session = get_sessionmaker()()
    try:
        yield session
    finally:
        session.close()
