"""Admin CLI for provisioning projects and API keys (Req 7.1-7.4, 6.1).

Usage::

    lop-admin project create --id <project_id>
    lop-admin project list
    lop-admin project rotate-key --id <project_id>

``python -m backend.admin ...`` works the same way. The database comes from
``DATABASE_URL`` (see :mod:`backend.db`); the schema is created first if it
does not exist yet, so the CLI also works against an empty database.

Key handling (ADR 0006):
    * A raw key is generated with :func:`backend.auth.generate_api_key` and
      only its SHA-256 hash is stored (Req 6.1, 7.2).
    * The raw key is printed to stdout exactly once, after the database
      transaction has committed, and is never logged or put in an exception
      message (Req 7.3). The raw key never reaches the database, so database
      errors cannot contain it either.

Exit codes: 0 success, 1 operational error (duplicate or unknown id, database
failure), 2 usage error (including an invalid project id).
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from collections.abc import Sequence

from sqlalchemy import Engine, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.orm import sessionmaker as SessionMaker

from backend.auth import generate_api_key, hash_api_key
from backend.db import get_sessionmaker
from backend.main import create_schema
from backend.models import Project

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2

PROJECT_ID_MAX_LENGTH = 64
# 1-64 characters: letters, digits, "-" and "_", starting with a letter or digit.
_PROJECT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")

SHOWN_ONCE_NOTE = "shown once, store it now"
NO_PROJECTS_MESSAGE = "No projects found."


class AdminError(Exception):
    """An expected operational failure, reported on stderr with exit code 1."""


def project_id(value: str) -> str:
    """argparse ``type`` for ``--id``; invalid ids become usage errors (exit 2)."""
    if _PROJECT_ID_RE.fullmatch(value) is None:
        raise argparse.ArgumentTypeError(
            f"invalid project id {value!r}: use 1-{PROJECT_ID_MAX_LENGTH} "
            "characters from letters, digits, '-' and '_', starting with a "
            "letter or digit"
        )
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lop-admin",
        description="Provision projects and API keys for the LLM observability backend.",
    )
    groups = parser.add_subparsers(dest="group", metavar="<group>", required=True)

    project = groups.add_parser("project", help="manage projects and their API keys")
    actions = project.add_subparsers(dest="action", metavar="<command>", required=True)

    create = actions.add_parser(
        "create", help="create a project and print its API key once"
    )
    create.add_argument("--id", dest="project_id", required=True, type=project_id)

    actions.add_parser("list", help="list project ids and creation times (no secrets)")

    rotate = actions.add_parser(
        "rotate-key",
        help="issue a new API key, print it once, and invalidate the old one",
    )
    rotate.add_argument("--id", dest="project_id", required=True, type=project_id)

    return parser


def _engine_of(sessionmaker: SessionMaker[Session]) -> Engine:
    bind = sessionmaker.kw.get("bind")
    if not isinstance(bind, Engine):
        raise AdminError("the session factory is not bound to a database engine")
    return bind


def _project_exists(sessionmaker: SessionMaker[Session], key: str) -> bool:
    with sessionmaker() as session:
        stmt = select(Project.id).where(Project.project_key == key)
        return session.scalars(stmt).first() is not None


def cmd_create(sessionmaker: SessionMaker[Session], key: str) -> int:
    raw_key = generate_api_key()
    try:
        with sessionmaker() as session, session.begin():
            session.add(Project(project_key=key, api_key_hash=hash_api_key(raw_key)))
    except IntegrityError:
        # The UNIQUE constraint on project_key decides, so two concurrent
        # creates cannot both succeed (Req 7.4). The check below only picks
        # the message; the exception text is not shown (it carries the hash).
        if _project_exists(sessionmaker, key):
            raise AdminError(
                f'project "{key}" already exists; no project was created'
            ) from None
        raise AdminError(
            f'project "{key}" could not be created (unique constraint '
            "violation); no project was created"
        ) from None

    logger.info("Created project %r.", key)
    print(f'Created project "{key}".')
    print(f"API key ({SHOWN_ONCE_NOTE}): {raw_key}")
    return EXIT_OK


def cmd_list(sessionmaker: SessionMaker[Session]) -> int:
    with sessionmaker() as session:
        rows = session.execute(
            select(Project.project_key, Project.created_at).order_by(
                Project.created_at, Project.project_key
            )
        ).all()

    if not rows:
        print(NO_PROJECTS_MESSAGE)
        return EXIT_OK

    width = max(len("PROJECT ID"), *(len(key) for key, _ in rows))
    print(f"{'PROJECT ID':<{width}}  CREATED AT")
    for key, created_at in rows:
        print(f"{key:<{width}}  {created_at.isoformat()}")
    return EXIT_OK


def cmd_rotate_key(sessionmaker: SessionMaker[Session], key: str) -> int:
    raw_key = generate_api_key()
    with sessionmaker() as session, session.begin():
        # One UPDATE in one transaction: the old hash stops matching at the
        # same moment the new one starts to.
        result = session.execute(
            update(Project)
            .where(Project.project_key == key)
            .values(api_key_hash=hash_api_key(raw_key))
        )
        if result.rowcount == 0:
            raise AdminError(f'project "{key}" does not exist')

    logger.info("Rotated the API key of project %r.", key)
    print(f'Rotated API key for project "{key}". The previous key no longer works.')
    print(f"New API key ({SHOWN_ONCE_NOTE}): {raw_key}")
    return EXIT_OK


def _describe_db_error(exc: SQLAlchemyError) -> str:
    # Only the first line of the driver message: later lines (DETAIL) and
    # SQLAlchemy's own text can include bound parameters such as key hashes.
    source: BaseException = exc.orig if isinstance(exc, DBAPIError) and exc.orig else exc
    first_line = (str(source).strip().splitlines() or [""])[0]
    name = type(source).__name__
    return f"{name}: {first_line}" if first_line else name


def _error(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return EXIT_ERROR


def main(
    argv: Sequence[str] | None = None,
    *,
    sessionmaker: SessionMaker[Session] | None = None,
) -> int:
    """Run the CLI and return the process exit code."""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # usage error or --help
        code = exc.code
        return code if isinstance(code, int) else (EXIT_OK if code is None else EXIT_USAGE)

    try:
        if sessionmaker is None:
            sessionmaker = get_sessionmaker()
        create_schema(_engine_of(sessionmaker))

        if args.action == "create":
            return cmd_create(sessionmaker, args.project_id)
        if args.action == "list":
            return cmd_list(sessionmaker)
        if args.action == "rotate-key":
            return cmd_rotate_key(sessionmaker, args.project_id)
    except AdminError as exc:
        return _error(str(exc))
    except SQLAlchemyError as exc:
        return _error(f"database error ({_describe_db_error(exc)})")
    except RuntimeError as exc:  # e.g. DATABASE_URL is not set
        return _error(str(exc))
    return EXIT_USAGE  # pragma: no cover


if __name__ == "__main__":
    sys.exit(main())
