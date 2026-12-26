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
LOCK_WAIT = "60s"  # how long a second migration run waits for the first one
LOCK_TIMEOUT = "10s"  # how long a migration waits for a table lock held by a service

logger = logging.getLogger("alembic.env")

config = context.config
if config.config_file_name is not None:
    # Keep loggers created before this point, such as those of a test run.
    fileConfig(config.config_file_name, disable_existing_loggers=False)


def run_migrations(connection: Connection) -> None:
    # A session lock: it outlives the transaction of each migration. Two runs at the same
    # time, for example two `migrate` containers, therefore apply migrations one by one.
    connection.execute(text(f"SET lock_timeout = '{LOCK_WAIT}'"))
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
    engine = create_migration_engine(MigrationSettings())
    try:
        with engine.connect() as connection:
            run_migrations(connection)
    finally:
        engine.dispose()


if context.is_offline_mode():
    # Offline mode would write the database address into the generated SQL.
    raise SystemExit("Offline migrations (--sql) are not supported.")
run_migrations_online()
