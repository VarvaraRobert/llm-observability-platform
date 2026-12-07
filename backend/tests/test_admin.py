"""Tests for the Admin CLI (Req 7.1-7.4, 6.1).

DB tests run ``main`` against the disposable PostgreSQL database through
``committed_db`` (real commits; tables truncated after each test).
"""

from __future__ import annotations

import logging
import re

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import sessionmaker

from backend import admin
from backend.admin import NO_PROJECTS_MESSAGE, main
from backend.auth import API_KEY_PREFIX, hash_api_key, resolve_project
from backend.models import Project

KEY_RE = re.compile(re.escape(API_KEY_PREFIX) + r"[A-Za-z0-9_-]+")


def _run(committed_db, capsys, *argv: str) -> tuple[int, str, str]:
    code = main(list(argv), sessionmaker=committed_db.sessionmaker)
    out, err = capsys.readouterr()
    return code, out, err


def _single_key(stdout: str) -> str:
    keys = KEY_RE.findall(stdout)
    assert len(keys) == 1, stdout
    return keys[0]


def _projects(committed_db) -> list[Project]:
    with committed_db.sessionmaker() as session:
        return list(session.scalars(select(Project)))


def _project_count(committed_db) -> int:
    with committed_db.sessionmaker() as session:
        return session.scalar(select(func.count()).select_from(Project))


def _resolve(committed_db, raw_key: str) -> Project | None:
    with committed_db.sessionmaker() as session:
        return resolve_project(session, raw_key)


# --- create -----------------------------------------------------------------


def test_create_prints_key_once_and_stores_only_its_hash(committed_db, capsys):
    code, out, err = _run(committed_db, capsys, "project", "create", "--id", "my-app")

    assert code == 0, err
    key = _single_key(out)
    assert key.startswith("lop_")
    assert out.count(key) == 1
    assert "shown once" in out
    assert key not in err

    [project] = _projects(committed_db)
    assert project.project_key == "my-app"
    assert project.api_key_hash == hash_api_key(key)

    with committed_db.engine.connect() as conn:
        row = conn.execute(text("SELECT * FROM projects")).one()
    assert all(key not in str(value) for value in row)

    resolved = _resolve(committed_db, key)
    assert resolved is not None and resolved.project_key == "my-app"


def test_create_runs_schema_creation_first(committed_db, capsys, monkeypatch):
    calls = []
    real_create_schema = admin.create_schema

    def spy(engine):
        calls.append(engine)
        real_create_schema(engine)

    monkeypatch.setattr(admin, "create_schema", spy)

    code, _, err = _run(committed_db, capsys, "project", "create", "--id", "fresh")

    assert code == 0, err
    assert calls == [committed_db.engine]


def test_duplicate_create_fails_without_a_duplicate(committed_db, capsys):
    _, first_out, _ = _run(committed_db, capsys, "project", "create", "--id", "dup")
    original_hash = hash_api_key(_single_key(first_out))

    code, out, err = _run(committed_db, capsys, "project", "create", "--id", "dup")

    assert code == 1
    assert "already exists" in err
    assert KEY_RE.search(out + err) is None
    [project] = _projects(committed_db)
    assert project.api_key_hash == original_hash


@pytest.mark.parametrize(
    "bad_id",
    ["", "a" * 65, "has space", "a/b", "-leading-dash", "_leading-underscore"],
)
def test_invalid_id_is_a_usage_error_and_stores_nothing(committed_db, capsys, bad_id):
    # "--id=<value>" so argparse does not read a leading "-" as an option.
    code, out, err = _run(committed_db, capsys, "project", "create", f"--id={bad_id}")

    assert code == 2
    assert "invalid project id" in err
    assert KEY_RE.search(out) is None
    assert _project_count(committed_db) == 0


def test_longest_valid_id_is_accepted(committed_db, capsys):
    code, _, err = _run(committed_db, capsys, "project", "create", "--id", "a" * 64)
    assert code == 0, err


# --- list -------------------------------------------------------------------


def test_list_shows_ids_in_creation_order_without_secrets(committed_db, capsys):
    keys = []
    for project_id in ["zeta", "alpha", "mid_1"]:
        _, out, _ = _run(committed_db, capsys, "project", "create", "--id", project_id)
        keys.append(_single_key(out))

    code, out, err = _run(committed_db, capsys, "project", "list")

    assert code == 0, err
    positions = [out.index(project_id) for project_id in ["zeta", "alpha", "mid_1"]]
    assert positions == sorted(positions)
    for key in keys:
        assert key not in out
        assert hash_api_key(key) not in out
    assert "lop_" not in out


def test_list_on_empty_database(committed_db, capsys):
    code, out, err = _run(committed_db, capsys, "project", "list")

    assert code == 0, err
    assert NO_PROJECTS_MESSAGE in out


# --- rotate-key -------------------------------------------------------------


def test_rotate_key_issues_new_key_and_invalidates_old(committed_db, capsys):
    _, out, _ = _run(committed_db, capsys, "project", "create", "--id", "rot")
    old_key = _single_key(out)

    code, out, err = _run(committed_db, capsys, "project", "rotate-key", "--id", "rot")

    assert code == 0, err
    new_key = _single_key(out)
    assert new_key != old_key
    assert out.count(new_key) == 1
    assert old_key not in out
    assert _resolve(committed_db, old_key) is None
    resolved = _resolve(committed_db, new_key)
    assert resolved is not None and resolved.project_key == "rot"
    assert _project_count(committed_db) == 1


def test_rotate_key_unknown_id(committed_db, capsys):
    code, out, err = _run(committed_db, capsys, "project", "rotate-key", "--id", "nope")

    assert code == 1
    assert "does not exist" in err
    assert KEY_RE.search(out + err) is None


# --- secrecy and errors -----------------------------------------------------


def test_raw_keys_never_reach_log_records(committed_db, capsys, caplog):
    # DEBUG on the root logger also enables SQLAlchemy's statement logging.
    caplog.set_level(logging.DEBUG)

    _, out, _ = _run(committed_db, capsys, "project", "create", "--id", "logged")
    created_key = _single_key(out)
    _, out, _ = _run(committed_db, capsys, "project", "rotate-key", "--id", "logged")
    rotated_key = _single_key(out)
    _run(committed_db, capsys, "project", "list")

    assert caplog.records, "expected some log records at DEBUG level"
    for key in (created_key, rotated_key):
        assert key not in caplog.text
        for record in caplog.records:
            assert key not in record.getMessage()
            assert key not in repr(record.args)


def test_database_error_goes_to_stderr_without_traceback(capsys):
    engine = create_engine(
        "postgresql+psycopg://user:pw@127.0.0.1:1/none",
        connect_args={"connect_timeout": 2},
    )
    try:
        code = main(
            ["project", "create", "--id", "x"],
            sessionmaker=sessionmaker(bind=engine),
        )
    finally:
        engine.dispose()
    out, err = capsys.readouterr()

    assert code == 1
    assert err.startswith("error: database error")
    assert "Traceback" not in err
    assert KEY_RE.search(out + err) is None
