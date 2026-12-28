from collections.abc import Iterator

import pytest

from app.config import get_settings


@pytest.fixture(autouse=True)
def fresh_settings() -> Iterator[None]:
    """Settings are cached per process, so tests that change the environment need a reset."""
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def fake_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Valid settings that point at no real database."""
    monkeypatch.setenv("POSTGRES_HOST", "127.0.0.1")
    monkeypatch.setenv("POSTGRES_PORT", "1")  # nothing listens here
    monkeypatch.setenv("POSTGRES_DB", "test")
    monkeypatch.setenv("API_DATABASE_USER", "test_api")
    monkeypatch.setenv("API_DATABASE_PASSWORD", "api-secret")
    monkeypatch.setenv("MIGRATION_DATABASE_USER", "test_owner")
    monkeypatch.setenv("MIGRATION_DATABASE_PASSWORD", "owner-secret")
    for name in (
        "API_DOCS_ENABLED",
        "DATABASE_POOL_SIZE",
        "DATABASE_MAX_OVERFLOW",
        "DATABASE_POOL_TIMEOUT",
        "DATABASE_CONNECT_TIMEOUT",
    ):
        monkeypatch.delenv(name, raising=False)
