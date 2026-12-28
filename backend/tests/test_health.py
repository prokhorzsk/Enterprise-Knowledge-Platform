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
from tests.fake_postgres import HangingAfterLogin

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
    # Each request may connect in turn once the one before it gave up; never two at once.
    assert silent_server.accepted >= 1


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


class RecordingConnection:
    """A connection that answers at once and keeps what it was asked."""

    def __init__(self) -> None:
        self.queries: list[str] = []
        self.closed = False

    async def execute(self, query: str) -> None:
        self.queries.append(query)

    async def close(self) -> None:
        self.closed = True


def _record_connect(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], RecordingConnection]:
    seen: dict[str, Any] = {}
    connection = RecordingConnection()

    async def connect(**kwargs: Any) -> RecordingConnection:
        seen.update(kwargs)
        return connection

    monkeypatch.setattr(db.psycopg.AsyncConnection, "connect", connect)
    return seen, connection


def _statement_timeout_ms(query: str) -> int:
    setting, select = query.split("; ")
    assert select == "SELECT 1"
    return int(setting.removeprefix("SET statement_timeout = "))


def test_server_side_limit_matches_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    seen, connection = _record_connect(monkeypatch)

    assert asyncio.run(is_database_reachable(Settings(), asyncio.Lock())) is True

    assert seen["user"] == "test_api"
    assert seen["password"] == "api-secret"
    assert seen["autocommit"] is True  # no BEGIN, which would cost a round trip
    assert "options" not in seen
    [query] = connection.queries  # one message: setting and query together
    assert 2900 < _statement_timeout_ms(query) <= 3000
    assert connection.closed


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
    _, connection = _record_connect(monkeypatch)

    async def check_after_waiting() -> bool:
        lock = asyncio.Lock()
        await lock.acquire()
        asyncio.get_running_loop().call_later(0.5, lock.release)
        return await is_database_reachable(Settings(), lock, deadline=2.0)

    assert asyncio.run(check_after_waiting()) is True
    assert 1300 < _statement_timeout_ms(connection.queries[0]) < 1600


def test_statement_timeout_is_the_time_left_after_connecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = RecordingConnection()

    async def slow_connect(**_: Any) -> RecordingConnection:
        await asyncio.sleep(0.5)
        return connection

    monkeypatch.setattr(db.psycopg.AsyncConnection, "connect", slow_connect)

    assert asyncio.run(is_database_reachable(Settings(), asyncio.Lock(), deadline=2.0)) is True
    assert 1300 < _statement_timeout_ms(connection.queries[0]) < 1600


@pytest.fixture
def hanging_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[HangingAfterLogin]:
    server = HangingAfterLogin()
    monkeypatch.setenv("POSTGRES_PORT", str(server.port))
    monkeypatch.setenv("DATABASE_CONNECT_TIMEOUT", "10")
    yield server
    server.close()


def _wait_until(condition: Any, timeout: float) -> bool:
    ends = time.monotonic() + timeout
    while time.monotonic() < ends:
        if condition():
            return True
        time.sleep(0.02)
    return bool(condition())


def test_database_hanging_after_login_gives_503_within_deadline(
    hanging_server: HangingAfterLogin,
) -> None:
    # The login succeeds, then the server never answers the query, nor the request to
    # cancel it. psycopg alone would wait up to 10 seconds more to cancel the query.
    started = time.monotonic()
    response = TestClient(create_app()).get("/health")
    elapsed = time.monotonic() - started

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
    assert HEALTH_CHECK_DEADLINE_SECONDS - 0.5 < elapsed < HEALTH_CHECK_DEADLINE_SECONDS + 0.5
    [query] = hanging_server.queries  # sent once, never answered
    assert query.endswith("; SELECT 1")
    # Nothing stays connected: neither the session nor a request to cancel its query.
    assert _wait_until(lambda: hanging_server.connections_open == 0, timeout=1.0)
    assert hanging_server.most_sessions_open == 1


def test_hanging_check_releases_the_lock(hanging_server: HangingAfterLogin) -> None:
    # A second check after the first one gave up does not wait for it: it connects at
    # once and runs into its own deadline, not into the end of the first one's.
    with TestClient(create_app()) as client:
        first = client.get("/health")
        started = time.monotonic()
        second = client.get("/health")
        elapsed = time.monotonic() - started

    assert [first.status_code, second.status_code] == [503, 503]
    assert elapsed < HEALTH_CHECK_DEADLINE_SECONDS + 0.5
    assert len(hanging_server.queries) == 2
    assert hanging_server.most_sessions_open == 1


def test_concurrent_checks_hanging_after_login_use_one_session(
    hanging_server: HangingAfterLogin,
) -> None:
    with TestClient(create_app()) as client, ThreadPoolExecutor(max_workers=4) as pool:
        started = time.monotonic()
        responses = list(pool.map(lambda _: client.get("/health"), range(4)))
        elapsed = time.monotonic() - started

    assert [response.status_code for response in responses] == [503] * 4
    assert elapsed < HEALTH_CHECK_DEADLINE_SECONDS + 0.5
    assert hanging_server.most_sessions_open == 1
    assert _wait_until(lambda: hanging_server.connections_open == 0, timeout=1.0)


class StubbornConnection:
    """A query that, once cancelled, still waits 10 seconds unless cancelled again.

    This is what psycopg does to cancel a query in the server and keep the connection.
    """

    def __init__(self) -> None:
        self.cancellations = 0
        self.closed = False

    async def execute(self, query: str) -> None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            self.cancellations += 1
            await asyncio.sleep(10)  # a second cancellation ends this
            raise

    async def close(self) -> None:
        self.closed = True


def test_check_is_stopped_even_if_cancelling_its_query_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = StubbornConnection()

    async def connect(**_: Any) -> StubbornConnection:
        return connection

    monkeypatch.setattr(db.psycopg.AsyncConnection, "connect", connect)

    async def check() -> tuple[bool, bool]:
        lock = asyncio.Lock()
        reachable = await is_database_reachable(Settings(), lock, deadline=0.3)
        return reachable, lock.locked()

    started = time.monotonic()
    reachable, locked = asyncio.run(check())

    assert reachable is False
    assert time.monotonic() - started < 0.6
    assert connection.cancellations == 1
    assert connection.closed
    assert not locked


def test_cancelled_request_stops_its_check(monkeypatch: pytest.MonkeyPatch) -> None:
    # A client that goes away cancels the request; its check must not keep running.
    connection = StubbornConnection()

    async def connect(**_: Any) -> StubbornConnection:
        return connection

    monkeypatch.setattr(db.psycopg.AsyncConnection, "connect", connect)

    async def cancel_request_midway() -> bool:
        lock = asyncio.Lock()
        request = asyncio.create_task(is_database_reachable(Settings(), lock))
        await asyncio.sleep(0.1)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        return lock.locked()

    started = time.monotonic()
    locked = asyncio.run(cancel_request_midway())

    assert time.monotonic() - started < 0.5
    assert connection.closed
    assert not locked
