import os
from collections.abc import Iterator

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, text

from app.config import OPERATOR_ROLE, WORKER_ROLE, MigrationSettings, Settings
from app.db import create_api_engine, create_migration_engine
from tests.database_guard import (
    alembic_config_for,
    check_connected_database,
    configured_test_database,
    guard_engine,
    role_engine,
    verified_owner_connection,
)

# Every table of the schema, emptied before each test that uses `database`.
SCHEMA_TABLES = ("chunks", "document_files", "documents", "access_tokens", "users", "tenants")


@pytest.fixture(scope="session")
def application_database() -> str:
    """Name of the application database, which the tests must never change."""
    return os.environ.get("POSTGRES_DB", "")


@pytest.fixture(scope="session", autouse=True)
def use_test_database(application_database: str) -> Iterator[str]:
    """Point every integration test at the test database, after checking that it is safe.

    The application, Alembic and its subprocesses all read POSTGRES_DB, so replacing it
    for the whole session covers them all. If a check fails, no integration test runs.
    """
    test_db = configured_test_database(application_database, os.environ.get("TEST_POSTGRES_DB", ""))
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("POSTGRES_DB", test_db)
        engine = create_migration_engine(MigrationSettings())
        try:
            with engine.connect() as connection:
                check_connected_database(connection, test_db)
        finally:
            engine.dispose()
        yield test_db


@pytest.fixture
def alembic_config(use_test_database: str) -> Iterator[Config]:
    with verified_owner_connection(use_test_database) as connection:
        yield alembic_config_for(connection)
    # Other tests expect the schema at the latest revision. A new Config, because a
    # test may have pointed its own at other scripts.
    with verified_owner_connection(use_test_database) as connection:
        command.upgrade(alembic_config_for(connection), "head")


@pytest.fixture
def owner_engine(use_test_database: str) -> Iterator[Engine]:
    engine = guard_engine(create_migration_engine(MigrationSettings()), use_test_database)
    yield engine
    engine.dispose()


@pytest.fixture
def api_engine(use_test_database: str) -> Iterator[Engine]:
    engine = guard_engine(create_api_engine(Settings()), use_test_database)
    yield engine
    engine.dispose()


@pytest.fixture
def worker_engine(use_test_database: str) -> Iterator[Engine]:
    engine = role_engine(WORKER_ROLE, use_test_database)
    yield engine
    engine.dispose()


@pytest.fixture
def operator_engine(use_test_database: str) -> Iterator[Engine]:
    engine = role_engine(OPERATOR_ROLE, use_test_database)
    yield engine
    engine.dispose()


@pytest.fixture
def database(use_test_database: str, owner_engine: Engine) -> Engine:
    """The test database at the latest revision, with empty tables. Returns the owner's engine.

    The owner is not bound by Row-Level Security, so tests prepare their data with it and
    then act as the role under test.
    """
    with verified_owner_connection(use_test_database) as connection:
        command.upgrade(alembic_config_for(connection), "head")
    with owner_engine.begin() as connection:
        connection.execute(text(f"TRUNCATE {', '.join(SCHEMA_TABLES)}"))
    return owner_engine


@pytest.fixture
def alembic_cli_env(use_test_database: str) -> dict[str, str]:
    """Environment for running the `alembic` command in a subprocess.

    A subprocess opens its own connection, which the tests cannot check. So it is used
    only for `alembic upgrade head` once the test database is at head: the command the
    `migrate` service runs, which changes nothing then. POSTGRES_DB is set explicitly.
    """
    with verified_owner_connection(use_test_database) as connection:
        command.upgrade(alembic_config_for(connection), "head")
    return {**os.environ, "POSTGRES_DB": use_test_database}
