import pytest
from pydantic import ValidationError

from app.config import (
    API_ROLE,
    MAX_API_CONNECTIONS,
    MAX_POOL_CONNECTIONS,
    OPERATOR_ROLE,
    OWNER_ROLE,
    WORKER_ROLE,
    MigrationSettings,
    Settings,
)
from app.main import create_app

pytestmark = pytest.mark.usefixtures("fake_environment")


def test_settings_come_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTGRES_HOST", "db.example")
    monkeypatch.setenv("POSTGRES_PORT", "6543")

    settings = Settings()

    assert settings.postgres_host == "db.example"
    assert settings.postgres_port == 6543
    assert settings.api_database_user == "ekp_api"
    assert settings.api_database_password.get_secret_value() == "api-secret"


def test_role_names_have_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("API_DATABASE_USER")
    monkeypatch.delenv("MIGRATION_DATABASE_USER")

    assert Settings().api_database_user == API_ROLE == "ekp_api"
    assert MigrationSettings().migration_database_user == OWNER_ROLE == "ekp_owner"


@pytest.mark.parametrize(
    ("variable", "settings", "name"),
    [
        ("API_DATABASE_USER", Settings, "other_api"),
        ("API_DATABASE_USER", Settings, "ekp_owner"),
        ("MIGRATION_DATABASE_USER", MigrationSettings, "other_owner"),
        ("MIGRATION_DATABASE_USER", MigrationSettings, "ekp_api"),
    ],
)
def test_other_role_names_are_refused(
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
    settings: type[Settings | MigrationSettings],
    name: str,
) -> None:
    # The migrations grant privileges to the fixed names; another name would connect as a
    # role without them, or with the wrong ones.
    monkeypatch.setenv(variable, name)

    with pytest.raises(ValidationError, match=variable.lower()):
        settings()


def test_role_names_match_the_migrations() -> None:
    from pathlib import Path

    versions = Path(__file__).parent.parent / "migrations" / "versions"
    sql = "".join(path.read_text() for path in versions.glob("*.py"))
    for role in (OWNER_ROLE, API_ROLE, WORKER_ROLE, OPERATOR_ROLE):
        assert role in sql
    setup = (Path(__file__).parent.parent.parent / "db" / "init" / "10-roles.sh").read_text()
    for variable, role in (
        ("OWNER_ROLE", OWNER_ROLE),
        ("API_ROLE", API_ROLE),
        ("WORKER_ROLE", WORKER_ROLE),
        ("OPERATOR_ROLE", OPERATOR_ROLE),
    ):
        assert f"\n{variable}={role}\n" in setup


def test_api_and_migrations_read_only_their_own_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POSTGRES_USER", "superuser")
    monkeypatch.setenv("POSTGRES_PASSWORD", "superuser-secret")

    api_fields = set(Settings.model_fields)
    migration_fields = set(MigrationSettings.model_fields)

    for fields in (api_fields, migration_fields):
        assert not fields & {"postgres_user", "postgres_password"}
    assert not any(name.startswith("migration_") for name in api_fields)
    assert not any(name.startswith("api_") for name in migration_fields)
    assert "superuser" not in Settings().model_dump_json()
    assert "superuser" not in MigrationSettings().model_dump_json()


def test_passwords_are_not_shown_in_representation() -> None:
    assert "api-secret" not in repr(Settings())
    assert "owner-secret" not in repr(MigrationSettings())


@pytest.mark.parametrize("name", ["POSTGRES_DB", "API_DATABASE_PASSWORD"])
def test_app_does_not_start_without_required_setting(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.delenv(name)

    with pytest.raises(ValidationError, match=name.lower()):
        create_app()


def test_migrations_do_not_run_without_their_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MIGRATION_DATABASE_PASSWORD")

    with pytest.raises(ValidationError, match="migration_database_password"):
        MigrationSettings()


def test_startup_error_does_not_reveal_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_POOL_SIZE", "not a number")

    with pytest.raises(ValidationError) as error:
        create_app()

    assert "api-secret" not in str(error.value)


@pytest.mark.parametrize(
    ("pool_size", "max_overflow"), [(MAX_POOL_CONNECTIONS, 0), (5, 4), (1, 8), (1, 0)]
)
def test_pool_within_connection_limit_is_accepted(
    monkeypatch: pytest.MonkeyPatch, pool_size: int, max_overflow: int
) -> None:
    monkeypatch.setenv("DATABASE_POOL_SIZE", str(pool_size))
    monkeypatch.setenv("DATABASE_MAX_OVERFLOW", str(max_overflow))

    settings = Settings()

    assert settings.database_pool_size + settings.database_max_overflow <= MAX_POOL_CONNECTIONS


@pytest.mark.parametrize(("pool_size", "max_overflow"), [(10, 0), (5, 5), (1, 9), (11, 0)])
def test_pool_above_connection_limit_is_rejected(
    monkeypatch: pytest.MonkeyPatch, pool_size: int, max_overflow: int
) -> None:
    monkeypatch.setenv("DATABASE_POOL_SIZE", str(pool_size))
    monkeypatch.setenv("DATABASE_MAX_OVERFLOW", str(max_overflow))

    with pytest.raises(ValidationError, match="must not exceed 9 connections"):
        Settings()


def test_pool_and_health_check_use_at_most_ten_connections() -> None:
    settings = Settings()

    assert MAX_API_CONNECTIONS == 10
    assert settings.database_pool_size + settings.database_max_overflow + 1 <= MAX_API_CONNECTIONS
