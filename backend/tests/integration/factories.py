"""Test data, written by the owner role, which Row-Level Security does not restrict.

Each function takes a connection of the owner and returns the ID of the new row. The
defaults make a valid row; keyword arguments override single columns, so that tests can
also build rows in every status.
"""

import hashlib
import itertools
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, text

EMBEDDING_SIZE = 384
_counter = itertools.count(1)


def unique(prefix: str) -> str:
    return f"{prefix}-{next(_counter)}"


def digest(value: str) -> bytes:
    """32 bytes, as stored for token hashes and content hashes."""
    return hashlib.sha256(value.encode()).digest()


def vector(position: int = 0, size: int = EMBEDDING_SIZE) -> str:
    """A unit vector in pgvector's text form, pointing along `position`."""
    values = ["0"] * size
    values[position] = "1"
    return "[" + ",".join(values) + "]"


def _insert(connection: Connection, table: str, values: dict[str, Any]) -> UUID:
    columns = ", ".join(values)
    placeholders = ", ".join(f":{name}" for name in values)
    returning = "document_id" if table == "document_files" else "id"
    statement = f"INSERT INTO {table} ({columns}) VALUES ({placeholders}) RETURNING {returning}"  # noqa: S608 - names are fixed by the tests
    result: UUID = connection.execute(text(statement), values).scalar_one()
    return result


def tenant(connection: Connection, **values: Any) -> UUID:
    return _insert(connection, "tenants", {"name": unique("tenant"), **values})


def user(connection: Connection, tenant_id: UUID, **values: Any) -> UUID:
    row = {"tenant_id": tenant_id, "name": unique("user"), "role": "contributor", **values}
    return _insert(connection, "users", row)


def token(
    connection: Connection, user_id: UUID, tenant_id: UUID, token_hash: bytes, **values: Any
) -> UUID:
    row = {
        "user_id": user_id,
        "tenant_id": tenant_id,
        "token_hash": token_hash,
        "expires_at": text_time("now() + interval '1 day'", connection),
        **values,
    }
    return _insert(connection, "access_tokens", row)


def document(connection: Connection, tenant_id: UUID, uploaded_by: UUID, **values: Any) -> UUID:
    name = unique("document")
    row = {
        "tenant_id": tenant_id,
        "uploaded_by": uploaded_by,
        "name": f"{name}.txt",
        "format": "txt",
        "size_bytes": 10,
        "content_hash": digest(name),
        **values,
    }
    return _insert(connection, "documents", row)


def ready_document(
    connection: Connection, tenant_id: UUID, uploaded_by: UUID, **values: Any
) -> UUID:
    row = {"status": "ready", "embedding_model": "model-a", "finished_at": now(connection)}
    return document(connection, tenant_id, uploaded_by, **{**row, **values})


def processing_document(
    connection: Connection,
    tenant_id: UUID,
    uploaded_by: UUID,
    lease: str = "60 seconds",
    deadline: str = "10 minutes",
    **values: Any,
) -> UUID:
    """A document taken by a worker. `lease` and `deadline` are intervals from now and may
    be negative, for leases that have expired."""
    row = {
        "status": "processing",
        "lease_token": text_uuid(connection),
        "lease_expires_at": text_time(f"now() + interval '{lease}'", connection),
        "processing_deadline": text_time(f"now() + interval '{deadline}'", connection),
    }
    return document(connection, tenant_id, uploaded_by, **{**row, **values})


def file(connection: Connection, document_id: UUID, tenant_id: UUID, content: bytes = b"x") -> UUID:
    row = {"document_id": document_id, "tenant_id": tenant_id, "content": content}
    return _insert(connection, "document_files", row)


def chunk(
    connection: Connection,
    document_id: UUID,
    tenant_id: UUID,
    ordinal: int = 0,
    position: int = 0,
    **values: Any,
) -> UUID:
    row: dict[str, Any] = {
        "document_id": document_id,
        "tenant_id": tenant_id,
        "ordinal": ordinal,
        "content": f"chunk {ordinal}",
        "line_start": 1,
        "line_end": 2,
        **values,
    }
    columns = ", ".join([*row, "embedding"])
    placeholders = ", ".join([*(f":{name}" for name in row), "CAST(:embedding AS vector)"])
    statement = f"INSERT INTO chunks ({columns}) VALUES ({placeholders}) RETURNING id"  # noqa: S608 - names are fixed by the tests
    result: UUID = connection.execute(
        text(statement), {**row, "embedding": vector(position)}
    ).scalar_one()
    return result


def now(connection: Connection) -> datetime:
    result: datetime = connection.execute(text("SELECT now()")).scalar_one()
    return result


def text_time(expression: str, connection: Connection) -> datetime:
    """The value of a timestamp expression, computed by the database."""
    result: datetime = connection.execute(text(f"SELECT {expression}")).scalar_one()
    return result


def text_uuid(connection: Connection) -> UUID:
    result: UUID = connection.execute(text("SELECT gen_random_uuid()")).scalar_one()
    return result


def row(connection: Connection, document_id: UUID) -> dict[str, Any]:
    """The whole document row, as the owner sees it."""
    result = connection.execute(
        text("SELECT * FROM documents WHERE id = :id"), {"id": document_id}
    ).mappings()
    return dict(result.one())
