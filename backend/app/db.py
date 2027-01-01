"""PostgreSQL access through SQLAlchemy Core.

The engine is synchronous. Call it only from synchronous code: FastAPI runs `def`
endpoints and dependencies in a thread pool, so they do not block the event loop.
The health check is the exception: it has its own asynchronous connection, so that a
single deadline can cover all of its work (see `is_database_reachable`).
"""

import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

import psycopg
from sqlalchemy import URL, Connection, Engine, NullPool, create_engine, text

from app.config import MigrationSettings, Settings

logger = logging.getLogger(__name__)


def _url(location: Settings | MigrationSettings, user: str, password: str) -> URL:
    # URL.create passes the password to the driver as it is, so no character needs escaping.
    # The URL hides it when printed.
    return URL.create(
        "postgresql+psycopg",
        username=user,
        password=password,
        host=location.postgres_host,
        port=location.postgres_port,
        database=location.postgres_db,
    )


def create_api_engine(settings: Settings) -> Engine:
    """Create the API's connection pool. It opens no connection until first used."""
    return create_engine(
        _url(
            settings,
            settings.api_database_user,
            settings.api_database_password.get_secret_value(),
        ),
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        pool_timeout=settings.database_pool_timeout,
        pool_pre_ping=True,
        # Error messages must not contain query parameters, which may hold user data.
        hide_parameters=True,
        connect_args={
            "connect_timeout": settings.database_connect_timeout,
            "application_name": "ekp-api",
        },
    )


def create_migration_engine(settings: MigrationSettings) -> Engine:
    """Create an engine for one migration run, without a pool."""
    return create_engine(
        _url(
            settings,
            settings.migration_database_user,
            settings.migration_database_password.get_secret_value(),
        ),
        poolclass=NullPool,
        hide_parameters=True,
        connect_args={
            "connect_timeout": settings.database_connect_timeout,
            "application_name": "ekp-migrate",
        },
    )


@contextmanager
def transaction(engine: Engine) -> Iterator[Connection]:
    """Run statements in one transaction: commit if the block succeeds, otherwise roll back.

    The connection goes back to the pool in both cases.
    """
    with engine.begin() as connection:
        yield connection


@contextmanager
def tenant_transaction(engine: Engine, tenant_id: UUID) -> Iterator[Connection]:
    """Run statements on one tenant's data in one transaction (docs/data-model.md).

    The tenant is set for this transaction only (`set_config(..., true)`), so commit and
    rollback both remove it, also after an error: the next user of the pooled connection
    starts without a tenant and, through Row-Level Security, sees no tenant data. Tenant
    data must be reached only through this helper, never with a session-wide setting or
    in autocommit mode.
    """
    if not isinstance(tenant_id, UUID):
        # Policies cast the setting to uuid: anything else would only fail later, in SQL.
        raise TypeError("tenant_id must be a UUID")
    with engine.begin() as connection:
        connection.execute(
            text("SELECT set_config('app.tenant_id', :tenant_id, true)"),
            {"tenant_id": str(tenant_id)},
        )
        yield connection


# docs/api.md: the health check reports the database as unavailable unless it can
# connect and run a query within this time.
HEALTH_CHECK_DEADLINE_SECONDS = 3.0
# How often a check that has passed its deadline is cancelled again until it stops.
_STOP_INTERVAL_SECONDS = 0.01


async def is_database_reachable(
    settings: Settings, lock: asyncio.Lock, deadline: float = HEALTH_CHECK_DEADLINE_SECONDS
) -> bool:
    """Return whether PostgreSQL accepts the API role and answers a query within `deadline`.

    One deadline covers waiting for `lock`, connecting, authenticating and the query.
    When it passes, the check is stopped at once and its connection closed, so nothing
    keeps running afterwards and the call returns at the deadline (see `_stop`).

    `lock` is one per process (see app.main): checks that arrive together connect one at
    a time, so the health check never uses more than its one connection of the API's 10.
    The connection is not taken from the pool: a pool cannot bound its own waiting time
    per call, and a blocked call in a thread cannot be cancelled.
    """
    loop = asyncio.get_running_loop()
    ends_at = loop.time() + deadline
    check = asyncio.create_task(_connect_and_query(settings, lock, ends_at))
    try:
        await asyncio.wait({check}, timeout=deadline)
    finally:
        await _stop(check)
    # A check cancelled by `_stop` did not finish within the deadline.
    error = TimeoutError() if check.cancelled() else check.exception()
    if error is None:
        return True
    if not isinstance(error, psycopg.Error | OSError):
        raise error  # a bug, not an unreachable database
    # Only the type: the message can contain connection details.
    logger.warning("Database check failed: %s", type(error).__name__)
    return False


async def _connect_and_query(settings: Settings, lock: asyncio.Lock, ends_at: float) -> None:
    loop = asyncio.get_running_loop()
    async with lock:
        connection = await psycopg.AsyncConnection.connect(
            host=settings.postgres_host,
            port=settings.postgres_port,
            dbname=settings.postgres_db,
            user=settings.api_database_user,
            password=settings.api_database_password.get_secret_value(),
            connect_timeout=settings.database_connect_timeout,
            application_name="ekp-health",
            # No transaction: with one, psycopg would first send BEGIN, a round trip more.
            autocommit=True,
        )
        try:
            # The server stops the query by itself when the deadline passes, even if the
            # client can no longer reach it. statement_timeout counts from the start of
            # each statement, so it is the time left now, after waiting for the lock and
            # connecting, and it is sent in the same message as the query, which costs
            # no round trip. PostgreSQL 13 and later time each statement of a message
            # separately, so the SELECT runs under the new value.
            left_ms = max(1, int((ends_at - loop.time()) * 1000))
            await connection.execute(f"SET statement_timeout = {left_ms}; SELECT 1")
        finally:
            await connection.close()


async def _stop(check: asyncio.Task[None]) -> None:
    """Stop `check` now, closing its connection, and wait only until it has stopped.

    A cancelled query does not stop at once: psycopg asks the server to cancel it and
    waits up to 10 seconds for the answer, to keep the connection usable. Cancelled
    again meanwhile, it closes the connection instead (psycopg issue #1435). The check
    discards its connection anyway, so it is cancelled until it stops. Its lock and its
    connection are released before this returns, so the next check never adds one.
    """
    interrupted = False
    while not check.done():
        check.cancel()
        try:
            await asyncio.wait({check}, timeout=_STOP_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            # The request itself was cancelled: stop the check all the same, then pass
            # the cancellation on.
            interrupted = True
    if interrupted:
        raise asyncio.CancelledError
