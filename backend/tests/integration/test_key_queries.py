"""Every query of docs/data-model.md, "Key queries", run by the role that uses it.

The statements are copied from the document, so that they are known to work with the
privileges and policies as they are. Each runs inside tenant_transaction.
"""

import threading
import uuid
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import Connection, Engine, text

from app.db import tenant_transaction
from tests.integration import factories
from tests.integration.checks import changed, run, wait_until_blocked

pytestmark = pytest.mark.integration

# ":tenant_id::text" in the document; SQLAlchemy reads a parameter followed by "::" as
# text, so the cast is written out.
UPLOAD_LOCK = "SELECT pg_advisory_xact_lock(1, hashtext(CAST(:tenant_id AS text)))"
UPLOAD_EXISTING = """
SELECT id, name, status FROM documents
WHERE tenant_id = :tenant_id AND content_hash = :content_hash
  AND deleted_at IS NULL AND status <> 'failed'
"""
UPLOAD_QUEUE = """
SELECT count(*) FROM documents
WHERE tenant_id = :tenant_id AND status IN ('queued', 'processing')
  AND deleted_at IS NULL
"""
UPLOAD_INSERT = """
INSERT INTO documents (tenant_id, uploaded_by, name, format, size_bytes, content_hash)
VALUES (:tenant_id, :user_id, :name, :format, :size_bytes, :content_hash)
ON CONFLICT (tenant_id, content_hash)
    WHERE deleted_at IS NULL AND status <> 'failed'
    DO NOTHING
RETURNING id
"""
UPLOAD_FILE = """
INSERT INTO document_files (document_id, tenant_id, content)
VALUES (:document_id, :tenant_id, :content)
"""
KEEP_LEASE = """
UPDATE documents
SET lease_expires_at = least(clock_timestamp() + interval '60 seconds', processing_deadline)
WHERE id = :document_id AND tenant_id = :tenant_id
  AND status = 'processing' AND lease_token = :lease_token
  AND lease_expires_at > clock_timestamp() AND deleted_at IS NULL
"""
PUBLISH = """
UPDATE documents
SET status = 'ready',
    embedding_model = :embedding_model,
    pages_without_text = :pages_without_text,
    lease_token = NULL,
    lease_expires_at = NULL,
    finished_at = clock_timestamp()
WHERE id = :document_id AND tenant_id = :tenant_id
  AND status = 'processing' AND lease_token = :lease_token
  AND lease_expires_at > clock_timestamp() AND deleted_at IS NULL
"""
# "A failure is recorded in the same way ... but without the condition on lease_expires_at."
RECORD_FAILURE = """
UPDATE documents
SET status = 'failed',
    failure_code = :failure_code,
    lease_token = NULL,
    lease_expires_at = NULL,
    finished_at = clock_timestamp()
WHERE id = :document_id AND tenant_id = :tenant_id
  AND status = 'processing' AND lease_token = :lease_token
  AND deleted_at IS NULL
"""
# "A worker that is stopped normally records an interruption for its own lease token."
RECORD_INTERRUPTION = """
UPDATE documents
SET interruptions = interruptions + 1,
    status = CASE WHEN interruptions + 1 >= 3 THEN 'failed' ELSE 'queued' END,
    failure_code = CASE WHEN interruptions + 1 >= 3 THEN 'processing_interrupted' END,
    finished_at = CASE WHEN interruptions + 1 >= 3 THEN clock_timestamp() END,
    lease_token = NULL,
    lease_expires_at = NULL
WHERE id = :document_id AND tenant_id = :tenant_id
  AND status = 'processing' AND lease_token = :lease_token
"""
INSERT_CHUNKS = """
INSERT INTO chunks (document_id, tenant_id, ordinal, content, page_start, page_end, embedding)
VALUES (:document_id, :tenant_id, 0, 'first', 1, 1, CAST(:first AS vector)),
       (:document_id, :tenant_id, 1, 'second', 2, 3, CAST(:second AS vector))
"""
DELETE = """
UPDATE documents SET deleted_at = clock_timestamp()
WHERE id = :document_id AND tenant_id = :tenant_id AND deleted_at IS NULL
  AND (:is_admin OR uploaded_by = :user_id)
"""
VECTOR_SEARCH = """
SELECT c.id, c.document_id, d.name, c.content,
       c.page_start, c.page_end, c.line_start, c.line_end,
       1 - (c.embedding <=> CAST(:query_embedding AS vector)) AS score
FROM chunks c
JOIN documents d ON d.id = c.document_id AND d.tenant_id = c.tenant_id
WHERE c.tenant_id = :tenant_id
  AND d.status = 'ready'
  AND d.deleted_at IS NULL
  AND d.embedding_model = :embedding_model
ORDER BY c.embedding <=> CAST(:query_embedding AS vector), c.id
LIMIT :limit
"""
SOURCE_CHECK = "SELECT * FROM check_sources(:chunk_ids)"
CLAIM = "SELECT * FROM claim_document(2, interval '10 minutes')"


@dataclass(frozen=True)
class Tenant:
    id: UUID
    user: UUID
    admin: UUID


@pytest.fixture
def tenant(database: Engine) -> Tenant:
    with database.begin() as connection:
        tenant = factories.tenant(connection)
        return Tenant(
            tenant,
            factories.user(connection, tenant),
            factories.user(connection, tenant, role="admin"),
        )


def upload(
    connection: Connection, tenant: Tenant, content: bytes, name: str = "a.pdf"
) -> tuple[str, Any]:
    """The upload of docs/data-model.md, steps 1 to 5. Returns what the API would answer."""
    content_hash = factories.digest(content.decode())
    params = {"tenant_id": tenant.id, "content_hash": content_hash}
    connection.execute(text(UPLOAD_LOCK), params)
    # "If this returns no row, start again from step 2." Under the lock one more round
    # always settles it; more rounds would mean that the index and step 2 disagree.
    for _ in range(2):
        existing = connection.execute(text(UPLOAD_EXISTING), params).first()
        if existing is not None:
            return "200", existing.id
        if connection.execute(text(UPLOAD_QUEUE), params).scalar_one() >= 100:
            return "429", None
        document = connection.execute(
            text(UPLOAD_INSERT),
            {
                **params,
                "user_id": tenant.user,
                "name": name,
                "format": "pdf",
                "size_bytes": len(content),
            },
        ).scalar()
        if document is not None:
            break
    else:
        raise AssertionError("the insert and the duplicate check disagree")
    connection.execute(
        text(UPLOAD_FILE),
        {"document_id": document, "tenant_id": tenant.id, "content": content},
    )
    return "201", document


def _claimed(worker_engine: Engine, tenant: Tenant, database: Engine) -> tuple[UUID, UUID]:
    with database.begin() as connection:
        document = factories.document(connection, tenant.id, tenant.user, format="pdf")
        factories.file(connection, document, tenant.id, content=b"%PDF")
    document_id, tenant_id, _, lease_token = run(worker_engine, CLAIM)[0]
    assert tenant_id == tenant.id
    return document_id, lease_token


def _lease(document: UUID, tenant: Tenant, lease_token: UUID) -> dict[str, Any]:
    return {"document_id": document, "tenant_id": tenant.id, "lease_token": lease_token}


def test_upload_new_repeated_and_after_failure(
    api_engine: Engine, database: Engine, tenant: Tenant
) -> None:
    with tenant_transaction(api_engine, tenant.id) as connection:
        status, first = upload(connection, tenant, b"report")
    with tenant_transaction(api_engine, tenant.id) as connection:
        again = upload(connection, tenant, b"report")

    assert status == "201"
    assert again == ("200", first)
    with database.connect() as connection:
        row = factories.row(connection, first)
        content = connection.execute(
            text("SELECT content FROM document_files WHERE document_id = :id"), {"id": first}
        ).scalar()
    # The API sets only its six columns: the document starts as queued.
    assert (row["status"], row["interruptions"], row["lease_token"]) == ("queued", 0, None)
    assert content == b"report"

    with database.begin() as connection:
        connection.execute(
            text(
                "UPDATE documents SET status = 'failed', "
                "failure_code = 'parse_error' WHERE id = :id"
            ),
            {"id": first},
        )
    with tenant_transaction(api_engine, tenant.id) as connection:
        status, retried = upload(connection, tenant, b"report")
    assert status == "201"
    assert retried != first


def test_upload_refused_at_the_queue_limit(
    api_engine: Engine, database: Engine, tenant: Tenant
) -> None:
    with database.begin() as connection:
        for _ in range(99):
            factories.document(connection, tenant.id, tenant.user)
        factories.processing_document(connection, tenant.id, tenant.user)

    with tenant_transaction(api_engine, tenant.id) as connection:
        assert upload(connection, tenant, b"one too many") == ("429", None)


def test_simultaneous_identical_uploads_create_one_document(
    api_engine: Engine, owner_engine: Engine, tenant: Tenant
) -> None:
    # FR-33: the second upload waits for the per-tenant lock, then finds the first.
    second: list[tuple[str, Any]] = []
    pid: list[int] = []

    with tenant_transaction(api_engine, tenant.id) as first:
        first_result = upload(first, tenant, b"same")

        def upload_again() -> None:
            with tenant_transaction(api_engine, tenant.id) as connection:
                pid.append(connection.execute(text("SELECT pg_backend_pid()")).scalar())
                second.append(upload(connection, tenant, b"same"))

        thread = threading.Thread(target=upload_again)
        thread.start()
        wait_until_blocked(owner_engine, pid)
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert first_result[0] == "201"
    assert second == [("200", first_result[1])]


def test_keep_the_lease(worker_engine: Engine, database: Engine, tenant: Tenant) -> None:
    document, lease = _claimed(worker_engine, tenant, database)

    assert changed(worker_engine, KEEP_LEASE, _lease(document, tenant, lease), tenant.id) == 1
    assert (
        changed(worker_engine, KEEP_LEASE, _lease(document, tenant, uuid.uuid4()), tenant.id) == 0
    )
    with database.connect() as connection:
        row = factories.row(connection, document)
    assert row["lease_expires_at"] <= row["processing_deadline"]


def test_keep_the_lease_never_passes_the_deadline(
    worker_engine: Engine, database: Engine, tenant: Tenant
) -> None:
    with database.begin() as connection:
        document = factories.processing_document(
            connection, tenant.id, tenant.user, lease="10 seconds", deadline="20 seconds"
        )
        lease = factories.row(connection, document)["lease_token"]

    assert changed(worker_engine, KEEP_LEASE, _lease(document, tenant, lease), tenant.id) == 1
    with database.connect() as connection:
        row = factories.row(connection, document)
    assert row["lease_expires_at"] == row["processing_deadline"]


def test_publish(
    worker_engine: Engine, api_engine: Engine, database: Engine, tenant: Tenant
) -> None:
    document, lease = _claimed(worker_engine, tenant, database)
    vectors = {"first": factories.vector(0), "second": factories.vector(1)}

    with tenant_transaction(worker_engine, tenant.id) as connection:
        file = connection.execute(
            text("SELECT content FROM document_files WHERE document_id = :id"), {"id": document}
        ).all()
        connection.execute(
            text(INSERT_CHUNKS), {"document_id": document, "tenant_id": tenant.id, **vectors}
        )
        # Before the commit, nothing of the document is searchable.
        assert run(api_engine, "SELECT id FROM chunks", tenant=tenant.id) == []
        published = connection.execute(
            text(PUBLISH),
            {
                **_lease(document, tenant, lease),
                "embedding_model": "model-a",
                "pages_without_text": [2],
            },
        ).rowcount

    assert [row.content for row in file] == [b"%PDF"]
    assert published == 1
    with database.connect() as connection:
        row = factories.row(connection, document)
    assert (
        row["status"],
        row["embedding_model"],
        row["pages_without_text"],
        row["lease_token"],
    ) == ("ready", "model-a", [2], None)

    found = run(
        api_engine,
        VECTOR_SEARCH,
        {
            "query_embedding": factories.vector(1),
            "tenant_id": tenant.id,
            "embedding_model": "model-a",
            "limit": 5,
        },
        tenant.id,
    )
    assert [(row.content, row.page_start, round(row.score, 6)) for row in found] == [
        ("second", 2, 1.0),
        ("first", 1, 0.0),
    ]
    sources = run(api_engine, SOURCE_CHECK, {"chunk_ids": [row.id for row in found]}, tenant.id)
    assert {row.result for row in sources} == {"ok"}


def test_publish_with_an_expired_lease_changes_nothing(
    worker_engine: Engine, database: Engine, tenant: Tenant
) -> None:
    with database.begin() as connection:
        document = factories.processing_document(
            connection, tenant.id, tenant.user, lease="-1 second"
        )
        lease = factories.row(connection, document)["lease_token"]

    params = {**_lease(document, tenant, lease), "embedding_model": "m", "pages_without_text": []}
    assert changed(worker_engine, PUBLISH, params, tenant.id) == 0
    assert changed(worker_engine, KEEP_LEASE, _lease(document, tenant, lease), tenant.id) == 0
    # A failure can still be recorded when the lease has just ended at the deadline.
    failure = {**_lease(document, tenant, lease), "failure_code": "time_limit_exceeded"}
    assert changed(worker_engine, RECORD_FAILURE, failure, tenant.id) == 1
    with database.connect() as connection:
        row = factories.row(connection, document)
    assert (row["status"], row["failure_code"], row["lease_token"]) == (
        "failed",
        "time_limit_exceeded",
        None,
    )


def test_worker_records_its_own_interruptions(
    worker_engine: Engine, database: Engine, tenant: Tenant
) -> None:
    document, lease = _claimed(worker_engine, tenant, database)
    statuses = []
    for _ in range(3):
        assert (
            changed(worker_engine, RECORD_INTERRUPTION, _lease(document, tenant, lease), tenant.id)
            == 1
        )
        with database.connect() as connection:
            row = factories.row(connection, document)
        statuses.append((row["status"], row["failure_code"], row["interruptions"]))
        if row["status"] == "queued":
            claimed = run(worker_engine, CLAIM)
            lease = claimed[0].lease_token

    assert statuses == [
        ("queued", None, 1),
        ("queued", None, 2),
        ("failed", "processing_interrupted", 3),
    ]


def test_delete_by_author_or_admin(api_engine: Engine, database: Engine, tenant: Tenant) -> None:
    with database.begin() as connection:
        own = factories.ready_document(connection, tenant.id, tenant.user)
        others = factories.ready_document(connection, tenant.id, tenant.admin)

    def delete(document: UUID, user: UUID, is_admin: bool) -> int:
        params = {
            "document_id": document,
            "tenant_id": tenant.id,
            "user_id": user,
            "is_admin": is_admin,
        }
        return changed(api_engine, DELETE, params, tenant.id)

    assert delete(others, tenant.user, False) == 0
    assert delete(own, tenant.user, False) == 1
    assert delete(own, tenant.user, False) == 0  # already deleted
    assert delete(others, tenant.admin, True) == 1


def test_vector_search_finds_only_ready_documents_of_the_model(
    api_engine: Engine, database: Engine, tenant: Tenant
) -> None:
    with database.begin() as connection:
        ready = factories.ready_document(connection, tenant.id, tenant.user)
        other_model = factories.ready_document(
            connection, tenant.id, tenant.user, embedding_model="model-b"
        )
        deleted = factories.ready_document(
            connection, tenant.id, tenant.user, deleted_at=factories.now(connection)
        )
        queued = factories.document(connection, tenant.id, tenant.user)
        expected = factories.chunk(connection, ready, tenant.id)
        for document in (other_model, deleted, queued):
            factories.chunk(connection, document, tenant.id)

    found = run(
        api_engine,
        VECTOR_SEARCH,
        {
            "query_embedding": factories.vector(0),
            "tenant_id": tenant.id,
            "embedding_model": "model-a",
            "limit": 10,
        },
        tenant.id,
    )

    assert [row.id for row in found] == [expected]


def test_purge_loop(worker_engine: Engine, database: Engine, tenant: Tenant) -> None:
    # "Once a minute, the worker calls purge_deleted_documents(10) until it returns 0."
    with database.begin() as connection:
        for _ in range(12):
            factories.document(
                connection, tenant.id, tenant.user, deleted_at=factories.now(connection)
            )

    results = []
    while not results or results[-1] != 0:
        results.append(run(worker_engine, "SELECT purge_deleted_documents(10)")[0][0])
    assert results == [10, 2, 0]
