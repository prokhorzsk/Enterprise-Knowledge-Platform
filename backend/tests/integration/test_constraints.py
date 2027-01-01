"""Constraints of the schema: each one rejects what docs/data-model.md excludes.

The rows are written by the owner, whom Row-Level Security does not restrict, so only the
constraints stand in the way. Every refusal is checked by the name of the constraint that
caused it, so that a test cannot pass because of some other error.
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import psycopg
import pytest
import sqlalchemy.exc
from sqlalchemy import Connection, Engine, text

from app.db import tenant_transaction
from tests.integration import factories
from tests.integration.checks import wait_until_blocked

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class Base:
    tenant: UUID
    user: UUID
    other_tenant: UUID
    other_user: UUID


@pytest.fixture
def base(database: Engine) -> Base:
    with database.begin() as connection:
        tenant = factories.tenant(connection)
        other = factories.tenant(connection)
        return Base(
            tenant, factories.user(connection, tenant), other, factories.user(connection, other)
        )


def _refused(
    database: Engine,
    action: Callable[[Connection], Any],
    error: type[psycopg.Error],
    constraint: str | None,
) -> None:
    with pytest.raises(sqlalchemy.exc.DBAPIError) as raised, database.begin() as connection:
        action(connection)
    original = raised.value.orig
    assert isinstance(original, error), f"{type(original).__name__}: {original}"
    if constraint is not None:
        assert original.diag.constraint_name == constraint


def _check(database: Engine, action: Callable[[Connection], Any], constraint: str) -> None:
    _refused(database, action, psycopg.errors.CheckViolation, constraint)


def test_tenant_names_are_unique(database: Engine) -> None:
    with database.begin() as connection:
        factories.tenant(connection, name="acme")
    _refused(
        database,
        lambda c: factories.tenant(c, name="acme"),
        psycopg.errors.UniqueViolation,
        "tenants_name_key",
    )


def test_users(database: Engine, base: Base) -> None:
    _check(database, lambda c: factories.user(c, base.tenant, role="owner"), "users_role_check")
    with database.begin() as connection:
        for role in ("viewer", "contributor", "admin"):
            factories.user(connection, base.tenant, role=role)
        factories.user(connection, base.tenant, name="ann")
        # The same name in another tenant is another user.
        factories.user(connection, base.other_tenant, name="ann")
    _refused(
        database,
        lambda c: factories.user(c, base.tenant, name="ann"),
        psycopg.errors.UniqueViolation,
        "users_tenant_id_name_key",
    )
    _refused(
        database,
        lambda c: factories.user(c, factories.text_uuid(c)),
        psycopg.errors.ForeignKeyViolation,
        "users_tenant_id_fkey",
    )


def test_access_tokens(database: Engine, base: Base) -> None:
    def token(**values: Any) -> Callable[[Connection], Any]:
        return lambda c: factories.token(
            c,
            values.pop("user_id", base.user),
            values.pop("tenant_id", base.tenant),
            values.pop("token_hash", factories.digest(factories.unique("token"))),
            **values,
        )

    for size in (0, 31, 33):
        _check(database, token(token_hash=b"x" * size), "access_tokens_token_hash_check")
    with database.begin() as connection:
        token(token_hash=factories.digest("taken"))(connection)
    _refused(
        database,
        token(token_hash=factories.digest("taken")),
        psycopg.errors.UniqueViolation,
        "access_tokens_token_hash_key",
    )
    _refused(database, token(expires_at=None), psycopg.errors.NotNullViolation, None)
    # A token of a user, recorded for another tenant: the composite foreign key refuses it.
    _refused(
        database,
        token(tenant_id=base.other_tenant),
        psycopg.errors.ForeignKeyViolation,
        "access_tokens_user_id_tenant_id_fkey",
    )


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"name": ""}, "documents_name_check"),
        ({"name": "x" * 256}, "documents_name_check"),
        ({"format": "docx"}, "documents_format_check"),
        ({"size_bytes": 0}, "documents_size_bytes_check"),
        ({"size_bytes": 20_000_001}, "documents_size_bytes_check"),
        ({"content_hash": b"x" * 31}, "documents_content_hash_check"),
        ({"status": "deleted"}, "documents_status_check"),
        ({"interruptions": -1}, "documents_interruptions_check"),
        ({"interruptions": 4}, "documents_interruptions_check"),
    ],
)
def test_document_column_limits(
    database: Engine, base: Base, values: dict[str, Any], constraint: str
) -> None:
    _check(database, lambda c: factories.document(c, base.tenant, base.user, **values), constraint)


def test_document_column_limits_accept_their_bounds(database: Engine, base: Base) -> None:
    with database.begin() as connection:
        for values in (
            {"name": "x", "size_bytes": 1, "format": "pdf"},
            {"name": "x" * 255, "size_bytes": 20_000_000, "interruptions": 3},
        ):
            factories.document(connection, base.tenant, base.user, **values)


LEASE = "gen_random_uuid()"


@pytest.mark.parametrize(
    ("assignment", "constraint"),
    [
        # processing <=> a lease token
        ("status = 'processing', processing_deadline = now()", "documents_lease_status_check"),
        (f"lease_token = {LEASE}, lease_expires_at = now()", "documents_lease_status_check"),
        # a token <=> its expiry
        ("lease_expires_at = now()", "documents_lease_expiry_check"),
        (
            f"status = 'processing', lease_token = {LEASE}, processing_deadline = now()",
            "documents_lease_expiry_check",
        ),
        # processing needs a deadline, and the lease never outlives it
        (
            f"status = 'processing', lease_token = {LEASE}, lease_expires_at = now()",
            "documents_processing_deadline_check",
        ),
        (
            f"status = 'processing', lease_token = {LEASE}, lease_expires_at = now(), "
            "processing_deadline = now() - interval '1 second'",
            "documents_lease_deadline_check",
        ),
        # failed <=> a failure code
        ("status = 'failed'", "documents_failure_code_check"),
        ("failure_code = 'parse_error'", "documents_failure_code_check"),
        # ready <=> an embedding model
        ("status = 'ready'", "documents_embedding_model_check"),
        ("embedding_model = 'model-a'", "documents_embedding_model_check"),
    ],
)
def test_document_status_rules(
    database: Engine, base: Base, assignment: str, constraint: str
) -> None:
    with database.begin() as connection:
        document = factories.document(connection, base.tenant, base.user)

    _check(
        database,
        lambda c: c.execute(
            text(f"UPDATE documents SET {assignment} WHERE id = :id"),  # noqa: S608
            {"id": document},
        ),
        constraint,
    )


def test_document_status_rules_accept_every_valid_status(database: Engine, base: Base) -> None:
    with database.begin() as connection:
        factories.document(connection, base.tenant, base.user)
        factories.processing_document(connection, base.tenant, base.user)
        # A lease that ends exactly at the deadline is allowed.
        factories.processing_document(
            connection, base.tenant, base.user, lease="1 minute", deadline="1 minute"
        )
        factories.ready_document(connection, base.tenant, base.user)
        factories.document(
            connection, base.tenant, base.user, status="failed", failure_code="parse_error"
        )


def test_document_uploader_belongs_to_its_tenant(database: Engine, base: Base) -> None:
    _refused(
        database,
        lambda c: factories.document(c, base.tenant, base.other_user),
        psycopg.errors.ForeignKeyViolation,
        "documents_uploaded_by_tenant_id_fkey",
    )
    _refused(
        database,
        lambda c: factories.document(c, factories.text_uuid(c), base.user),
        psycopg.errors.ForeignKeyViolation,
        None,
    )


def test_document_files(database: Engine, base: Base) -> None:
    with database.begin() as connection:
        document = factories.document(connection, base.tenant, base.user)
        factories.file(connection, document, base.tenant)

    # One file per document.
    _refused(
        database,
        lambda c: factories.file(c, document, base.tenant),
        psycopg.errors.UniqueViolation,
        "document_files_pkey",
    )
    # A file recorded for another tenant than its document's.
    with database.begin() as connection:
        other = factories.document(connection, base.tenant, base.user)
    _refused(
        database,
        lambda c: factories.file(c, other, base.other_tenant),
        psycopg.errors.ForeignKeyViolation,
        "document_files_document_id_tenant_id_fkey",
    )


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"ordinal": -1}, "chunks_ordinal_check"),
        ({"content": ""}, "chunks_content_check"),
        # exactly one kind of location
        ({"page_start": 1, "page_end": 1}, "chunks_location_check"),
        ({"line_start": None, "line_end": None}, "chunks_location_check"),
        ({"line_end": None}, "chunks_location_check"),
        ({"line_start": 0, "line_end": 1}, "chunks_location_check"),
        ({"line_start": 3, "line_end": 2}, "chunks_location_check"),
        (
            {"line_start": None, "line_end": None, "page_start": 0, "page_end": 1},
            "chunks_location_check",
        ),
        (
            {"line_start": None, "line_end": None, "page_start": 2, "page_end": 1},
            "chunks_location_check",
        ),
    ],
)
def test_chunk_rules(database: Engine, base: Base, values: dict[str, Any], constraint: str) -> None:
    with database.begin() as connection:
        document = factories.ready_document(connection, base.tenant, base.user)

    _check(database, lambda c: factories.chunk(c, document, base.tenant, **values), constraint)


def test_chunks(database: Engine, base: Base) -> None:
    with database.begin() as connection:
        document = factories.ready_document(connection, base.tenant, base.user)
        factories.chunk(connection, document, base.tenant, ordinal=0)
        factories.chunk(
            connection,
            document,
            base.tenant,
            ordinal=1,
            line_start=None,
            line_end=None,
            page_start=1,
            page_end=3,
        )

    _refused(
        database,
        lambda c: factories.chunk(c, document, base.tenant, ordinal=0),
        psycopg.errors.UniqueViolation,
        "chunks_document_id_ordinal_key",
    )
    _refused(
        database,
        lambda c: factories.chunk(c, document, base.other_tenant, ordinal=5),
        psycopg.errors.ForeignKeyViolation,
        "chunks_document_id_tenant_id_fkey",
    )
    # The vector size of the embedding model, and no other.
    for size in (383, 385):
        _refused(
            database,
            lambda c, size=size: c.execute(
                text(
                    "INSERT INTO chunks (document_id, tenant_id, ordinal, content, line_start, "
                    "line_end, embedding) VALUES (:d, :t, 9, 'x', 1, 1, CAST(:e AS vector))"
                ),
                {"d": document, "t": base.tenant, "e": factories.vector(size=size)},
            ),
            psycopg.errors.DataException,
            None,
        )


def test_deleting_a_document_removes_its_file_and_chunks(database: Engine, base: Base) -> None:
    with database.begin() as connection:
        document = factories.ready_document(connection, base.tenant, base.user)
        factories.file(connection, document, base.tenant)
        factories.chunk(connection, document, base.tenant)
        connection.execute(text("DELETE FROM documents WHERE id = :id"), {"id": document})
        files = connection.execute(text("SELECT count(*) FROM document_files")).scalar()
        chunks = connection.execute(text("SELECT count(*) FROM chunks")).scalar()

    assert (files, chunks) == (0, 0)


def test_one_active_document_per_tenant_and_content(database: Engine, base: Base) -> None:
    content = factories.digest("same content")
    with database.begin() as connection:
        first = factories.document(connection, base.tenant, base.user, content_hash=content)
        # Another tenant may hold the same file.
        factories.document(connection, base.other_tenant, base.other_user, content_hash=content)

    _refused(
        database,
        lambda c: factories.document(c, base.tenant, base.user, content_hash=content),
        psycopg.errors.UniqueViolation,
        "documents_active_content_uq",
    )
    # A failed document, or a deleted one, makes room for a new upload (FR-32).
    with database.begin() as connection:
        connection.execute(
            text(
                "UPDATE documents SET status = 'failed', failure_code = 'parse_error' "
                "WHERE id = :id"
            ),
            {"id": first},
        )
        second = factories.document(connection, base.tenant, base.user, content_hash=content)
        connection.execute(
            text("UPDATE documents SET deleted_at = now() WHERE id = :id"), {"id": second}
        )
        factories.document(connection, base.tenant, base.user, content_hash=content)
        active = connection.execute(
            text(
                "SELECT count(*) FROM documents WHERE tenant_id = :t AND content_hash = :h "
                "AND deleted_at IS NULL AND status <> 'failed'"
            ),
            {"t": base.tenant, "h": content},
        ).scalar()
    assert active == 1


UPLOAD = (
    "INSERT INTO documents (tenant_id, uploaded_by, name, format, size_bytes, content_hash) "
    "VALUES (:tenant, :user, 'a.txt', 'txt', 1, :hash) "
    "ON CONFLICT (tenant_id, content_hash) WHERE deleted_at IS NULL AND status <> 'failed' "
    "DO NOTHING RETURNING id"
)


def test_unique_index_decides_between_simultaneous_uploads(
    api_engine: Engine, owner_engine: Engine, base: Base
) -> None:
    # Two uploads of one file, without the per-tenant lock: the second insert waits for
    # the first transaction and then inserts nothing (FR-33). The index is the guarantee.
    content = factories.digest("simultaneous")
    params = {"tenant": base.tenant, "user": base.user, "hash": content}
    second_result: list[Any] = []
    second_pid: list[int] = []

    with tenant_transaction(api_engine, base.tenant) as first:
        first_id = first.execute(text(UPLOAD), params).scalar()

        def second_upload() -> None:
            with tenant_transaction(api_engine, base.tenant) as connection:
                second_pid.append(connection.execute(text("SELECT pg_backend_pid()")).scalar())
                second_result.extend(connection.execute(text(UPLOAD), params).all())

        thread = threading.Thread(target=second_upload)
        thread.start()
        wait_until_blocked(owner_engine, second_pid)
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert first_id is not None
    assert second_result == []
    with owner_engine.connect() as connection:
        count = connection.execute(
            text("SELECT count(*) FROM documents WHERE content_hash = :h"), {"h": content}
        ).scalar()
    assert count == 1
