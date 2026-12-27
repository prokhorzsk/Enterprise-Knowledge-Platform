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

import psycopg
from sqlalchemy import URL, Connection, Engine, NullPool, create_engine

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


# docs/api.md: the health check reports the database as unavailable unless it can
# connect and run a query within this time.
HEALTH_CHECK_DEADLINE_SECONDS = 3.0


async def is_database_reachable(
    settings: Settings, lock: asyncio.Lock, deadline: float = HEALTH_CHECK_DEADLINE_SECONDS
) -> bool:
    """Return whether PostgreSQL accepts the API role and answers a query within `deadline`.

    One deadline covers waiting for `lock`, connecting, authenticating and the query.
    When it passes, the attempt is cancelled and its connection closed, so nothing keeps
    running afterwards. The server ends the query at the same deadline, even if the
    client cannot reach it. The connection is not taken from the pool: a pool cannot
    bound its own waiting time per call, and a blocked call in a thread cannot be
    cancelled.

    `lock` is one per process (see app.main): checks that arrive together connect one at
    a time, so the health check never uses more than its one connection of the API's 10.
    """
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(deadline) as scope, lock:
            when = scope.when()
            remaining = deadline if when is None else when - loop.time()
            connection = await psycopg.AsyncConnection.connect(
                host=settings.postgres_host,
                port=settings.postgres_port,
                dbname=settings.postgres_db,
                user=settings.api_database_user,
                password=settings.api_database_password.get_secret_value(),
                connect_timeout=settings.database_connect_timeout,
                application_name="ekp-health",
                # The time left after waiting for the lock, not the whole deadline.
                options=f"-c statement_timeout={max(1, int(remaining * 1000))}",
            )
            try:
                await connection.execute("SELECT 1")
            finally:
                await connection.close()
    except (psycopg.Error, OSError, TimeoutError) as error:
        # Only the type: the message can contain connection details.
        logger.warning("Database check failed: %s", type(error).__name__)
        return False
    return True
