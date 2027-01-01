"""Tenant isolation through Row-Level Security and the tenant context.

The cases of docs/data-model.md, "Isolation tests", that the database itself can show.
The cases about endpoints and the model (AC-5, AC-15) need the API and come with it.
"""

import threading
from collections.abc import Iterator
from dataclasses import dataclass
from uuid import UUID

import psycopg
import pytest
import sqlalchemy.exc
from sqlalchemy import Engine, text

from app.config import Settings
from app.db import create_api_engine, tenant_transaction
from tests.database_guard import guard_engine
from tests.integration import factories
from tests.integration.checks import changed, refused, run

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class Tenant:
    id: UUID
    user: UUID
    document: UUID  # ready, with a file and a chunk
    queued: UUID
    chunk: UUID


@dataclass(frozen=True)
class Tenants:
    a: Tenant
    b: Tenant


SAME_CONTENT = factories.digest("the same file in both tenants")


def _tenant(connection: sqlalchemy.Connection, position: int) -> Tenant:
    tenant = factories.tenant(connection)
    user = factories.user(connection, tenant)
    document = factories.ready_document(connection, tenant, user, content_hash=SAME_CONTENT)
    factories.file(connection, document, tenant, content=f"file of {tenant}".encode())
    chunk = factories.chunk(connection, document, tenant, position=position)
    queued = factories.document(connection, tenant, user)
    return Tenant(tenant, user, document, queued, chunk)


@pytest.fixture
def tenants(database: Engine) -> Tenants:
    with database.begin() as connection:
        return Tenants(_tenant(connection, 0), _tenant(connection, 1))


@pytest.fixture
def single_connection_api(
    monkeypatch: pytest.MonkeyPatch, use_test_database: str
) -> Iterator[Engine]:
    """The API's own pool, with one connection: every transaction reuses one session."""
    monkeypatch.setenv("DATABASE_POOL_SIZE", "1")
    monkeypatch.setenv("DATABASE_MAX_OVERFLOW", "0")
    engine = guard_engine(create_api_engine(Settings()), use_test_database)
    yield engine
    engine.dispose()


def _ids(engine: Engine, statement: str, tenant: UUID | None, **params: object) -> set[UUID]:
    return {row[0] for row in run(engine, statement, dict(params), tenant)}


# Each data query of docs/data-model.md without its tenant_id condition, and what it
# returns: rows of one tenant only, thanks to the policies alone.
UNFILTERED_QUERIES = {
    "documents": "SELECT id FROM documents",
    "duplicate check": "SELECT id FROM documents WHERE content_hash = :hash "
    "AND deleted_at IS NULL AND status <> 'failed'",
    "queue count": "SELECT id FROM documents WHERE status IN ('queued', 'processing') "
    "AND deleted_at IS NULL",
    "files": "SELECT document_id FROM document_files",
    "chunks": "SELECT id FROM chunks",
    "vector search": "SELECT c.id FROM chunks c JOIN documents d ON d.id = c.document_id "
    "AND d.tenant_id = c.tenant_id WHERE d.status = 'ready' AND d.deleted_at IS NULL "
    "ORDER BY c.embedding <=> CAST(:embedding AS vector), c.id LIMIT 10",
}


def _expected(query: str, tenant: Tenant) -> set[UUID]:
    return {
        "documents": {tenant.document, tenant.queued},
        "duplicate check": {tenant.document},
        "queue count": {tenant.queued},
        "files": {tenant.document},
        "chunks": {tenant.chunk},
        "vector search": {tenant.chunk},
    }[query]


# The worker has no privilege to read chunks (test_privileges.py).
WORKER_QUERIES = [query for query in UNFILTERED_QUERIES if query not in ("chunks", "vector search")]


@pytest.mark.parametrize(
    ("engine_name", "query"),
    [("api_engine", query) for query in UNFILTERED_QUERIES]
    + [("worker_engine", query) for query in WORKER_QUERIES],
)
def test_query_without_tenant_condition_sees_only_its_tenant(
    request: pytest.FixtureRequest, tenants: Tenants, engine_name: str, query: str
) -> None:
    engine: Engine = request.getfixturevalue(engine_name)
    params = {"hash": SAME_CONTENT, "embedding": factories.vector(1)}

    for tenant in (tenants.a, tenants.b):
        found = _ids(engine, UNFILTERED_QUERIES[query], tenant.id, **params)
        assert found == _expected(query, tenant)


@pytest.mark.parametrize("engine_name", ["api_engine", "worker_engine"])
def test_ids_of_another_tenant_find_nothing(
    request: pytest.FixtureRequest, tenants: Tenants, engine_name: str
) -> None:
    engine: Engine = request.getfixturevalue(engine_name)
    a, b = tenants.a, tenants.b

    assert _ids(engine, "SELECT id FROM documents WHERE id = :id", a.id, id=b.document) == set()
    # Even with the other tenant named in the condition itself.
    found = _ids(
        engine,
        "SELECT id FROM documents WHERE id = :id AND tenant_id = :t",
        a.id,
        id=b.document,
        t=b.id,
    )
    assert found == set()
    found = _ids(
        engine,
        "SELECT document_id FROM document_files WHERE document_id = :id",
        a.id,
        id=b.document,
    )
    assert found == set()
    if engine_name == "api_engine":
        assert _ids(engine, "SELECT id FROM chunks WHERE id = :id", a.id, id=b.chunk) == set()


@pytest.mark.parametrize("engine_name", ["api_engine", "worker_engine"])
def test_without_tenant_context_nothing_is_visible(
    request: pytest.FixtureRequest, tenants: Tenants, engine_name: str
) -> None:
    engine: Engine = request.getfixturevalue(engine_name)
    del tenants  # the rows exist; none of them may be seen

    queries = UNFILTERED_QUERIES if engine_name == "api_engine" else WORKER_QUERIES
    for query in queries:
        params = {"hash": SAME_CONTENT, "embedding": factories.vector(1)}
        assert _ids(engine, UNFILTERED_QUERIES[query], None, **params) == set(), query


def test_without_tenant_context_writes_are_refused(
    api_engine: Engine, worker_engine: Engine, tenants: Tenants
) -> None:
    a = tenants.a
    refused(
        api_engine,
        "INSERT INTO documents (tenant_id, uploaded_by, name, format, size_bytes, content_hash) "
        "VALUES (:t, :u, 'a.txt', 'txt', 1, :h)",
        {"t": a.id, "u": a.user, "h": factories.digest("no context")},
    )
    refused(
        api_engine, "INSERT INTO document_files VALUES (:d, :t, 'x')", {"d": a.queued, "t": a.id}
    )
    refused(
        worker_engine,
        "INSERT INTO chunks (document_id, tenant_id, ordinal, content, line_start, line_end, "
        "embedding) VALUES (:d, :t, 5, 'x', 1, 1, CAST(:e AS vector))",
        {"d": a.document, "t": a.id, "e": factories.vector()},
    )
    # Updates find no row to change.
    assert changed(api_engine, "UPDATE documents SET deleted_at = now()") == 0
    assert changed(worker_engine, "UPDATE documents SET interruptions = 1") == 0


def test_writes_for_another_tenant_are_refused(
    api_engine: Engine, worker_engine: Engine, tenants: Tenants, database: Engine
) -> None:
    a, b = tenants.a, tenants.b

    # A row of tenant B, in the context of tenant A: the policy's WITH CHECK refuses it.
    message = refused(
        api_engine,
        "INSERT INTO documents (tenant_id, uploaded_by, name, format, size_bytes, content_hash) "
        "VALUES (:t, :u, 'a.txt', 'txt', 1, :h)",
        {"t": b.id, "u": b.user, "h": factories.digest("for b")},
        tenant=a.id,
    )
    assert "row-level security" in message
    refused(
        api_engine,
        "INSERT INTO document_files VALUES (:d, :t, 'x')",
        {"d": b.queued, "t": b.id},
        tenant=a.id,
    )
    # Tenant A's ID with tenant B's document: the composite foreign key refuses it.
    refused(
        api_engine,
        "INSERT INTO document_files VALUES (:d, :t, 'x')",
        {"d": b.queued, "t": a.id},
        tenant=a.id,
        error=psycopg.errors.ForeignKeyViolation,
    )
    # Tenant A's document, uploaded by tenant B's user.
    refused(
        api_engine,
        "INSERT INTO documents (tenant_id, uploaded_by, name, format, size_bytes, content_hash) "
        "VALUES (:t, :u, 'a.txt', 'txt', 1, :h)",
        {"t": a.id, "u": b.user, "h": factories.digest("by b's user")},
        tenant=a.id,
        error=psycopg.errors.ForeignKeyViolation,
    )
    for tenant_id, error in (
        (b.id, psycopg.errors.InsufficientPrivilege),
        (a.id, psycopg.errors.ForeignKeyViolation),
    ):
        refused(
            worker_engine,
            "INSERT INTO chunks (document_id, tenant_id, ordinal, content, line_start, line_end, "
            "embedding) VALUES (:d, :t, 5, 'x', 1, 1, CAST(:e AS vector))",
            {"d": b.document, "t": tenant_id, "e": factories.vector()},
            tenant=a.id,
            error=error,
        )

    # Updates of tenant B's rows find nothing in the context of tenant A.
    assert (
        changed(
            api_engine,
            "UPDATE documents SET deleted_at = now() WHERE id = :id",
            {"id": b.document},
            a.id,
        )
        == 0
    )
    assert (
        changed(
            worker_engine,
            "UPDATE documents SET interruptions = 1 WHERE id = :id",
            {"id": b.queued},
            a.id,
        )
        == 0
    )
    with database.connect() as connection:
        b_rows = connection.execute(
            text(
                "SELECT count(*) FROM documents WHERE tenant_id = :t AND deleted_at IS NULL "
                "AND interruptions = 0"
            ),
            {"t": b.id},
        ).scalar()
        stray = connection.execute(text("SELECT count(*) FROM chunks WHERE ordinal = 5")).scalar()
    assert b_rows == 2
    assert stray == 0


def test_worker_of_one_tenant_cannot_process_another_tenants_document(
    worker_engine: Engine, database: Engine, tenants: Tenants
) -> None:
    with database.begin() as connection:
        document = factories.processing_document(connection, tenants.b.id, tenants.b.user)
        lease = factories.row(connection, document)["lease_token"]

    # Keeping the lease and publishing, as in docs/data-model.md, in tenant A's context.
    heartbeat = changed(
        worker_engine,
        "UPDATE documents SET lease_expires_at = least(clock_timestamp() + interval '60 seconds',"
        " processing_deadline) WHERE id = :id AND status = 'processing' AND lease_token = :lease",
        {"id": document, "lease": lease},
        tenants.a.id,
    )
    publish = changed(
        worker_engine,
        "UPDATE documents SET status = 'ready', embedding_model = 'model-a', lease_token = NULL,"
        " lease_expires_at = NULL, finished_at = clock_timestamp() WHERE id = :id "
        "AND lease_token = :lease",
        {"id": document, "lease": lease},
        tenants.a.id,
    )
    assert (heartbeat, publish) == (0, 0)
    found = _ids(
        worker_engine,
        "SELECT document_id FROM document_files WHERE document_id = :id",
        tenants.a.id,
        id=tenants.b.document,
    )
    assert found == set()


def test_tenant_setting_that_is_not_a_uuid_fails_closed(
    api_engine: Engine, tenants: Tenants
) -> None:
    del tenants
    with pytest.raises(sqlalchemy.exc.DataError) as raised, api_engine.begin() as connection:
        connection.execute(text("SELECT set_config('app.tenant_id', 'not-a-uuid', true)"))
        connection.execute(text("SELECT id FROM documents")).all()
    assert isinstance(raised.value.orig, psycopg.errors.InvalidTextRepresentation)


def _backend(connection: sqlalchemy.Connection) -> tuple[int, str | None, UUID | None]:
    """The session, the raw setting and what the policies read from it."""
    pid, setting, current = connection.execute(
        text("SELECT pg_backend_pid(), current_setting('app.tenant_id', true), current_tenant_id()")
    ).one()
    return pid, setting, current


def test_tenant_context_lasts_one_transaction(
    single_connection_api: Engine, tenants: Tenants
) -> None:
    a, b = tenants.a, tenants.b
    seen = []
    for tenant in (a.id, b.id, None):
        context = (
            tenant_transaction(single_connection_api, tenant)
            if tenant
            else single_connection_api.begin()
        )
        with context as connection:
            pid, _, current = _backend(connection)
            ids = set(connection.execute(text("SELECT tenant_id FROM documents")).scalars())
            seen.append((pid, current, ids))

    assert len({pid for pid, _, _ in seen}) == 1, "the pool did not reuse its connection"
    assert [(current, ids) for _, current, ids in seen] == [
        (a.id, {a.id}),
        (b.id, {b.id}),
        (None, set()),
    ]


@pytest.mark.parametrize("failure", ["exception", "sql error"])
def test_no_trace_of_a_tenant_after_rollback(
    single_connection_api: Engine, tenants: Tenants, failure: str
) -> None:
    a = tenants.a
    with pytest.raises((RuntimeError, sqlalchemy.exc.DataError)):
        with tenant_transaction(single_connection_api, a.id) as connection:
            assert connection.execute(text("SELECT count(*) FROM documents")).scalar() == 2
            connection.execute(
                text("UPDATE documents SET deleted_at = now() WHERE id = :id"), {"id": a.document}
            )
            if failure == "exception":
                raise RuntimeError("request failed")
            connection.execute(text("SELECT 1 / 0"))

    with single_connection_api.begin() as connection:
        _, setting, current = _backend(connection)
        visible = connection.execute(text("SELECT count(*) FROM documents")).scalar()
    with tenant_transaction(single_connection_api, a.id) as connection:
        deleted = connection.execute(
            text("SELECT deleted_at FROM documents WHERE id = :id"), {"id": a.document}
        ).scalar()

    assert setting in (None, "")
    assert current is None
    assert visible == 0
    assert deleted is None, "the rolled back change stayed"


def test_commit_keeps_changes_and_ends_the_context(
    single_connection_api: Engine, tenants: Tenants
) -> None:
    a = tenants.a
    with tenant_transaction(single_connection_api, a.id) as connection:
        connection.execute(
            text("UPDATE documents SET deleted_at = now() WHERE id = :id"), {"id": a.queued}
        )

    with single_connection_api.begin() as connection:
        _, setting, current = _backend(connection)
    with tenant_transaction(single_connection_api, a.id) as connection:
        deleted = connection.execute(
            text("SELECT deleted_at FROM documents WHERE id = :id"), {"id": a.queued}
        ).scalar()

    assert (setting in (None, ""), current) == (True, None)
    assert deleted is not None


def test_many_requests_of_both_tenants_never_mix(
    monkeypatch: pytest.MonkeyPatch, use_test_database: str, tenants: Tenants
) -> None:
    # Eight threads share a pool of two connections, so every connection keeps changing
    # tenants. Each transaction must see exactly its own tenant's rows.
    monkeypatch.setenv("DATABASE_POOL_SIZE", "2")
    monkeypatch.setenv("DATABASE_MAX_OVERFLOW", "0")
    monkeypatch.setenv("DATABASE_POOL_TIMEOUT", "10")
    engine = guard_engine(create_api_engine(Settings()), use_test_database)
    expected = {
        tenants.a.id: {tenants.a.document, tenants.a.queued},
        tenants.b.id: {tenants.b.document, tenants.b.queued},
    }
    errors: list[str] = []
    start = threading.Barrier(8)

    def requests(index: int) -> None:
        start.wait()
        for step in range(25):
            tenant = (tenants.a.id, tenants.b.id)[(index + step) % 2]
            try:
                with tenant_transaction(engine, tenant) as connection:
                    found = set(connection.execute(text("SELECT id FROM documents")).scalars())
                    current = connection.execute(text("SELECT current_tenant_id()")).scalar()
                if found != expected[tenant] or current != tenant:
                    errors.append(f"thread {index}, step {step}: mixed results")
            except Exception as error:
                errors.append(f"thread {index}, step {step}: {type(error).__name__}")

    threads = [threading.Thread(target=requests, args=(index,)) for index in range(8)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
    finally:
        engine.dispose()

    assert not any(thread.is_alive() for thread in threads)
    assert errors == []


def test_operator_sees_every_tenant_but_no_content(
    operator_engine: Engine, tenants: Tenants
) -> None:
    # The operator is trusted with tenants, users and tokens of all tenants (policy
    # operator_rows), and with nothing else.
    found = {row[0] for row in run(operator_engine, "SELECT id FROM tenants")}
    assert found == {tenants.a.id, tenants.b.id}
    refused(operator_engine, "SELECT id FROM documents")
