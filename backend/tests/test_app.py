import pytest
from fastapi.testclient import TestClient

from app.api import health
from app.config import Settings
from app.main import create_app

pytestmark = pytest.mark.usefixtures("fake_environment")


def test_health_is_ok_when_database_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    async def available(_: Settings) -> bool:
        return True

    monkeypatch.setattr(health, "is_database_available", available)

    response = TestClient(create_app()).get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_is_unavailable_when_database_refuses_connection() -> None:
    response = TestClient(create_app()).get("/health")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}


def test_api_documentation_is_off_by_default() -> None:
    client = TestClient(create_app())

    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def test_api_documentation_can_be_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_DOCS_ENABLED", "true")
    client = TestClient(create_app())

    assert client.get("/docs").status_code == 200
    assert "/health" in client.get("/openapi.json").json()["paths"]
