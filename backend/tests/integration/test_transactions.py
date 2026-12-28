"""Connection pool and transactions of the API role, against PostgreSQL."""

import os
from collections.abc import Iterator

import pytest
import sqlalchemy.exc
from sqlalchemy import Engine, text
from sqlalchemy.pool import QueuePool

from app.config import Settings
from app.db import create_api_engine, transaction

pytestmark = pytest.mark.integration


@pytest.fixture
def single_connection_engine(monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    """A pool of one connection: every transaction reuses the same session."""
    monkeypatch.setenv("DATABASE_POOL_SIZE", "1")
    monkeypatch.setenv("DATABASE_MAX_OVERFLOW", "0")
    monkeypatch.setenv("DATABASE_POOL_TIMEOUT", "1")
    engine = create_api_engine(Settings())
    with engine.begin() as connection:
        # Temporary tables belong to the session, so the API role may create them.
        connection.execute(text("CREATE TEMPORARY TABLE items (name text)"))
    yield engine
    engine.dispose()


def _names(engine: Engine) -> list[str]:
    with transaction(engine) as connection:
        return list(connection.execute(text("SELECT name FROM items ORDER BY name")).scalars())


def test_password_from_environment_is_used_unchanged(api_engine: Engine) -> None:
    # CI passwords contain characters such as $ " \ @ : / % # and spaces.
    with api_engine.connect() as connection:
        user = connection.execute(text("SELECT current_user")).scalar()

    assert user == os.environ.get("API_DATABASE_USER", "ekp_api")


def test_commit_keeps_changes(single_connection_engine: Engine) -> None:
    with transaction(single_connection_engine) as connection:
        connection.execute(text("INSERT INTO items VALUES ('kept')"))

    assert _names(single_connection_engine) == ["kept"]


def test_error_rolls_back_and_returns_connection(single_connection_engine: Engine) -> None:
    with pytest.raises(RuntimeError), transaction(single_connection_engine) as connection:
        connection.execute(text("INSERT INTO items VALUES ('lost')"))
        raise RuntimeError("boom")

    pool = single_connection_engine.pool
    assert isinstance(pool, QueuePool)
    assert pool.checkedout() == 0
    assert _names(single_connection_engine) == []


def test_failed_statement_does_not_poison_the_connection(
    single_connection_engine: Engine,
) -> None:
    with (
        pytest.raises(sqlalchemy.exc.DataError),
        transaction(single_connection_engine) as connection,
    ):
        connection.execute(text("SELECT 1 / 0"))

    assert _names(single_connection_engine) == []


def test_transaction_local_setting_ends_with_transaction(
    single_connection_engine: Engine,
) -> None:
    with transaction(single_connection_engine) as connection:
        connection.execute(text("SELECT set_config('app.example', 'first', true)"))
        assert connection.execute(text("SELECT current_setting('app.example')")).scalar() == (
            "first"
        )

    with transaction(single_connection_engine) as connection:
        value = connection.execute(text("SELECT current_setting('app.example', true)")).scalar()

    assert value in (None, "")


def test_pool_never_opens_more_connections_than_allowed(
    single_connection_engine: Engine,
) -> None:
    with single_connection_engine.connect(), pytest.raises(sqlalchemy.exc.TimeoutError):
        single_connection_engine.connect()


def test_role_limits_apply_to_api_connections(api_engine: Engine) -> None:
    with api_engine.connect() as connection:
        settings = {
            name: connection.execute(text(f"SHOW {name}")).scalar()
            for name in ("statement_timeout", "lock_timeout", "idle_in_transaction_session_timeout")
        }

    assert settings == {
        "statement_timeout": "10s",
        "lock_timeout": "5s",
        "idle_in_transaction_session_timeout": "15s",
    }
