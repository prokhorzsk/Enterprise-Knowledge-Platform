"""The functions that work across tenants (docs/data-model.md).

Each runs with the owner's rights, so each is checked for what it does, for what it does
not reveal, and for what a caller cannot make it do: substitute objects through
search_path, or race another caller.
"""

import threading
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID

import psycopg
import pytest
from sqlalchemy import Connection, Engine, text

from app.db import tenant_transaction
from tests.integration import factories
from tests.integration.checks import refused, run, wait_until_blocked

pytestmark = pytest.mark.integration

AGO = "now() - interval '{}'"


@dataclass(frozen=True)
class Tenant:
    id: UUID
    user: UUID


def _tenant(connection: Connection, role: str = "contributor") -> Tenant:
    tenant = factories.tenant(connection)
    return Tenant(tenant, factories.user(connection, tenant, role=role))


def _at(connection: Connection, interval: str) -> Any:
    return factories.text_time(AGO.format(interval), connection)


# ---------------------------------------------------------------- authenticate


def test_authenticate_accepts_only_valid_tokens(api_engine: Engine, database: Engine) -> None:
    hashes = {
        name: factories.digest(name)
        for name in ("valid", "expired", "revoked", "disabled user", "unknown")
    }
    with database.begin() as connection:
        a = _tenant(connection, role="admin")
        disabled = factories.user(connection, a.id, disabled_at=factories.now(connection))
        factories.token(connection, a.user, a.id, hashes["valid"])
        factories.token(
            connection, a.user, a.id, hashes["expired"], expires_at=_at(connection, "1 second")
        )
        factories.token(
            connection, a.user, a.id, hashes["revoked"], revoked_at=factories.now(connection)
        )
        factories.token(connection, disabled, a.id, hashes["disabled user"])

    found = {
        name: [tuple(row) for row in run(api_engine, "SELECT * FROM authenticate(:h)", {"h": h})]
        for name, h in hashes.items()
    }

    assert found == {
        "valid": [(a.user, a.id, "admin")],
        "expired": [],
        "revoked": [],
        "disabled user": [],
        "unknown": [],
    }


def test_authenticate_works_without_tenant_context(api_engine: Engine, database: Engine) -> None:
    # The tenant is not known until the token is checked.
    with database.begin() as connection:
        a = _tenant(connection)
        factories.token(connection, a.user, a.id, factories.digest("token"))

    with api_engine.begin() as connection:
        current = connection.execute(text("SELECT current_tenant_id()")).scalar()
        rows = connection.execute(
            text("SELECT user_id FROM authenticate(:h)"), {"h": factories.digest("token")}
        ).all()
    assert current is None
    assert [row[0] for row in rows] == [a.user]


def test_search_path_of_callers_cannot_substitute_tables(
    api_engine: Engine, database: Engine
) -> None:
    # A caller's temporary tables come first in its own search_path. The functions fix
    # theirs to "public, pg_temp", so they still read the real tables.
    with database.begin() as connection:
        a = _tenant(connection)
        document = factories.document(connection, a.id, a.user)  # queued: not ready
        chunk = factories.chunk(connection, document, a.id)
    forged = factories.digest("forged")

    with tenant_transaction(api_engine, a.id) as connection:
        connection.execute(
            text(
                "CREATE TEMPORARY TABLE access_tokens (token_hash bytea, user_id uuid, "
                "revoked_at timestamptz, expires_at timestamptz) ON COMMIT DROP"
            )
        )
        connection.execute(
            text(
                "CREATE TEMPORARY TABLE users (id uuid, tenant_id uuid, role text, "
                "disabled_at timestamptz) ON COMMIT DROP"
            )
        )
        connection.execute(
            text(
                "CREATE TEMPORARY TABLE documents (id uuid, status text, deleted_at timestamptz, "
                "embedding_model text) ON COMMIT DROP"
            )
        )
        connection.execute(
            text(
                "INSERT INTO pg_temp.access_tokens VALUES (:h, :u, NULL, now() + interval '1 day')"
            ),
            {"h": forged, "u": a.user},
        )
        connection.execute(
            text("INSERT INTO pg_temp.users VALUES (:u, :t, 'admin', NULL)"),
            {"u": a.user, "t": a.id},
        )
        connection.execute(
            text("INSERT INTO pg_temp.documents VALUES (:d, 'ready', NULL, 'x')"), {"d": document}
        )
        connection.execute(text("SET LOCAL search_path = pg_temp, public"))

        authenticated = connection.execute(
            text("SELECT * FROM public.authenticate(:h)"), {"h": forged}
        ).all()
        sources = (
            connection.execute(
                text("SELECT result FROM public.check_sources(ARRAY[CAST(:c AS uuid)])"),
                {"c": chunk},
            )
            .scalars()
            .all()
        )
        status = connection.execute(text("SELECT * FROM public.index_status('x')")).one()

    assert authenticated == []
    assert sources == ["unavailable"]  # the real document is still queued
    assert tuple(status) == (0, 1)


# --------------------------------------------------------------- check_sources


def test_check_sources(api_engine: Engine, database: Engine) -> None:
    with database.begin() as connection:
        a, b = _tenant(connection), _tenant(connection)
        ready = factories.ready_document(connection, a.id, a.user)
        deleted = factories.ready_document(
            connection, a.id, a.user, deleted_at=factories.now(connection)
        )
        queued = factories.document(connection, a.id, a.user)
        foreign_ready = factories.ready_document(connection, b.id, b.user)
        foreign_deleted = factories.ready_document(
            connection, b.id, b.user, deleted_at=factories.now(connection)
        )
        chunks = {
            "ok": factories.chunk(connection, ready, a.id),
            "deleted": factories.chunk(connection, deleted, a.id),
            "not ready": factories.chunk(connection, queued, a.id),
            "foreign": factories.chunk(connection, foreign_ready, b.id),
            "foreign deleted": factories.chunk(connection, foreign_deleted, b.id),
            "missing": uuid.uuid4(),
        }
    requested = [*chunks.values(), chunks["ok"]]  # one row per requested chunk, repeats too

    rows = run(
        api_engine,
        "SELECT chunk_id, result FROM check_sources(:ids)",
        {"ids": requested},
        tenant=a.id,
    )

    assert sorted((str(chunk_id), result) for chunk_id, result in rows) == sorted(
        (str(chunk_id), result)
        for chunk_id, result in [
            (chunks["ok"], "ok"),
            (chunks["ok"], "ok"),
            (chunks["deleted"], "unavailable"),
            (chunks["not ready"], "unavailable"),
            (chunks["missing"], "unavailable"),
            (chunks["foreign"], "foreign"),
            (chunks["foreign deleted"], "foreign"),
        ]
    )
    # The same chunk of tenant B is "ok" for tenant B: the result depends on the context.
    rows = run(
        api_engine,
        "SELECT result FROM check_sources(:ids)",
        {"ids": [chunks["foreign"]]},
        tenant=b.id,
    )
    assert [row[0] for row in rows] == ["ok"]


def test_check_sources_needs_a_tenant(api_engine: Engine, database: Engine) -> None:
    del database
    message = refused(
        api_engine,
        "SELECT * FROM check_sources(ARRAY[gen_random_uuid()])",
        error=psycopg.errors.RaiseException,
    )
    assert "tenant context is not set" in message


def test_functions_reveal_no_content(database: Engine) -> None:
    # None returns file content, chunk text or document names (docs/data-model.md).
    with database.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT p.proname, pg_get_function_result(p.oid) FROM pg_proc p "
                "WHERE p.pronamespace = 'public'::regnamespace AND p.prosecdef"
            )
        ).all()
    for name, result in rows:
        for column in ("content", "name", "content_hash", "token_hash"):
            assert f" {column} " not in f" {result.replace('(', ' ').replace(',', ' ')} ", name


# ---------------------------------------------------------------- index_status


def test_index_status_counts_all_tenants(
    api_engine: Engine, operator_engine: Engine, database: Engine
) -> None:
    with database.begin() as connection:
        a, b = _tenant(connection), _tenant(connection)
        factories.ready_document(connection, a.id, a.user, embedding_model="model-new")
        factories.ready_document(connection, a.id, a.user, embedding_model="model-old")
        factories.ready_document(
            connection,
            a.id,
            a.user,
            embedding_model="model-old",
            deleted_at=factories.now(connection),
        )
        factories.document(connection, a.id, a.user)
        factories.processing_document(connection, a.id, a.user)
        factories.document(connection, a.id, a.user, status="failed", failure_code="x")
        factories.ready_document(connection, b.id, b.user, embedding_model="model-old")
        factories.document(connection, b.id, b.user)
        factories.document(connection, b.id, b.user, deleted_at=factories.now(connection))

    for engine in (api_engine, operator_engine):
        status = run(engine, "SELECT outdated, unfinished FROM index_status('model-new')")
        assert [tuple(row) for row in status] == [(2, 3)]


# -------------------------------------------------------------- claim_document

CLAIM = "SELECT * FROM claim_document(:max_active, CAST(:limit AS interval))"


def _claim(engine: Engine, max_active: int = 2, limit: str = "10 minutes") -> list[Any]:
    return [tuple(row) for row in run(engine, CLAIM, {"max_active": max_active, "limit": limit})]


def test_claim_takes_the_oldest_document_of_any_tenant(
    worker_engine: Engine, database: Engine
) -> None:
    with database.begin() as connection:
        a, b = _tenant(connection), _tenant(connection)
        newer = factories.document(connection, a.id, a.user, created_at=_at(connection, "1 minute"))
        older = factories.document(
            connection, b.id, b.user, format="pdf", created_at=_at(connection, "2 minutes")
        )
        factories.document(
            connection,
            a.id,
            a.user,
            created_at=_at(connection, "3 minutes"),
            deleted_at=factories.now(connection),
        )

    first = _claim(worker_engine, max_active=5)
    second = _claim(worker_engine, max_active=5)
    third = _claim(worker_engine, max_active=5)

    with database.connect() as connection:
        rows = {d: factories.row(connection, d) for d in (older, newer)}
    assert first == [(older, b.id, "pdf", rows[older]["lease_token"])]
    assert second == [(newer, a.id, "txt", rows[newer]["lease_token"])]
    assert third == [], "a deleted document was taken"
    for row in rows.values():
        assert row["status"] == "processing"
        # The lease is 60 seconds, and the deadline is the time limit; both from one instant.
        assert row["processing_deadline"] - row["lease_expires_at"] == timedelta(minutes=9)


def test_claim_lease_never_outlives_a_short_time_limit(
    worker_engine: Engine, database: Engine
) -> None:
    with database.begin() as connection:
        a = _tenant(connection)
        document = factories.document(connection, a.id, a.user)

    _claim(worker_engine, limit="30 seconds")

    with database.connect() as connection:
        row = factories.row(connection, document)
    assert row["lease_expires_at"] == row["processing_deadline"]


def test_claim_respects_the_number_of_active_documents(
    worker_engine: Engine, database: Engine
) -> None:
    with database.begin() as connection:
        a = _tenant(connection)
        factories.processing_document(connection, a.id, a.user)
        factories.processing_document(connection, a.id, a.user)
        # An expired lease no longer counts as active.
        factories.processing_document(connection, a.id, a.user, lease="-1 second")
        queued = factories.document(connection, a.id, a.user)

    assert _claim(worker_engine, max_active=2) == []
    assert [row[0] for row in _claim(worker_engine, max_active=3)] == [queued]
    assert _claim(worker_engine, max_active=10) == []  # the queue is empty


def test_simultaneous_claims_never_exceed_the_limit(
    worker_engine: Engine, database: Engine, owner_engine: Engine
) -> None:
    # Without the global lock, both would count 0 active documents and both would take one.
    with database.begin() as connection:
        a = _tenant(connection)
        for minutes in (2, 1):
            factories.document(
                connection, a.id, a.user, created_at=_at(connection, f"{minutes} minutes")
            )
    second: list[Any] = []
    pid: list[int] = []

    with worker_engine.begin() as first:
        taken = first.execute(text(CLAIM), {"max_active": 1, "limit": "10 minutes"}).all()

        def claim_again() -> None:
            with worker_engine.begin() as connection:
                pid.append(connection.execute(text("SELECT pg_backend_pid()")).scalar())
                second.extend(
                    connection.execute(text(CLAIM), {"max_active": 1, "limit": "10 minutes"}).all()
                )

        thread = threading.Thread(target=claim_again)
        thread.start()
        wait_until_blocked(owner_engine, pid)
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert len(taken) == 1
    assert second == []


def test_simultaneous_claims_take_different_documents(
    worker_engine: Engine, database: Engine, owner_engine: Engine
) -> None:
    with database.begin() as connection:
        a = _tenant(connection)
        documents = {factories.document(connection, a.id, a.user) for _ in range(2)}
    second: list[Any] = []
    pid: list[int] = []

    with worker_engine.begin() as first:
        taken = first.execute(text(CLAIM), {"max_active": 2, "limit": "10 minutes"}).all()

        def claim_again() -> None:
            with worker_engine.begin() as connection:
                pid.append(connection.execute(text("SELECT pg_backend_pid()")).scalar())
                second.extend(
                    connection.execute(text(CLAIM), {"max_active": 2, "limit": "10 minutes"}).all()
                )

        thread = threading.Thread(target=claim_again)
        thread.start()
        wait_until_blocked(owner_engine, pid)
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert {taken[0][0], second[0][0]} == documents


def test_claim_skips_a_document_locked_by_another_transaction(
    worker_engine: Engine, api_engine: Engine, database: Engine
) -> None:
    # SKIP LOCKED: a queued document that another transaction is changing, here being
    # deleted, does not hold up the queue.
    with database.begin() as connection:
        a = _tenant(connection)
        oldest = factories.document(connection, a.id, a.user, created_at=_at(connection, "1 hour"))
        next_one = factories.document(connection, a.id, a.user)

    with tenant_transaction(api_engine, a.id) as deleting:
        deleting.execute(
            text("UPDATE documents SET deleted_at = now() WHERE id = :id"), {"id": oldest}
        )
        taken = _claim(worker_engine)

    assert [row[0] for row in taken] == [next_one]


# ------------------------------------------------------- recover_expired_leases

RECOVER = "SELECT * FROM recover_expired_leases()"


def test_recover_expired_leases(worker_engine: Engine, database: Engine) -> None:
    with database.begin() as connection:
        a, b = _tenant(connection), _tenant(connection)
        first = factories.processing_document(connection, a.id, a.user, lease="-1 second")
        third = factories.processing_document(
            connection, a.id, a.user, lease="-1 second", interruptions=2
        )
        # The lease reached the deadline: the time limit is used up.
        timed_out = factories.processing_document(
            connection, b.id, b.user, lease="-1 second", deadline="-1 second"
        )
        valid = factories.processing_document(connection, a.id, a.user)
        deleted = factories.processing_document(
            connection, a.id, a.user, lease="-1 second", deleted_at=factories.now(connection)
        )
        queued = factories.document(connection, a.id, a.user)

    recovered = {tuple(row) for row in run(worker_engine, RECOVER)}

    assert recovered == {
        (first, a.id, "queued"),
        (third, a.id, "failed"),
        (timed_out, b.id, "failed"),
    }
    with database.connect() as connection:
        rows = {
            d: factories.row(connection, d)
            for d in (first, third, timed_out, valid, deleted, queued)
        }
    summary = {
        d: (
            r["status"],
            r["failure_code"],
            r["interruptions"],
            r["lease_token"] is None,
            r["finished_at"] is None,
        )
        for d, r in rows.items()
    }
    assert summary == {
        first: ("queued", None, 1, True, True),
        third: ("failed", "processing_interrupted", 3, True, False),
        timed_out: ("failed", "time_limit_exceeded", 1, True, False),
        valid: ("processing", None, 0, False, True),
        deleted: ("processing", None, 0, False, True),
        queued: ("queued", None, 0, True, True),
    }
    assert run(worker_engine, RECOVER) == []


# ------------------------------------------------------ purge_deleted_documents

PURGE = "SELECT purge_deleted_documents(:limit)"


def _purge(engine: Engine, limit: int = 10) -> int:
    return int(run(engine, PURGE, {"limit": limit})[0][0])


def test_purge_removes_deleted_documents_with_their_files_and_chunks(
    worker_engine: Engine, database: Engine
) -> None:
    with database.begin() as connection:
        a = _tenant(connection)
        now = factories.now(connection)
        removed = factories.ready_document(connection, a.id, a.user, deleted_at=now)
        factories.file(connection, removed, a.id)
        factories.chunk(connection, removed, a.id)
        expired = factories.processing_document(
            connection, a.id, a.user, lease="-1 second", deleted_at=now
        )
        # Deleted while a worker still holds a valid lease: it waits for the lease to end.
        leased = factories.processing_document(connection, a.id, a.user, deleted_at=now)
        kept = factories.ready_document(connection, a.id, a.user)
        factories.chunk(connection, kept, a.id)

    assert _purge(worker_engine) == 2

    with database.connect() as connection:
        left = set(connection.execute(text("SELECT id FROM documents")).scalars())
        files = connection.execute(text("SELECT count(*) FROM document_files")).scalar()
        chunks = set(connection.execute(text("SELECT document_id FROM chunks")).scalars())
    assert left == {leased, kept}
    assert expired not in left
    assert (files, chunks) == (0, {kept})


def test_purge_takes_the_oldest_deletions_up_to_the_limit(
    worker_engine: Engine, database: Engine
) -> None:
    with database.begin() as connection:
        a = _tenant(connection)
        documents = [
            factories.document(connection, a.id, a.user, deleted_at=_at(connection, f"{n} hours"))
            for n in (3, 2, 1)
        ]

    # The worker calls it until it returns 0 (docs/data-model.md).
    assert _purge(worker_engine, 2) == 2
    with database.connect() as connection:
        left = list(connection.execute(text("SELECT id FROM documents")).scalars())
    assert left == [documents[2]]
    assert _purge(worker_engine, 2) == 1
    assert _purge(worker_engine, 2) == 0


def test_purge_skips_a_document_that_an_old_worker_still_writes_to(
    worker_engine: Engine, database: Engine
) -> None:
    # An old worker inserting chunks holds a key-share lock on the document. Cleanup skips
    # the row instead of waiting, and removes it in a later run.
    with database.begin() as connection:
        a = _tenant(connection)
        document = factories.processing_document(
            connection, a.id, a.user, lease="-1 second", deleted_at=factories.now(connection)
        )

    with tenant_transaction(worker_engine, a.id) as old_worker:
        old_worker.execute(
            text(
                "INSERT INTO chunks (document_id, tenant_id, ordinal, content, line_start, "
                "line_end, embedding) VALUES (:d, :t, 0, 'x', 1, 1, CAST(:e AS vector))"
            ),
            {"d": document, "t": a.id, "e": factories.vector()},
        )
        assert _purge(worker_engine) == 0
        old_worker.rollback()

    assert _purge(worker_engine) == 1
    # After cleanup, the old worker can change nothing, and the foreign key refuses chunks.
    refused(
        worker_engine,
        "INSERT INTO chunks (document_id, tenant_id, ordinal, content, line_start, line_end, "
        "embedding) VALUES (:d, :t, 0, 'x', 1, 1, CAST(:e AS vector))",
        {"d": document, "t": a.id, "e": factories.vector()},
        tenant=a.id,
        error=psycopg.errors.ForeignKeyViolation,
    )


# --------------------------------------------------- requeue_outdated_documents

REQUEUE = "SELECT requeue_outdated_documents(:model, :limit)"


def _requeue(engine: Engine, limit: int, model: str = "model-new") -> int:
    return int(run(engine, REQUEUE, {"model": model, "limit": limit})[0][0])


def test_requeue_fills_only_free_places_of_each_tenant(
    operator_engine: Engine, database: Engine
) -> None:
    with database.begin() as connection:
        a, b = _tenant(connection), _tenant(connection)
        old_a = [
            factories.ready_document(
                connection,
                a.id,
                a.user,
                embedding_model="model-old",
                interruptions=1,
                created_at=_at(connection, f"{n} hours"),
            )
            for n in (3, 2, 1)
        ]
        for document in old_a:
            factories.chunk(connection, document, a.id)
        current = factories.ready_document(connection, a.id, a.user, embedding_model="model-new")
        factories.chunk(connection, current, a.id)
        factories.ready_document(
            connection,
            a.id,
            a.user,
            embedding_model="model-old",
            deleted_at=factories.now(connection),
        )
        factories.document(connection, a.id, a.user)  # one place of A's queue is taken
        old_b = factories.ready_document(connection, b.id, b.user, embedding_model="model-old")

    # A queue limit of 3: two free places for A, three for B.
    assert _requeue(operator_engine, 3) == 3

    with database.connect() as connection:
        rows = {d: factories.row(connection, d) for d in (*old_a, current, old_b)}
        chunked = set(connection.execute(text("SELECT document_id FROM chunks")).scalars())
    requeued = {old_a[0], old_a[1], old_b}
    for document, row in rows.items():
        if document in requeued:
            assert (
                row["status"],
                row["embedding_model"],
                row["interruptions"],
                row["finished_at"],
            ) == ("queued", None, 0, None)
        else:
            assert row["status"] == "ready"
    assert chunked == {old_a[2], current}

    # No free place is left for A, and B has nothing outdated.
    assert _requeue(operator_engine, 3) == 0
    status = run(operator_engine, "SELECT * FROM index_status('model-new')")
    assert tuple(status[0]) == (1, 4)


def test_requeue_with_a_full_queue_changes_nothing(
    operator_engine: Engine, database: Engine
) -> None:
    with database.begin() as connection:
        a = _tenant(connection)
        factories.ready_document(connection, a.id, a.user, embedding_model="model-old")
        factories.document(connection, a.id, a.user)
        factories.processing_document(connection, a.id, a.user)

    assert _requeue(operator_engine, 1) == 0


def test_requeue_waits_for_an_upload_of_the_same_tenant(
    operator_engine: Engine, api_engine: Engine, database: Engine, owner_engine: Engine
) -> None:
    # Uploads and re-indexing of one tenant take turns (the per-tenant lock), so the
    # queue limit holds even when both run at once.
    with database.begin() as connection:
        a = _tenant(connection)
        for _ in range(2):
            factories.ready_document(connection, a.id, a.user, embedding_model="model-old")
    result: list[int] = []
    pid: list[int] = []

    with tenant_transaction(api_engine, a.id) as upload:
        upload.execute(text("SELECT pg_advisory_xact_lock(1, hashtext(:t))"), {"t": str(a.id)})

        def requeue() -> None:
            with operator_engine.begin() as connection:
                pid.append(connection.execute(text("SELECT pg_backend_pid()")).scalar())
                result.append(
                    connection.execute(
                        text(REQUEUE), {"model": "model-new", "limit": 2}
                    ).scalar_one()
                )

        thread = threading.Thread(target=requeue)
        thread.start()
        wait_until_blocked(owner_engine, pid)
        upload.execute(
            text(
                "INSERT INTO documents (tenant_id, uploaded_by, name, format, size_bytes, "
                "content_hash) VALUES (:t, :u, 'new.txt', 'txt', 1, :h)"
            ),
            {"t": a.id, "u": a.user, "h": factories.digest("new upload")},
        )
    thread.join(timeout=10)

    assert not thread.is_alive()
    # The upload took one of the two places before re-indexing counted them.
    assert result == [1]
    with database.connect() as connection:
        unfinished = connection.execute(
            text("SELECT count(*) FROM documents WHERE status IN ('queued', 'processing')")
        ).scalar()
    assert unfinished == 2
