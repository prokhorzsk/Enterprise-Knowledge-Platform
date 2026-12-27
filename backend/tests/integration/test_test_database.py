"""The safeguards against destructive tests, checked against real databases."""

import os

import psycopg
import pytest
import sqlalchemy.exc
from alembic import command
from sqlalchemy import Engine, text

from app.config import MigrationSettings, Settings
from app.db import create_api_engine, create_migration_engine
from tests.database_guard import (
    TEST_DATABASE_MARKER,
    UnsafeTestDatabaseError,
    alembic_config_for,
    check_connected_database,
    guard_engine,
    verified_owner_connection,
)

pytestmark = pytest.mark.integration


def test_tests_run_against_the_test_database(use_test_database: str) -> None:
    assert os.environ["POSTGRES_DB"] == use_test_database
    assert MigrationSettings().postgres_db == use_test_database


def test_application_database_is_refused(
    monkeypatch: pytest.MonkeyPatch, application_database: str
) -> None:
    # Reads only: connecting to the application database here changes nothing in it.
    monkeypatch.setenv("POSTGRES_DB", application_database)
    engine = create_migration_engine(MigrationSettings())
    try:
        with (
            engine.connect() as connection,
            pytest.raises(UnsafeTestDatabaseError, match="not marked as a test database"),
        ):
            check_connected_database(connection, application_database)
    finally:
        engine.dispose()


def test_connection_to_another_database_is_refused(
    monkeypatch: pytest.MonkeyPatch, application_database: str, use_test_database: str
) -> None:
    monkeypatch.setenv("POSTGRES_DB", application_database)
    engine = create_migration_engine(MigrationSettings())
    try:
        with engine.connect() as connection, pytest.raises(UnsafeTestDatabaseError, match="but"):
            check_connected_database(connection, use_test_database)
    finally:
        engine.dispose()


def test_application_database_is_not_marked(
    monkeypatch: pytest.MonkeyPatch, application_database: str
) -> None:
    monkeypatch.setenv("POSTGRES_DB", application_database)
    engine = create_migration_engine(MigrationSettings())
    try:
        with engine.connect() as connection:
            mark = connection.execute(
                text(
                    "SELECT shobj_description(oid, 'pg_database') FROM pg_database "
                    "WHERE datname = current_database()"
                )
            ).scalar()
    finally:
        engine.dispose()

    assert mark is None


def _marks(engine: Engine, *names: str) -> dict[str, str | None]:
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT datname, shobj_description(oid, 'pg_database') FROM pg_database "
                "WHERE datname = ANY(:names)"
            ),
            {"names": list(names)},
        )
        return {name: mark for name, mark in rows}


def _engine_of(role: str) -> Engine:
    if role == "owner":
        return create_migration_engine(MigrationSettings())
    return create_api_engine(Settings())


@pytest.mark.parametrize("role", ["owner", "api"])
def test_roles_cannot_set_or_clear_the_mark(
    role: str, application_database: str, use_test_database: str
) -> None:
    # COMMENT ON DATABASE needs the database's owner or a superuser; the setup creates
    # both databases as the superuser. Each attempt runs in a transaction that is rolled
    # back, so even if one succeeded, nothing would stay changed.
    engine = guard_engine(_engine_of(role), use_test_database)
    try:
        with engine.connect() as connection:
            quote = connection.dialect.identifier_preparer.quote
            attempts = [
                f"COMMENT ON DATABASE {quote(application_database)} IS '{TEST_DATABASE_MARKER}'",
                f"COMMENT ON DATABASE {quote(use_test_database)} IS NULL",
                f"COMMENT ON DATABASE {quote(use_test_database)} IS 'changed'",
                "DELETE FROM pg_shdescription WHERE classoid = 'pg_database'::regclass",
            ]
            for statement in attempts:
                with pytest.raises(sqlalchemy.exc.ProgrammingError) as refused:
                    connection.execute(text(statement))
                connection.rollback()
                assert isinstance(refused.value.orig, psycopg.errors.InsufficientPrivilege)
        marks = _marks(engine, application_database, use_test_database)
    finally:
        engine.dispose()

    assert marks == {application_database: None, use_test_database: TEST_DATABASE_MARKER}


def test_databases_belong_to_neither_service_role(
    owner_engine: Engine, application_database: str, use_test_database: str
) -> None:
    with owner_engine.connect() as connection:
        owners = connection.execute(
            text("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = ANY(:names)"),
            {"names": [application_database, use_test_database]},
        ).scalars()
        service_roles = {MigrationSettings().migration_database_user, Settings().api_database_user}
        assert service_roles.isdisjoint(owners)


def test_guarded_engine_refuses_the_application_database(
    monkeypatch: pytest.MonkeyPatch, application_database: str, use_test_database: str
) -> None:
    # The check runs as the connection opens, before any statement of a test.
    monkeypatch.setenv("POSTGRES_DB", application_database)
    engine = guard_engine(create_migration_engine(MigrationSettings()), use_test_database)
    try:
        with pytest.raises(UnsafeTestDatabaseError, match="but the test database is"):
            engine.connect()
    finally:
        engine.dispose()


def test_migrations_use_only_the_checked_connection(
    monkeypatch: pytest.MonkeyPatch, use_test_database: str
) -> None:
    with verified_owner_connection(use_test_database) as connection:
        # Were env.py to open a connection of its own, it would fail: nothing listens
        # on port 1. The migrations succeed, so they ran on the checked connection.
        monkeypatch.setenv("POSTGRES_PORT", "1")
        command.upgrade(alembic_config_for(connection), "head")
        version = connection.execute(text("SELECT version_num FROM alembic_version")).scalar()

    assert version == "0001"
