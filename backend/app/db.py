"""PostgreSQL access through SQLAlchemy Core.

The engine is synchronous. Call it only from synchronous code: FastAPI runs `def`
endpoints and dependencies in a thread pool, so they do not block the event loop.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import URL, Connection, Engine, NullPool, create_engine, text
from sqlalchemy.exc import SQLAlchemyError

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


def is_database_available(engine: Engine) -> bool:
    """Return whether PostgreSQL accepts a connection and answers a query."""
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as error:
        # Only the type: the message can contain connection details.
        logger.warning("Database check failed: %s", type(error).__name__)
        return False
    return True
