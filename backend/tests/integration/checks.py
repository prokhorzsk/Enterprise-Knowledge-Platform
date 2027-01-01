"""Helpers that run a statement as a role and check what PostgreSQL answers."""

import time
from collections.abc import Sequence
from typing import Any
from uuid import UUID

import psycopg
import pytest
import sqlalchemy.exc
from sqlalchemy import Engine, Row, text

from app.db import tenant_transaction


def run(
    engine: Engine, statement: str, params: dict[str, Any] | None = None, tenant: UUID | None = None
) -> Sequence[Row[Any]]:
    """Run `statement` in one transaction, for `tenant` if given, and return its rows."""
    context = tenant_transaction(engine, tenant) if tenant is not None else engine.begin()
    with context as connection:
        result = connection.execute(text(statement), params or {})
        return result.all() if result.returns_rows else []


def changed(
    engine: Engine, statement: str, params: dict[str, Any] | None = None, tenant: UUID | None = None
) -> int:
    """Run `statement` in one transaction and return the number of rows it changed."""
    context = tenant_transaction(engine, tenant) if tenant is not None else engine.begin()
    with context as connection:
        return connection.execute(text(statement), params or {}).rowcount


def refused(
    engine: Engine,
    statement: str,
    params: dict[str, Any] | None = None,
    tenant: UUID | None = None,
    error: type[psycopg.Error] = psycopg.errors.InsufficientPrivilege,
) -> str:
    """Check that `statement` fails with `error`, and return PostgreSQL's message.

    The transaction is rolled back, so a refused statement leaves nothing behind.
    """
    with pytest.raises(sqlalchemy.exc.DBAPIError) as raised:
        run(engine, statement, params, tenant)
    original = raised.value.orig
    assert isinstance(original, error), f"{type(original).__name__}: {original}"
    return str(original)


def wait_until_blocked(owner_engine: Engine, pids: list[int], timeout: float = 5.0) -> None:
    """Wait until the session whose ID another thread puts in `pids` waits for a lock.

    pg_locks shows the locks of every role, so the owner can watch the other roles.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pids:
            with owner_engine.connect() as connection:
                waiting = connection.execute(
                    text("SELECT count(*) FROM pg_locks WHERE pid = :pid AND NOT granted"),
                    {"pid": pids[0]},
                ).scalar()
            if waiting:
                return
        time.sleep(0.02)
    raise AssertionError("the session never waited for a lock")
