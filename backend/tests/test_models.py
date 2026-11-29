"""Database-free checks of the ORM schema and the session factory.

Constraint enforcement against a real PostgreSQL is covered by Task 4.3,
which uses the disposable database fixture from Task 4.4.
"""

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from backend import db
from backend.models import Base, Span, Trace

DIALECT = postgresql.dialect()


def ddl(table):
    return str(CreateTable(table).compile(dialect=DIALECT))


def test_tables_exist():
    assert set(Base.metadata.tables) == {"projects", "traces", "spans"}


def test_span_has_all_design_columns():
    expected = {
        "trace_id", "span_id", "project_id", "parent_span_id", "name",
        "span_type", "status", "input", "output", "start_time", "end_time",
        "error", "model", "prompt_tokens", "completion_tokens", "cost",
        "price_unknown", "metadata",
    }
    assert set(Span.__table__.columns.keys()) == expected


def test_span_composite_primary_key():
    pk = [c.name for c in Span.__table__.primary_key.columns]
    assert pk == ["trace_id", "span_id"]


def test_span_constraints_in_ddl():
    sql = ddl(Span.__table__)
    assert "CHECK (length(name) > 0)" in sql
    assert "CHECK (span_type IN ('llm', 'tool', 'agent', 'other'))" in sql
    assert "CHECK (status IN ('success', 'error'))" in sql
    assert "CHECK (end_time >= start_time)" in sql
    assert "cost NUMERIC(20, 10) DEFAULT '0' NOT NULL" in sql


def test_timestamps_are_timezone_aware():
    for table in (Trace.__table__, Span.__table__):
        for name in ("start_time", "end_time"):
            assert table.columns[name].type.timezone is True


def test_trace_has_time_range_columns():
    sql = ddl(Trace.__table__)
    assert "start_time TIMESTAMP WITH TIME ZONE NOT NULL" in sql
    assert "end_time TIMESTAMP WITH TIME ZONE NOT NULL" in sql
    assert "CHECK (end_time >= start_time)" in sql


def test_trace_list_index_orders_descending():
    (index,) = [i for i in Trace.__table__.indexes
                if i.name == "ix_traces_project_start_time"]
    sql = str(CreateIndex(index).compile(dialect=DIALECT))
    assert "(project_id, start_time DESC, trace_id DESC)" in sql


def test_database_url_required(monkeypatch):
    monkeypatch.delenv(db.DATABASE_URL_ENV, raising=False)
    db.get_engine.cache_clear()
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        db.get_engine()


def test_engine_built_from_env_without_connecting(monkeypatch):
    monkeypatch.setenv(
        db.DATABASE_URL_ENV,
        "postgresql+psycopg://user:pw@localhost:5432/observability",
    )
    db.get_engine.cache_clear()
    db.get_sessionmaker.cache_clear()
    try:
        engine = db.get_engine()
        assert engine.dialect.name == "postgresql"
        assert engine.dialect.driver == "psycopg"
        assert db.get_sessionmaker().kw["bind"] is engine
    finally:
        db.get_engine.cache_clear()
        db.get_sessionmaker.cache_clear()
