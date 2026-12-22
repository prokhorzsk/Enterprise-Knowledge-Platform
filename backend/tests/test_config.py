import pytest
from pydantic import ValidationError

from app.config import Settings
from app.main import create_app

pytestmark = pytest.mark.usefixtures("fake_environment")


def test_settings_come_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTGRES_HOST", "db.example")
    monkeypatch.setenv("POSTGRES_PORT", "6543")

    settings = Settings()

    assert settings.postgres_host == "db.example"
    assert settings.postgres_port == 6543
    assert settings.postgres_password.get_secret_value() == "test-secret"


def test_password_is_not_shown_in_representation() -> None:
    assert "test-secret" not in repr(Settings())


@pytest.mark.parametrize("name", ["POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD"])
def test_app_does_not_start_without_required_setting(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.delenv(name)

    with pytest.raises(ValidationError, match=name.lower()):
        create_app()


def test_startup_error_does_not_reveal_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("POSTGRES_USER")

    with pytest.raises(ValidationError) as error:
        create_app()

    assert "test-secret" not in str(error.value)
