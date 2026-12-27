"""Deadline of the health check (docs/api.md: connect and run a query within 3 seconds)."""

import asyncio
import socket
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import db
from app.config import Settings
from app.db import HEALTH_CHECK_DEADLINE_SECONDS, is_database_reachable
from app.main import create_app

pytestmark = pytest.mark.usefixtures("fake_environment")


class SilentServer:
    """Accepts TCP connections and never answers, like a PostgreSQL that hangs."""

    def __init__(self) -> None:
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.closed_by_client = threading.Event()
        self._connections: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def accepted(self) -> int:
        return len(self._connections)

    def _accept(self) -> None:
        # Every connection is accepted, so that a second one would be counted.
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return  # closed
            self._connections.append(connection)
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection: socket.socket) -> None:
        connection.settimeout(30)
        try:
            while connection.recv(4096):  # the client's startup message, then nothing
                pass
            self.closed_by_client.set()  # recv returned b"": the client closed
        except OSError:
            pass

    def close(self) -> None:
        self.listener.close()
        for connection in self._connections:
            connection.close()


@pytest.fixture
def silent_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[SilentServer]:
    server = SilentServer()
    monkeypatch.setenv("POSTGRES_PORT", str(server.port))
    yield server
    server.close()


def test_deadline_is_three_seconds() -> None:
    assert HEALTH_CHECK_DEADLINE_SECONDS == 3.0


def test_hanging_database_gives_503_within_deadline_and_closes_connection(
    silent_server: SilentServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The real deadline, against a real socket. connect_timeout is longer, so only the
    # overall deadline can end the attempt in time.
    monkeypatch.setenv("DATABASE_CONNECT_TIMEOUT", "10")
    started = time.monotonic()
    response = TestClient(create_app()).get("/health")
    elapsed = time.monotonic() - started

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
    assert HEALTH_CHECK_DEADLINE_SECONDS - 0.5 < elapsed < HEALTH_CHECK_DEADLINE_SECONDS + 1.0
    # Nothing keeps waiting on the hanging server once the response is sent.
    assert silent_server.closed_by_client.wait(timeout=1.0)


def test_concurrent_checks_share_one_connection_and_one_deadline(
    silent_server: SilentServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Several requests while the database hangs: one connects, the others wait for it,
    # and the wait counts towards their deadline. All answer 503 within the deadline.
    # A request that arrived a little later may connect after the first one gave up,
    # so the number of connections open at the same time is what must stay at one.
    monkeypatch.setenv("DATABASE_CONNECT_TIMEOUT", "10")
    real_connect = psycopg.AsyncConnection.connect
    open_now = 0
    most_open = 0

    async def counting_connect(**kwargs: Any) -> psycopg.AsyncConnection[Any]:
        nonlocal open_now, most_open
        open_now += 1
        most_open = max(most_open, open_now)
        try:
            return await real_connect(**kwargs)
        finally:
            open_now -= 1  # it never succeeds here: the server does not answer

    monkeypatch.setattr(db.psycopg.AsyncConnection, "connect", counting_connect)

    with TestClient(create_app()) as client, ThreadPoolExecutor(max_workers=4) as pool:
        started = time.monotonic()
        responses = list(pool.map(lambda _: client.get("/health"), range(4)))
        elapsed = time.monotonic() - started

    assert [response.status_code for response in responses] == [503] * 4
    assert elapsed < HEALTH_CHECK_DEADLINE_SECONDS + 1.0
    assert most_open == 1
    assert 1 <= silent_server.accepted < 4


def test_unavailable_database_gives_503_at_once() -> None:
    # Port 1 refuses connections (fake_environment).
    started = time.monotonic()
    response = TestClient(create_app()).get("/health")

    assert response.status_code == 503
    assert time.monotonic() - started < 1.0


class SlowConnection:
    """A connection whose query never finishes."""

    def __init__(self) -> None:
        self.query_cancelled = False
        self.closed = False

    async def execute(self, query: str) -> None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            self.query_cancelled = True
            raise

    async def close(self) -> None:
        self.closed = True


def test_slow_query_is_cancelled_and_connection_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = SlowConnection()

    async def connect(**_: Any) -> SlowConnection:
        return connection

    monkeypatch.setattr(db.psycopg.AsyncConnection, "connect", connect)

    started = time.monotonic()
    reachable = asyncio.run(is_database_reachable(Settings(), asyncio.Lock(), deadline=0.3))

    assert reachable is False
    assert time.monotonic() - started < 1.0
    assert connection.query_cancelled
    assert connection.closed


def test_slow_connect_is_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    cancelled = []

    async def connect(**_: Any) -> None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    monkeypatch.setattr(db.psycopg.AsyncConnection, "connect", connect)

    assert asyncio.run(is_database_reachable(Settings(), asyncio.Lock(), deadline=0.3)) is False
    assert cancelled == [True]


def test_server_side_limit_matches_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def connect(**kwargs: Any) -> None:
        seen.update(kwargs)
        raise psycopg.OperationalError("refused")

    monkeypatch.setattr(db.psycopg.AsyncConnection, "connect", connect)
    asyncio.run(is_database_reachable(Settings(), asyncio.Lock()))

    timeout_ms = int(seen["options"].removeprefix("-c statement_timeout="))
    assert 2900 < timeout_ms <= 3000
    assert seen["user"] == "test_api"
    assert seen["password"] == "api-secret"


def test_failure_is_logged_without_details(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING"):
        assert asyncio.run(is_database_reachable(Settings(), asyncio.Lock())) is False

    assert caplog.messages == ["Database check failed: OperationalError"]
    assert "api-secret" not in caplog.text


def test_concurrent_calls_connect_one_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    active = 0
    most_active = 0

    class QuickConnection:
        async def execute(self, query: str) -> None:
            await asyncio.sleep(0.02)

        async def close(self) -> None:
            nonlocal active
            active -= 1

    async def connect(**_: Any) -> QuickConnection:
        nonlocal active, most_active
        active += 1
        most_active = max(most_active, active)
        await asyncio.sleep(0.02)
        return QuickConnection()

    monkeypatch.setattr(db.psycopg.AsyncConnection, "connect", connect)

    async def check_together() -> list[bool]:
        lock = asyncio.Lock()
        return list(
            await asyncio.gather(*(is_database_reachable(Settings(), lock) for _ in range(5)))
        )

    assert asyncio.run(check_together()) == [True] * 5
    assert most_active == 1


def test_waiting_for_the_lock_counts_towards_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    async def connect(**_: Any) -> None:
        calls.append(True)
        raise psycopg.OperationalError("not expected")

    monkeypatch.setattr(db.psycopg.AsyncConnection, "connect", connect)

    async def check_while_another_holds_the_lock() -> tuple[bool, float]:
        lock = asyncio.Lock()
        async with lock:  # another check, still connecting
            started = time.monotonic()
            # The outer limit turns a check that waits past its deadline into a failure,
            # not a hanging test.
            reachable = await asyncio.wait_for(
                is_database_reachable(Settings(), lock, deadline=0.3), timeout=2.0
            )
            return reachable, time.monotonic() - started

    reachable, elapsed = asyncio.run(check_while_another_holds_the_lock())

    assert reachable is False
    assert 0.25 < elapsed < 1.0
    assert calls == []  # it gave up without connecting


def test_statement_timeout_is_the_time_left_after_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def connect(**kwargs: Any) -> None:
        seen.update(kwargs)
        raise psycopg.OperationalError("refused")

    monkeypatch.setattr(db.psycopg.AsyncConnection, "connect", connect)

    async def check_after_waiting() -> None:
        lock = asyncio.Lock()
        await lock.acquire()
        asyncio.get_running_loop().call_later(0.5, lock.release)
        await is_database_reachable(Settings(), lock, deadline=2.0)

    asyncio.run(check_after_waiting())

    timeout_ms = int(seen["options"].removeprefix("-c statement_timeout="))
    assert 1300 < timeout_ms < 1600
