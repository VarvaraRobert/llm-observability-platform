import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    PrimaryKeyConstraint,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    project_key: Mapped[str] = mapped_column(
        Text,
        unique=True,
        nullable=False,
    )

    # SHA-256 hex of the raw API key. The raw key is never stored (Req 6.1).
    api_key_hash: Mapped[str] = mapped_column(
        Text,
        unique=True,
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class Trace(Base):
    __tablename__ = "traces"

    trace_id: Mapped[str] = mapped_column(
        Text,
        primary_key=True,
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id"),
        nullable=False,
    )

    # Maintained across ingest batches with LEAST/GREATEST (Task 7.1), and used
    # for list ordering and keyset pagination (Req 5.1, 5.11).
    start_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )

    end_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            "end_time >= start_time",
            name="ck_traces_valid_time_range",
        ),
    )


# Serves the project-scoped trace list ordered by start_time DESC, trace_id DESC.
Index(
    "ix_traces_project_start_time",
    Trace.project_id,
    Trace.start_time.desc(),
    Trace.trace_id.desc(),
)


class Span(Base):
    __tablename__ = "spans"

    trace_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("traces.trace_id"),
        nullable=False,
    )

    span_id: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id"),
        nullable=False,
    )

    name: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )

    span_type: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )

    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )

    parent_span_id: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    # Any JSON value: object, array, string, number (design: input/output).
    input: Mapped[Any | None] = mapped_column(
        JSONB,
        nullable=True,
    )

    output: Mapped[Any | None] = mapped_column(
        JSONB,
        nullable=True,
    )

    start_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )

    end_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )

    error: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    model: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    prompt_tokens: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    completion_tokens: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    cost: Mapped[Decimal] = mapped_column(
        Numeric(20, 10),
        nullable=False,
        server_default="0",
    )

    price_unknown: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default="false",
    )

    # "metadata" is reserved on DeclarativeBase, so the attribute is metadata_.
    metadata_: Mapped[Any | None] = mapped_column(
        "metadata",
        JSONB,
        nullable=True,
    )

    __table_args__ = (
        PrimaryKeyConstraint("trace_id", "span_id"),
        CheckConstraint("length(name) > 0", name="ck_spans_name_not_empty"),
        CheckConstraint(
            "span_type IN ('llm', 'tool', 'agent', 'other')",
            name="ck_spans_type",
        ),
        CheckConstraint(
            "status IN ('success', 'error')",
            name="ck_spans_status",
        ),
        CheckConstraint(
            "end_time >= start_time",
            name="ck_spans_valid_time_range",
        ),
        Index("ix_spans_project_id_trace_id", "project_id", "trace_id"),
    )
