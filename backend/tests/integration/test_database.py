"""Checks against the real database named by the POSTGRES_* variables."""

import asyncio

import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from app.config import Settings
from app.main import create_app

pytestmark = pytest.mark.integration


def test_health_is_ok_with_real_database() -> None:
    response = TestClient(create_app()).get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_is_unavailable_with_wrong_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_DATABASE_PASSWORD", "definitely-wrong")

    response = TestClient(create_app()).get("/health")

    assert response.status_code == 503


def test_statement_timeout_sent_with_the_query_applies_to_it() -> None:
    # The health check sends "SET statement_timeout = <ms>; SELECT 1" as one message
    # and relies on PostgreSQL timing each statement of it with the value then in force.
    settings = Settings()

    async def run() -> None:
        connection = await psycopg.AsyncConnection.connect(
            host=settings.postgres_host,
            port=settings.postgres_port,
            dbname=settings.postgres_db,
            user=settings.api_database_user,
            password=settings.api_database_password.get_secret_value(),
            autocommit=True,
        )
        try:
            with pytest.raises(psycopg.errors.QueryCanceled):
                await connection.execute("SET statement_timeout = 100; SELECT pg_sleep(5)")
        finally:
            await connection.close()

    asyncio.run(run())


def test_pgvector_works(api_engine: Engine) -> None:
    # The one-time setup installs the extension; the API role cannot.
    with api_engine.connect() as connection:
        version = connection.execute(
            text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
        ).scalar_one()
        distance = connection.execute(text("SELECT '[1,0]'::vector <=> '[0,1]'::vector")).scalar()

    assert version == "0.8.7"
    assert distance == 1.0
