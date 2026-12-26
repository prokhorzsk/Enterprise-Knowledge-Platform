import inspect
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from app.api import health
from app.dependencies import get_engine
from app.main import ROUTERS, create_app

pytestmark = pytest.mark.usefixtures("fake_environment")


def test_health_is_ok_when_database_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    def available(_: Engine) -> bool:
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


def _calls(dependant: Dependant) -> list[Callable[..., Any]]:
    calls = [dependant.call] if dependant.call else []
    for dependency in dependant.dependencies:
        calls += _calls(dependency)
    return calls


def test_database_is_never_used_from_async_code() -> None:
    """A blocking database call inside `async def` would stop the whole event loop."""
    routes = [route for router in ROUTERS for route in router.routes if isinstance(route, APIRoute)]
    checked = 0

    for route in routes:
        calls = _calls(route.dependant)
        if get_engine in calls:
            checked += 1
            async_calls = [call for call in calls if inspect.iscoroutinefunction(call)]
            assert async_calls == [], f"{route.path} uses the database from async code"

    assert checked > 0, "no route uses the database, so the check proves nothing"


def test_engine_is_closed_when_app_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app()
    disposed: list[bool] = []
    monkeypatch.setattr(app.state.engine, "dispose", lambda: disposed.append(True))

    with TestClient(app):
        assert disposed == []

    assert disposed == [True]
