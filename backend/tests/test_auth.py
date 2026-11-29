"""Database-free tests for API-key hashing, project resolution, and error rendering.

A fake session stands in for the database: it reads the bound parameters of
the statement built by ``resolve_project`` and matches them against the
``api_key_hash`` of in-memory ``Project`` instances. Real-database lookup is
covered by later integration tests using the disposable PostgreSQL fixture.
"""

import logging
import re
import uuid

from fastapi import Depends
from fastapi.testclient import TestClient

from backend import auth
from backend.auth import (
    API_KEY_PREFIX,
    generate_api_key,
    hash_api_key,
    require_project,
    resolve_project,
)
from backend.deps import get_session
from backend.main import create_app
from backend.models import Project
from backend.schemas import IngestValidationError

VALID_KEY = "lop_valid-test-key"


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def one_or_none(self):
        assert len(self._rows) <= 1
        return self._rows[0] if self._rows else None


class FakeSession:
    """Answers ``scalars(select(Project).where(...))`` from in-memory projects."""

    def __init__(self, projects):
        self.projects = projects
        self.bound_values = []
        self.query_count = 0

    def scalars(self, stmt):
        self.query_count += 1
        values = list(stmt.compile().params.values())
        self.bound_values.extend(values)
        return _FakeResult([p for p in self.projects if p.api_key_hash in values])


def _project(raw_key, project_key="proj-a"):
    return Project(id=uuid.uuid4(), project_key=project_key, api_key_hash=hash_api_key(raw_key))


def _client(session):
    app = create_app(schema_initializer=lambda: None)

    @app.get("/probe")
    def probe(project: Project = Depends(require_project)):
        return {"project_key": project.project_key, "project_id": str(project.id)}

    @app.get("/raise-ingest-error")
    def raise_ingest_error():
        raise IngestValidationError(
            413, "payload_too_large", "spans[2].input is too large", span_index=2, field="input"
        )

    app.dependency_overrides[get_session] = lambda: session
    return TestClient(app)


# --- hashing and key generation -------------------------------------------


def test_hash_api_key_is_deterministic_hex_and_distinct():
    digest = hash_api_key(VALID_KEY)
    assert digest == hash_api_key(VALID_KEY)
    assert re.fullmatch(r"[0-9a-f]{64}", digest)
    assert digest != hash_api_key(VALID_KEY + "x")
    # The prefix is part of the hashed input.
    assert hash_api_key("lop_abc") != hash_api_key("abc")


def test_generate_api_key_has_prefix_and_is_unique():
    keys = {generate_api_key() for _ in range(100)}
    assert len(keys) == 100
    assert all(k.startswith(API_KEY_PREFIX) and len(k) > len(API_KEY_PREFIX) for k in keys)


# --- resolve_project ------------------------------------------------------


def test_resolve_project_compares_hash_never_raw_key():
    project = _project(VALID_KEY)
    session = FakeSession([project])

    assert resolve_project(session, VALID_KEY) is project
    assert session.query_count == 1
    assert hash_api_key(VALID_KEY) in session.bound_values
    assert VALID_KEY not in session.bound_values


def test_resolve_project_returns_none_for_unknown_key():
    session = FakeSession([_project(VALID_KEY)])
    assert resolve_project(session, "lop_unknown") is None


def test_resolve_project_does_not_match_when_raw_key_stored_as_hash():
    # A row whose stored "hash" equals the raw key must not match: lookup is by hash only.
    raw_stored = Project(id=uuid.uuid4(), project_key="p", api_key_hash=VALID_KEY)
    assert resolve_project(FakeSession([raw_stored]), VALID_KEY) is None


# --- require_project through the app -------------------------------------


def _assert_401(response, code):
    assert response.status_code == 401
    body = response.json()
    assert set(body) == {"error"}
    assert body["error"]["code"] == code
    assert body["error"]["message"]
    assert response.headers["WWW-Authenticate"] == "ApiKey"


def test_missing_header_is_missing_credentials():
    session = FakeSession([_project(VALID_KEY)])
    with _client(session) as client:
        response = client.get("/probe")
    _assert_401(response, "missing_credentials")
    assert session.query_count == 0


def test_empty_header_is_missing_credentials():
    session = FakeSession([_project(VALID_KEY)])
    with _client(session) as client:
        response = client.get("/probe", headers={"X-API-Key": ""})
    _assert_401(response, "missing_credentials")
    assert session.query_count == 0


def test_unknown_key_is_invalid_credentials_and_non_disclosing(caplog):
    session = FakeSession([_project(VALID_KEY)])
    unknown = "lop_definitely-not-a-real-key"
    with caplog.at_level(logging.DEBUG):
        with _client(session) as client:
            response = client.get("/probe", headers={"X-API-Key": unknown})

    _assert_401(response, "invalid_credentials")
    message = response.json()["error"]["message"].lower()
    assert "project" not in message
    assert "not found" not in message
    assert unknown not in response.text
    assert all(unknown not in r.getMessage() for r in caplog.records)


def test_valid_key_resolves_project():
    project = _project(VALID_KEY, project_key="proj-b")
    other = _project("lop_other-key", project_key="proj-c")
    session = FakeSession([other, project])
    with _client(session) as client:
        response = client.get("/probe", headers={"x-api-key": VALID_KEY})

    assert response.status_code == 200
    assert response.json() == {"project_key": "proj-b", "project_id": str(project.id)}


def test_require_project_uses_resolve_project(monkeypatch):
    project = _project(VALID_KEY)
    seen = []

    def fake_resolve(session, raw_key):
        seen.append(raw_key)
        return project

    monkeypatch.setattr(auth, "resolve_project", fake_resolve)
    with _client(FakeSession([])) as client:
        response = client.get("/probe", headers={"X-API-Key": "lop_anything"})

    assert response.status_code == 200
    assert seen == ["lop_anything"]


# --- shared error envelope ------------------------------------------------


def test_ingest_validation_error_renders_envelope():
    with _client(FakeSession([])) as client:
        response = client.get("/raise-ingest-error")

    assert response.status_code == 413
    assert response.json() == {
        "error": {
            "code": "payload_too_large",
            "message": "spans[2].input is too large",
            "span_index": 2,
            "field": "input",
        }
    }
    assert "WWW-Authenticate" not in response.headers
