import asyncio
import inspect
from collections.abc import Callable, Iterable
from typing import Annotated, Any

import pytest
from fastapi import APIRouter, Depends
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from app.api import health
from app.config import Settings
from app.dependencies import get_engine
from app.main import ROUTERS, create_app

pytestmark = pytest.mark.usefixtures("fake_environment")


def test_health_is_ok_when_database_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    async def reachable(_: Settings, lock: asyncio.Lock) -> bool:
        assert isinstance(lock, asyncio.Lock)
        return True

    monkeypatch.setattr(health, "is_database_reachable", reachable)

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


def _async_routes_using_engine(routers: Iterable[APIRouter]) -> list[str]:
    """Paths of routes that reach the synchronous engine from `async def` code."""
    found = []
    for router in routers:
        for route in router.routes:
            if not isinstance(route, APIRoute):
                continue
            calls = _calls(route.dependant)
            if get_engine in calls and any(inspect.iscoroutinefunction(c) for c in calls):
                found.append(route.path)
    return found


def test_database_engine_is_never_used_from_async_code() -> None:
    """A blocking database call inside `async def` would stop the whole event loop."""
    assert _async_routes_using_engine(ROUTERS) == []


def test_engine_check_detects_async_use() -> None:
    """The check above must fail for an async route that uses the engine."""
    router = APIRouter()

    @router.get("/async")
    async def uses_engine_from_async(engine: Annotated[Engine, Depends(get_engine)]) -> None:
        pass

    @router.get("/sync")
    def uses_engine_from_thread(engine: Annotated[Engine, Depends(get_engine)]) -> None:
        pass

    @router.get("/no-engine")
    async def does_not_use_engine() -> None:
        pass

    assert _async_routes_using_engine([router]) == ["/async"]


def test_engine_is_closed_when_app_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app()
    disposed: list[bool] = []
    monkeypatch.setattr(app.state.engine, "dispose", lambda: disposed.append(True))

    with TestClient(app):
        assert disposed == []

    assert disposed == [True]
