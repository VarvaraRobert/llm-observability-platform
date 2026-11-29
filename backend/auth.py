"""API-key hashing and project resolution (Req 6.1-6.5).

Raw keys look like ``lop_<random>``. Only the SHA-256 hex digest of the whole
raw key, prefix included, is stored in ``projects.api_key_hash`` (Req 6.1).
Routes depend on :func:`require_project` to authenticate a request and get
the resolved :class:`~backend.models.Project`, which scopes all later
database access (Req 6.6, 6.7).

The raw key is never logged or echoed in responses.
"""

from __future__ import annotations

import hashlib
import secrets
from typing import Annotated

from fastapi import Depends, Header
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.deps import get_session
from backend.errors import ApiError
from backend.models import Project

API_KEY_PREFIX = "lop_"
API_KEY_HEADER = "X-API-Key"

MISSING_CREDENTIALS_CODE = "missing_credentials"
MISSING_CREDENTIALS_MESSAGE = (
    f"Authentication credentials are missing. Send an API key in the "
    f"{API_KEY_HEADER} header."
)

INVALID_CREDENTIALS_CODE = "invalid_credentials"
# Deliberately generic: it must not reveal whether the key or the project is
# the cause (Req 6.5).
INVALID_CREDENTIALS_MESSAGE = "Authentication credentials are invalid."


def generate_api_key() -> str:
    """Return a new raw API key: ``lop_`` followed by 32 random bytes, URL-safe."""
    return API_KEY_PREFIX + secrets.token_urlsafe(32)


def hash_api_key(raw_key: str) -> str:
    """SHA-256 hex digest of the whole raw key, prefix included."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def resolve_project(session: Session, raw_key: str) -> Project | None:
    """Find the project whose stored hash matches the presented key (Req 6.4).

    One query on the unique (indexed) ``api_key_hash`` column; the raw key
    itself never reaches the database.
    """
    stmt = select(Project).where(Project.api_key_hash == hash_api_key(raw_key))
    return session.scalars(stmt).one_or_none()


def require_project(
    session: Annotated[Session, Depends(get_session)],
    x_api_key: Annotated[str | None, Header(alias=API_KEY_HEADER)] = None,
) -> Project:
    """Authenticate the request by its ``X-API-Key`` header (Req 6.2-6.5).

    A missing, empty, or whitespace-only header -> 401 ``missing_credentials``.
    A key matching no project -> 401 ``invalid_credentials``.
    """
    if x_api_key is None or not x_api_key.strip():
        raise ApiError(401, MISSING_CREDENTIALS_CODE, MISSING_CREDENTIALS_MESSAGE)
    project = resolve_project(session, x_api_key)
    if project is None:
        raise ApiError(401, INVALID_CREDENTIALS_CODE, INVALID_CREDENTIALS_MESSAGE)
    return project
