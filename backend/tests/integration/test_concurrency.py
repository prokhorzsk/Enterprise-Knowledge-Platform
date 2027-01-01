"""Concurrent work on one document: docs/data-model.md, "Concurrent operations".

Each case lets one transaction commit first and then runs the other, as in the table
"Lease expiry, publishing and deletion". Where two must overlap, the test waits until
PostgreSQL shows one waiting for the other, instead of sleeping.
"""

import threading
import time
from typing import Any
from uuid import UUID

import psycopg
import pytest
from sqlalchemy import Engine, text

from app.db import tenant_transaction
from tests.integration import factories
from tests.integration.checks import changed, refused, run, wait_until_blocked
from tests.integration.test_key_queries import (
    CLAIM,
    DELETE,
    INSERT_CHUNKS,
    KEEP_LEASE,
    PUBLISH,
    VECTOR_SEARCH,
)

pytestmark = pytest.mark.integration

RECOVER = "SELECT * FROM recover_expired_leases()"
INSERT_CHUNK = (
    "INSERT INTO chunks (document_id, tenant_id, ordinal, content, line_start, line_end, "
    "embedding) VALUES (:document_id, :tenant_id, :ordinal, 'x', 1, 1, CAST(:e AS vector))"
)


class Document:
    """A document claimed by a worker, as the worker knows it."""

    def __init__(self, database: Engine, worker: Engine) -> None:
        with database.begin() as connection:
            self.tenant = factories.tenant(connection)
            self.user = factories.user(connection, self.tenant, role="admin")
            factories.document(connection, self.tenant, self.user)
        self.id, _, _, self.lease = run(worker, CLAIM)[0]

    def lease_params(self, lease: UUID | None = None) -> dict[str, Any]:
        return {
            "document_id": self.id,
            "tenant_id": self.tenant,
            "lease_token": lease or self.lease,
        }

    def publish_params(self, lease: UUID | None = None) -> dict[str, Any]:
        return {**self.lease_params(lease), "embedding_model": "model-a", "pages_without_text": []}

    def chunk_params(self) -> dict[str, Any]:
        return {
            "document_id": self.id,
            "tenant_id": self.tenant,
            "first": factories.vector(0),
            "second": factories.vector(1),
        }

    def expire_lease(self, database: Engine, at_deadline: bool = False) -> None:
        """Let a current lease run out, as if time had passed; at the deadline if asked."""
        deadline = ", processing_deadline = now() - interval '1 second'" if at_deadline else ""
        with database.begin() as connection:
            connection.execute(
                text(
                    "UPDATE documents SET lease_expires_at = now() - interval '1 second'"  # noqa: S608
                    f"{deadline} WHERE id = :id AND status = 'processing'"
                ),
                {"id": self.id},
            )

    def status(self, database: Engine) -> tuple[str, str | None]:
        with database.connect() as connection:
            row = factories.row(connection, self.id)
        return row["status"], row["failure_code"]

    def delete(self, api: Engine) -> int:
        params = {
            "document_id": self.id,
            "tenant_id": self.tenant,
            "user_id": self.user,
            "is_admin": True,
        }
        return changed(api, DELETE, params, self.tenant)


@pytest.fixture
def document(database: Engine, worker_engine: Engine) -> Document:
    return Document(database, worker_engine)


def _publish(worker: Engine, document: Document, lease: UUID | None = None) -> int:
    """Insert the chunks and publish in one transaction; roll back if no row changed."""
    with tenant_transaction(worker, document.tenant) as connection:
        connection.execute(text(INSERT_CHUNKS), document.chunk_params())
        published = connection.execute(text(PUBLISH), document.publish_params(lease)).rowcount
        if published == 0:
            connection.rollback()
    return published


def _chunks(database: Engine, document: Document) -> int:
    with database.connect() as connection:
        return int(
            connection.execute(
                text("SELECT count(*) FROM chunks WHERE document_id = :id"), {"id": document.id}
            ).scalar_one()
        )


def test_publish_then_recovery(worker_engine: Engine, database: Engine, document: Document) -> None:
    assert _publish(worker_engine, document) == 1
    document.expire_lease(database)  # changes nothing: a ready document has no lease

    assert run(worker_engine, RECOVER) == []
    assert document.status(database) == ("ready", None)


def test_recovery_then_publish_by_the_old_worker(
    worker_engine: Engine, database: Engine, document: Document
) -> None:
    document.expire_lease(database)
    assert len(run(worker_engine, RECOVER)) == 1

    assert _publish(worker_engine, document) == 0
    assert _chunks(database, document) == 0
    assert document.status(database) == ("queued", None)


def test_new_worker_takes_over_and_the_old_one_cannot_publish(
    worker_engine: Engine, database: Engine, document: Document
) -> None:
    document.expire_lease(database)
    run(worker_engine, RECOVER)
    new_lease = run(worker_engine, CLAIM)[0].lease_token

    assert new_lease != document.lease
    assert _publish(worker_engine, document) == 0
    assert _publish(worker_engine, document, new_lease) == 1


def test_expired_lease_before_recovery_cannot_publish(
    worker_engine: Engine, database: Engine, document: Document
) -> None:
    document.expire_lease(database)

    assert _publish(worker_engine, document) == 0
    assert changed(worker_engine, KEEP_LEASE, document.lease_params(), document.tenant) == 0
    assert [row.new_status for row in run(worker_engine, RECOVER)] == ["queued"]


def test_deadline_passed(worker_engine: Engine, database: Engine, document: Document) -> None:
    document.expire_lease(database, at_deadline=True)

    assert changed(worker_engine, KEEP_LEASE, document.lease_params(), document.tenant) == 0
    assert _publish(worker_engine, document) == 0
    run(worker_engine, RECOVER)
    # It fails and does not return to the queue.
    assert document.status(database) == ("failed", "time_limit_exceeded")
    assert run(worker_engine, CLAIM) == []


def test_deletion_then_publish_heartbeat_and_recovery(
    worker_engine: Engine, api_engine: Engine, database: Engine, document: Document
) -> None:
    assert document.delete(api_engine) == 1

    assert _publish(worker_engine, document) == 0
    assert changed(worker_engine, KEEP_LEASE, document.lease_params(), document.tenant) == 0
    document.expire_lease(database)
    assert run(worker_engine, RECOVER) == []


def test_publish_then_deletion_hides_it_from_search_at_once(
    worker_engine: Engine, api_engine: Engine, document: Document
) -> None:
    assert _publish(worker_engine, document) == 1
    search = {
        "query_embedding": factories.vector(0),
        "tenant_id": document.tenant,
        "embedding_model": "model-a",
        "limit": 5,
    }
    assert len(run(api_engine, VECTOR_SEARCH, search, document.tenant)) == 2

    assert document.delete(api_engine) == 1
    assert run(api_engine, VECTOR_SEARCH, search, document.tenant) == []


def test_cleanup_then_the_old_worker(
    worker_engine: Engine, api_engine: Engine, database: Engine, document: Document
) -> None:
    document.delete(api_engine)
    document.expire_lease(database)
    assert run(worker_engine, "SELECT purge_deleted_documents(10)")[0][0] == 1

    assert changed(worker_engine, KEEP_LEASE, document.lease_params(), document.tenant) == 0
    refused(
        worker_engine,
        INSERT_CHUNK,
        {
            "document_id": document.id,
            "tenant_id": document.tenant,
            "ordinal": 0,
            "e": factories.vector(),
        },
        tenant=document.tenant,
        error=psycopg.errors.ForeignKeyViolation,
    )


def test_long_inserts_block_neither_heartbeat_nor_recovery_nor_deletion(
    worker_engine: Engine, api_engine: Engine, database: Engine, document: Document
) -> None:
    # Inserting chunks takes only a key-share lock on the document row. If anything below
    # waited for it, it would fail after lock_timeout (5 seconds) instead of returning.
    with tenant_transaction(worker_engine, document.tenant) as inserting:
        inserting.execute(text(INSERT_CHUNKS), document.chunk_params())

        started = time.monotonic()
        assert changed(worker_engine, KEEP_LEASE, document.lease_params(), document.tenant) == 1
        document.expire_lease(database)
        assert [row.document_id for row in run(worker_engine, RECOVER)] == [document.id]
        assert document.delete(api_engine) == 1
        elapsed = time.monotonic() - started

        # The old worker's publish now finds its lease gone.
        assert inserting.execute(text(PUBLISH), document.publish_params()).rowcount == 0
        inserting.rollback()

    assert elapsed < 3
    assert _chunks(database, document) == 0


def test_old_and_new_worker_at_once(
    worker_engine: Engine, database: Engine, owner_engine: Engine, document: Document
) -> None:
    # The new worker's chunk with the same ordinal waits for the old worker's transaction,
    # and continues once that one rolls back.
    document.expire_lease(database)
    run(worker_engine, RECOVER)
    params = {
        "document_id": document.id,
        "tenant_id": document.tenant,
        "ordinal": 0,
        "e": factories.vector(),
    }
    pid: list[int] = []
    errors: list[BaseException] = []

    with tenant_transaction(worker_engine, document.tenant) as old_worker:
        old_worker.execute(text(INSERT_CHUNK), params)
        new_lease = run(worker_engine, CLAIM)[0].lease_token

        def new_worker() -> None:
            try:
                with tenant_transaction(worker_engine, document.tenant) as connection:
                    pid.append(connection.execute(text("SELECT pg_backend_pid()")).scalar())
                    connection.execute(text(INSERT_CHUNK), params)
                    connection.execute(text(PUBLISH), document.publish_params(new_lease))
            except BaseException as error:  # reported below
                errors.append(error)

        thread = threading.Thread(target=new_worker)
        thread.start()
        wait_until_blocked(owner_engine, pid)
        old_worker.rollback()
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert errors == []
    assert document.status(database) == ("ready", None)
    assert _chunks(database, document) == 1
