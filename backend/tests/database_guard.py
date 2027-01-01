"""Safeguards that keep destructive tests away from the application database.

Integration tests downgrade migrations and write data, so they run only against a
database that is explicitly configured, differs from the application database, and is
marked by the one-time setup (db/init/10-roles.sh). A name ending in `_test` is required
too, but is not enough on its own: the mark proves that the setup created the database
for tests, and only the superuser can set it.
"""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from alembic.config import Config
from sqlalchemy import URL, Connection, Engine, create_engine, event, text

from app.config import (
    API_ROLE,
    OPERATOR_ROLE,
    OWNER_ROLE,
    WORKER_ROLE,
    DatabaseLocation,
    MigrationSettings,
    Settings,
)
from app.db import create_api_engine, create_migration_engine

BACKEND = Path(__file__).parent.parent

# Keep in step with TEST_DATABASE_MARKER in db/init/10-roles.sh.
TEST_DATABASE_MARKER = "ekp:integration-test-database"
SYSTEM_DATABASES = frozenset({"postgres", "template0", "template1"})
# The name and the mark of the database the session is connected to.
CONNECTED_DATABASE_QUERY = (
    "SELECT datname, shobj_description(oid, 'pg_database') "
    "FROM pg_database WHERE datname = current_database()"
)


class UnsafeTestDatabaseError(RuntimeError):
    """The configured database must not be used by destructive tests."""


def configured_test_database(app_db: str, test_db: str) -> str:
    """Return the configured test database, or refuse an unsafe configuration.

    Takes the two names, not the environment: a failing test prints the arguments of
    the functions in its traceback, and the environment holds passwords.
    """
    if not test_db:
        raise UnsafeTestDatabaseError("TEST_POSTGRES_DB is not set")
    if not app_db:
        raise UnsafeTestDatabaseError(
            "POSTGRES_DB is not set, so the tests cannot make sure they avoid it"
        )
    if test_db == app_db:
        raise UnsafeTestDatabaseError("TEST_POSTGRES_DB must differ from POSTGRES_DB")
    if test_db in SYSTEM_DATABASES:
        raise UnsafeTestDatabaseError("TEST_POSTGRES_DB must not be a system database")
    if not test_db.endswith("_test"):
        raise UnsafeTestDatabaseError("TEST_POSTGRES_DB must end with _test")
    return test_db


def check_connected_database(connection: Connection, expected_name: str) -> None:
    """Refuse unless the connection is to `expected_name` and that database is marked."""
    name, mark = connection.execute(text(CONNECTED_DATABASE_QUERY)).one()
    check_database(name, mark, expected_name)


def guard_engine(engine: Engine, expected_name: str) -> Engine:
    """Check every connection the engine opens, before anything can use it.

    A connection that is not to the marked test database is refused as it is opened,
    so no statement of a test can reach another database, even after a reconnect.
    """

    @event.listens_for(engine, "connect")
    def check_new_connection(dbapi_connection: Any, _: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(CONNECTED_DATABASE_QUERY)
            name, mark = cursor.fetchone()
        finally:
            cursor.close()
        # The query opened a transaction; the connection must reach SQLAlchemy idle.
        dbapi_connection.rollback()
        check_database(name, mark, expected_name)

    return engine


def check_database(name: str, mark: str | None, expected_name: str) -> None:
    """Refuse unless `name` is `expected_name` and carries the test mark."""
    if name != expected_name:
        raise UnsafeTestDatabaseError(
            f"Connected to {name!r}, but the test database is {expected_name!r}"
        )
    if mark != TEST_DATABASE_MARKER:
        raise UnsafeTestDatabaseError(
            f"Database {name!r} is not marked as a test database. "
            "Run db/init/10-roles.sh with TEST_POSTGRES_DB set to create it."
        )


@contextmanager
def verified_owner_connection(test_db: str) -> Iterator[Connection]:
    """A connection of the owner role that is checked to be to the marked test database."""
    engine = guard_engine(create_migration_engine(MigrationSettings()), test_db)
    try:
        with engine.connect() as connection:
            check_connected_database(connection, test_db)
            connection.rollback()  # leave it idle, as env.py expects
            yield connection
    finally:
        engine.dispose()


def alembic_config_for(connection: Connection) -> Config:
    """Alembic configuration that migrates on `connection` and opens no other one.

    migrations/env.py uses a connection given in `attributes` instead of connecting
    by itself, so the migrations run on exactly the connection that was checked.
    """
    config = Config(BACKEND / "alembic.ini")
    config.attributes["connection"] = connection
    return config


# The worker and the operator have no settings of their own yet; their tests read the
# password from the same variables that db/init/10-roles.sh reads.
_PASSWORD_VARIABLES = {
    WORKER_ROLE: "WORKER_DATABASE_PASSWORD",
    OPERATOR_ROLE: "OPERATOR_DATABASE_PASSWORD",
}


def role_engine(role: str, test_db: str, pool_size: int = 5) -> Engine:
    """A guarded engine of `role`: every connection it opens is checked to be to `test_db`.

    The API and the owner use the engines of the application, with their real settings.
    """
    if role == OWNER_ROLE:
        engine = create_migration_engine(MigrationSettings())
    elif role == API_ROLE:
        engine = create_api_engine(Settings())
    elif role in _PASSWORD_VARIABLES:
        location = DatabaseLocation()
        engine = create_engine(
            URL.create(
                "postgresql+psycopg",
                username=role,
                password=os.environ[_PASSWORD_VARIABLES[role]],
                host=location.postgres_host,
                port=location.postgres_port,
                database=location.postgres_db,
            ),
            pool_size=pool_size,
            max_overflow=0,
            pool_timeout=5,
            hide_parameters=True,
            connect_args={"connect_timeout": 5, "application_name": f"ekp-test-{role}"},
        )
    else:
        raise ValueError(f"Unknown role {role!r}")
    return guard_engine(engine, test_db)
