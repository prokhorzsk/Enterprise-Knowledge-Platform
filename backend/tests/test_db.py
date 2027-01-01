import uuid
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.pool import NullPool, QueuePool

from app.config import MigrationSettings, Settings
from app.db import create_api_engine, create_migration_engine, tenant_transaction, transaction

pytestmark = pytest.mark.usefixtures("fake_environment")

# Characters that need escaping in SQL, connection strings, URLs or shells.
TRICKY_PASSWORD = "p@ss:w/rd?#&= %'\"\\$`;"


def test_api_engine_uses_api_role_and_pool_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_POOL_SIZE", "3")
    monkeypatch.setenv("DATABASE_MAX_OVERFLOW", "2")

    engine = create_api_engine(Settings())

    assert engine.url.drivername == "postgresql+psycopg"
    assert engine.url.username == "ekp_api"
    assert isinstance(engine.pool, QueuePool)
    assert engine.pool.size() == 3
    # QueuePool has no public accessor for its overflow limit.
    assert engine.pool._max_overflow == 2


def test_migration_engine_uses_owner_role_without_pool() -> None:
    engine = create_migration_engine(MigrationSettings())

    assert engine.url.username == "ekp_owner"
    assert isinstance(engine.pool, NullPool)


@pytest.mark.parametrize("factory", ["api", "migration"])
def test_password_with_special_characters_reaches_driver_unchanged(
    monkeypatch: pytest.MonkeyPatch, factory: str
) -> None:
    monkeypatch.setenv("API_DATABASE_PASSWORD", TRICKY_PASSWORD)
    monkeypatch.setenv("MIGRATION_DATABASE_PASSWORD", TRICKY_PASSWORD)
    engine = (
        create_api_engine(Settings())
        if factory == "api"
        else create_migration_engine(MigrationSettings())
    )

    _, connect_kwargs = engine.dialect.create_connect_args(engine.url)

    assert connect_kwargs["password"] == TRICKY_PASSWORD
    assert TRICKY_PASSWORD not in str(engine.url)
    assert TRICKY_PASSWORD not in repr(engine)


def _memory_engine() -> Engine:
    # SQLite in memory is enough to check commit and rollback of the helper.
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE items (name TEXT)"))
    return engine


def _names(engine: Engine) -> list[str]:
    with engine.connect() as connection:
        return list(connection.execute(text("SELECT name FROM items")).scalars())


def test_transaction_commits_on_success() -> None:
    engine = _memory_engine()

    with transaction(engine) as connection:
        connection.execute(text("INSERT INTO items VALUES ('kept')"))

    assert _names(engine) == ["kept"]


def test_transaction_rolls_back_and_reraises_on_error() -> None:
    engine = _memory_engine()

    with pytest.raises(RuntimeError, match="boom"), transaction(engine) as connection:
        connection.execute(text("INSERT INTO items VALUES ('lost')"))
        raise RuntimeError("boom")

    assert _names(engine) == []


def _engine_with_set_config(calls: list[tuple[str, str, bool]]) -> Engine:
    """SQLite with a stand-in for PostgreSQL's set_config, which records its arguments."""
    engine = _memory_engine()

    @event.listens_for(engine, "connect")
    def add_set_config(dbapi_connection: Any, _: Any) -> None:
        def set_config(name: str, value: str, is_local: int) -> str:
            calls.append((name, value, bool(is_local)))
            return value

        dbapi_connection.create_function("set_config", 3, set_config)

    engine.dispose()  # the connection made by _memory_engine has no stand-in
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE IF NOT EXISTS items (name TEXT)"))
    return engine


def test_tenant_transaction_sets_the_tenant_for_the_transaction_only() -> None:
    calls: list[tuple[str, str, bool]] = []
    engine = _engine_with_set_config(calls)
    tenant = uuid.uuid4()

    with tenant_transaction(engine, tenant) as connection:
        connection.execute(text("INSERT INTO items VALUES ('kept')"))

    # is_local = true: commit and rollback both end the setting (checked against
    # PostgreSQL in tests/integration/test_tenant_isolation.py).
    assert calls == [("app.tenant_id", str(tenant), True)]
    assert _names(engine) == ["kept"]


def test_tenant_transaction_rolls_back_on_error() -> None:
    engine = _engine_with_set_config([])

    with pytest.raises(RuntimeError, match="boom"), tenant_transaction(engine, uuid.uuid4()) as c:
        c.execute(text("INSERT INTO items VALUES ('lost')"))
        raise RuntimeError("boom")

    assert _names(engine) == []


@pytest.mark.parametrize("tenant", [str(uuid.uuid4()), "", None, 1])
def test_tenant_transaction_refuses_anything_but_a_uuid(tenant: Any) -> None:
    calls: list[tuple[str, str, bool]] = []
    engine = _engine_with_set_config(calls)

    with pytest.raises(TypeError, match="must be a UUID"), tenant_transaction(engine, tenant):
        pass
    assert calls == []
