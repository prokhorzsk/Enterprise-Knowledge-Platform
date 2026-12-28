"""Alembic environment: runs migrations as the schema owner.

Credentials come only from MIGRATION_DATABASE_USER and MIGRATION_DATABASE_PASSWORD.
"""

import logging
from logging.config import fileConfig

from alembic import context
from sqlalchemy import Connection, text
from sqlalchemy.exc import SQLAlchemyError

from app.config import MigrationSettings
from app.db import create_migration_engine

# Any fixed number works, as long as no other code uses it for an advisory lock.
MIGRATION_LOCK_ID = 7_391_006_201
LOCK_TIMEOUT = "10s"  # how long a migration waits for a table lock held by a service

logger = logging.getLogger("alembic.env")

config = context.config
if config.config_file_name is not None:
    # Keep loggers created before this point, such as those of a test run.
    fileConfig(config.config_file_name, disable_existing_loggers=False)


def run_migrations(connection: Connection, lock_wait_seconds: int) -> None:
    # A session lock: it outlives the transaction of each migration. Two runs at the same
    # time, for example two `migrate` containers, therefore apply migrations one by one.
    # lock_timeout also limits the wait for an advisory lock. The value is a validated int.
    connection.execute(text(f"SET lock_timeout = '{lock_wait_seconds}s'"))
    connection.execute(text("SELECT pg_advisory_lock(:id)"), {"id": MIGRATION_LOCK_ID})
    connection.commit()
    try:
        connection.execute(text(f"SET lock_timeout = '{LOCK_TIMEOUT}'"))
        connection.commit()
        context.configure(connection=connection, transaction_per_migration=True)
        with context.begin_transaction():
            context.run_migrations()
    finally:
        try:
            # A failed migration leaves its transaction open; end it, or the unlock fails too.
            if connection.in_transaction():
                connection.rollback()
            connection.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": MIGRATION_LOCK_ID})
            connection.commit()
        except SQLAlchemyError as error:
            # The connection is broken. PostgreSQL ends the lock with the session, and the
            # error of the migration, if any, is the one to report.
            logger.warning("Migration lock released with the connection: %s", type(error).__name__)


def run_migrations_online() -> None:
    settings = MigrationSettings()
    # A caller may pass its own connection, as the integration tests do with one they
    # have checked to be to the test database. Then no other connection is opened.
    given = config.attributes.get("connection")
    if given is not None:
        if not isinstance(given, Connection):
            raise TypeError("config.attributes['connection'] must be a SQLAlchemy Connection")
        run_migrations(given, settings.migration_lock_wait_seconds)
        return
    engine = create_migration_engine(settings)
    try:
        with engine.connect() as connection:
            run_migrations(connection, settings.migration_lock_wait_seconds)
    finally:
        engine.dispose()


if context.is_offline_mode():
    # Offline mode would write the database address into the generated SQL.
    raise SystemExit("Offline migrations (--sql) are not supported.")
run_migrations_online()
