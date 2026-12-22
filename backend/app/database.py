"""PostgreSQL connectivity."""

import asyncio
import logging

import psycopg

from app.config import Settings

logger = logging.getLogger(__name__)

CHECK_TIMEOUT_SECONDS = 3


async def is_database_available(settings: Settings) -> bool:
    """Return whether PostgreSQL accepts a connection and answers a query in time."""
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_SECONDS):
            async with await psycopg.AsyncConnection.connect(
                host=settings.postgres_host,
                port=settings.postgres_port,
                dbname=settings.postgres_db,
                user=settings.postgres_user,
                password=settings.postgres_password.get_secret_value(),
            ) as connection:
                await connection.execute("SELECT 1")
    except (psycopg.Error, OSError, TimeoutError) as error:
        # Only the type: the message can contain connection details.
        logger.warning("Database check failed: %s", type(error).__name__)
        return False
    return True
