"""The schema in the database is the one of docs/data-model.md.

The expected values are written out in full, so that any change to the schema needs a
deliberate change here too. The schema check at the end also catches tables that a later
migration adds without protection.
"""

import pytest
from sqlalchemy import Engine, text

from app.config import API_ROLE, OPERATOR_ROLE, OWNER_ROLE, WORKER_ROLE

pytestmark = pytest.mark.integration

APPLICATION_ROLES = (API_ROLE, WORKER_ROLE, OPERATOR_ROLE)
TIME = "timestamp with time zone"

# table: (column, type, NOT NULL, default)
COLUMNS = {
    "tenants": [
        ("id", "uuid", True, "gen_random_uuid()"),
        ("name", "text", True, None),
        ("created_at", TIME, True, "now()"),
    ],
    "users": [
        ("id", "uuid", True, "gen_random_uuid()"),
        ("tenant_id", "uuid", True, None),
        ("name", "text", True, None),
        ("role", "text", True, None),
        ("created_at", TIME, True, "now()"),
        ("disabled_at", TIME, False, None),
    ],
    "access_tokens": [
        ("id", "uuid", True, "gen_random_uuid()"),
        ("user_id", "uuid", True, None),
        ("tenant_id", "uuid", True, None),
        ("token_hash", "bytea", True, None),
        ("created_at", TIME, True, "now()"),
        ("expires_at", TIME, True, None),
        ("revoked_at", TIME, False, None),
    ],
    "documents": [
        ("id", "uuid", True, "gen_random_uuid()"),
        ("tenant_id", "uuid", True, None),
        ("uploaded_by", "uuid", True, None),
        ("name", "text", True, None),
        ("format", "text", True, None),
        ("size_bytes", "integer", True, None),
        ("content_hash", "bytea", True, None),
        ("status", "text", True, "'queued'::text"),
        ("failure_code", "text", False, None),
        ("pages_without_text", "integer[]", True, "'{}'::integer[]"),
        ("embedding_model", "text", False, None),
        ("interruptions", "smallint", True, "0"),
        ("lease_token", "uuid", False, None),
        ("lease_expires_at", TIME, False, None),
        ("processing_deadline", TIME, False, None),
        ("created_at", TIME, True, "now()"),
        ("finished_at", TIME, False, None),
        ("deleted_at", TIME, False, None),
    ],
    "document_files": [
        ("document_id", "uuid", True, None),
        ("tenant_id", "uuid", True, None),
        ("content", "bytea", True, None),
    ],
    "chunks": [
        ("id", "uuid", True, "gen_random_uuid()"),
        ("document_id", "uuid", True, None),
        ("tenant_id", "uuid", True, None),
        ("ordinal", "integer", True, None),
        ("content", "text", True, None),
        ("page_start", "integer", False, None),
        ("page_end", "integer", False, None),
        ("line_start", "integer", False, None),
        ("line_end", "integer", False, None),
        ("embedding", "vector(384)", True, None),
    ],
}

# PostgreSQL's normalised form of each constraint in docs/data-model.md.
CONSTRAINTS = {
    "tenants": {
        "PRIMARY KEY (id)",
        "UNIQUE (name)",
    },
    "users": {
        "PRIMARY KEY (id)",
        "FOREIGN KEY (tenant_id) REFERENCES tenants(id)",
        "CHECK ((role = ANY (ARRAY['viewer'::text, 'contributor'::text, 'admin'::text])))",
        "UNIQUE (tenant_id, name)",
        "UNIQUE (id, tenant_id)",
    },
    "access_tokens": {
        "PRIMARY KEY (id)",
        "UNIQUE (token_hash)",
        "CHECK ((octet_length(token_hash) = 32))",
        "FOREIGN KEY (user_id, tenant_id) REFERENCES users(id, tenant_id)",
    },
    "documents": {
        "PRIMARY KEY (id)",
        "FOREIGN KEY (tenant_id) REFERENCES tenants(id)",
        "CHECK (((char_length(name) >= 1) AND (char_length(name) <= 255)))",
        "CHECK ((format = ANY (ARRAY['pdf'::text, 'txt'::text])))",
        "CHECK (((size_bytes >= 1) AND (size_bytes <= 20000000)))",
        "CHECK ((octet_length(content_hash) = 32))",
        "CHECK ((status = ANY (ARRAY['queued'::text, 'processing'::text, 'ready'::text, "
        "'failed'::text])))",
        "CHECK (((interruptions >= 0) AND (interruptions <= 3)))",
        "UNIQUE (id, tenant_id)",
        "FOREIGN KEY (uploaded_by, tenant_id) REFERENCES users(id, tenant_id)",
        "CHECK (((status = 'processing'::text) = (lease_token IS NOT NULL)))",
        "CHECK (((lease_token IS NULL) = (lease_expires_at IS NULL)))",
        "CHECK (((status <> 'processing'::text) OR (processing_deadline IS NOT NULL)))",
        "CHECK ((lease_expires_at <= processing_deadline))",
        "CHECK (((status = 'failed'::text) = (failure_code IS NOT NULL)))",
        "CHECK (((status = 'ready'::text) = (embedding_model IS NOT NULL)))",
    },
    "document_files": {
        "PRIMARY KEY (document_id)",
        "FOREIGN KEY (document_id, tenant_id) REFERENCES documents(id, tenant_id) "
        "ON DELETE CASCADE",
    },
    "chunks": {
        "PRIMARY KEY (id)",
        "CHECK ((ordinal >= 0))",
        "CHECK ((content <> ''::text))",
        "UNIQUE (document_id, ordinal)",
        "FOREIGN KEY (document_id, tenant_id) REFERENCES documents(id, tenant_id) "
        "ON DELETE CASCADE",
        "CHECK ((((page_start IS NOT NULL) AND (page_end IS NOT NULL) AND (line_start IS NULL) "
        "AND (line_end IS NULL) AND (page_start >= 1) AND (page_end >= page_start)) OR "
        "((line_start IS NOT NULL) AND (line_end IS NOT NULL) AND (page_start IS NULL) AND "
        "(page_end IS NULL) AND (line_start >= 1) AND (line_end >= line_start))))",
    },
}

# Indexes other than those of primary keys and UNIQUE constraints.
INDEXES = {
    "documents_active_content_uq": "CREATE UNIQUE INDEX documents_active_content_uq ON "
    "public.documents USING btree (tenant_id, content_hash) "
    "WHERE ((deleted_at IS NULL) AND (status <> 'failed'::text))",
    "documents_list_idx": "CREATE INDEX documents_list_idx ON public.documents USING btree "
    "(tenant_id, created_at DESC, id DESC) WHERE (deleted_at IS NULL)",
    "documents_queue_idx": "CREATE INDEX documents_queue_idx ON public.documents USING btree "
    "(created_at) WHERE ((status = 'queued'::text) AND (deleted_at IS NULL))",
    "documents_unfinished_idx": "CREATE INDEX documents_unfinished_idx ON public.documents "
    "USING btree (tenant_id) WHERE ((status = ANY (ARRAY['queued'::text, 'processing'::text])) "
    "AND (deleted_at IS NULL))",
    "documents_lease_idx": "CREATE INDEX documents_lease_idx ON public.documents USING btree "
    "(lease_expires_at) WHERE (status = 'processing'::text)",
    "documents_deleted_idx": "CREATE INDEX documents_deleted_idx ON public.documents USING "
    "btree (deleted_at) WHERE (deleted_at IS NOT NULL)",
    "chunks_tenant_idx": "CREATE INDEX chunks_tenant_idx ON public.chunks USING btree (tenant_id)",
}

FUNCTIONS = {
    # name: (arguments, result, language, volatility, SECURITY DEFINER)
    "current_tenant_id": ("", "uuid", "sql", "s", False),
    "authenticate": (
        "p_token_hash bytea",
        "TABLE(user_id uuid, tenant_id uuid, role text)",
        "sql",
        "s",
        True,
    ),
    "check_sources": (
        "p_chunk_ids uuid[]",
        "TABLE(chunk_id uuid, result text)",
        "plpgsql",
        "v",
        True,
    ),
    "index_status": (
        "p_model text",
        "TABLE(outdated bigint, unfinished bigint)",
        "sql",
        "s",
        True,
    ),
    "claim_document": (
        "p_max_active integer, p_time_limit interval",
        "TABLE(document_id uuid, tenant_id uuid, format text, lease_token uuid)",
        "plpgsql",
        "v",
        True,
    ),
    "recover_expired_leases": (
        "",
        "TABLE(document_id uuid, tenant_id uuid, new_status text)",
        "sql",
        "v",
        True,
    ),
    "purge_deleted_documents": ("p_limit integer", "bigint", "sql", "v", True),
    "requeue_outdated_documents": (
        "p_model text, p_queue_limit integer",
        "bigint",
        "plpgsql",
        "v",
        True,
    ),
}

# Functions of the schema, without those of extensions such as pgvector.
OWN_FUNCTIONS = """
    SELECT p.proname, pg_get_function_arguments(p.oid), pg_get_function_result(p.oid),
           l.lanname, p.provolatile, p.prosecdef, p.proconfig, pg_get_userbyid(p.proowner)
    FROM pg_proc p
    JOIN pg_language l ON l.oid = p.prolang
    WHERE p.pronamespace = 'public'::regnamespace
      AND NOT EXISTS (
          SELECT FROM pg_depend e
          WHERE e.classid = 'pg_proc'::regclass AND e.objid = p.oid AND e.deptype = 'e'
      )
"""


def test_tables_and_columns(database: Engine) -> None:
    with database.connect() as connection:
        rows = connection.execute(
            text(
                """
                SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod),
                       a.attnotnull, pg_get_expr(d.adbin, d.adrelid)
                FROM pg_class c
                JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0
                                   AND NOT a.attisdropped
                LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
                WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r'
                  AND c.relname <> 'alembic_version'
                ORDER BY c.relname, a.attnum
                """
            )
        ).all()

    found: dict[str, list[tuple[str, str, bool, str | None]]] = {}
    for table, *column in rows:
        found.setdefault(table, []).append((column[0], column[1], column[2], column[3]))
    assert found == COLUMNS


def test_constraints(database: Engine) -> None:
    with database.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT conrelid::regclass::text, pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE connamespace = 'public'::regnamespace "
                "AND conrelid <> 'alembic_version'::regclass"
            )
        ).all()

    found: dict[str, set[str]] = {}
    for table, definition in rows:
        found.setdefault(table, set()).add(definition)
    assert found == CONSTRAINTS


def test_check_constraints_are_named(database: Engine) -> None:
    # Named, so that errors and tests can refer to them; none has a generated name.
    with database.connect() as connection:
        names = connection.execute(
            text(
                "SELECT conname FROM pg_constraint WHERE contype = 'c' "
                "AND connamespace = 'public'::regnamespace"
            )
        ).scalars()
        assert all(name.endswith("_check") for name in names)


def test_indexes(database: Engine) -> None:
    with database.connect() as connection:
        rows = connection.execute(
            text(
                """
                SELECT c.relname, pg_get_indexdef(i.indexrelid)
                FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
                WHERE c.relnamespace = 'public'::regnamespace
                  AND NOT EXISTS (SELECT FROM pg_constraint k WHERE k.conindid = i.indexrelid)
                """
            )
        ).all()

    assert dict(rows) == INDEXES


def test_there_is_no_vector_index(database: Engine) -> None:
    # Search is exact (architecture decision D6).
    with database.connect() as connection:
        count = connection.execute(
            text(
                "SELECT count(*) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_am m ON m.oid = c.relam "
                "WHERE c.relnamespace = 'public'::regnamespace AND m.amname <> 'btree'"
            )
        ).scalar()
    assert count == 0


def test_storage_of_files_and_vectors(database: Engine) -> None:
    with database.connect() as connection:
        storage = dict(
            connection.execute(
                text(
                    "SELECT attrelid::regclass::text || '.' || attname, attstorage "
                    "FROM pg_attribute WHERE (attrelid, attname) IN "
                    "(('document_files'::regclass, 'content'), ('chunks'::regclass, 'embedding'))"
                )
            ).all()
        )
    # EXTERNAL: no compression of files that are compressed already. PLAIN: vectors stay
    # inside the rows, for scan speed.
    assert storage == {"document_files.content": "e", "chunks.embedding": "p"}


def test_functions(database: Engine) -> None:
    with database.connect() as connection:
        rows = connection.execute(text(OWN_FUNCTIONS)).all()

    found = {
        name: (args, result, lang, volatility, definer)
        for name, args, result, lang, volatility, definer, _, _ in rows
    }
    assert found == FUNCTIONS


def test_security_definer_functions_fix_their_search_path(database: Engine) -> None:
    with database.connect() as connection:
        rows = connection.execute(text(OWN_FUNCTIONS)).all()

    for name, _, _, _, _, definer, config, _ in rows:
        if definer:
            # public for the tables, pg_temp last: a caller's temporary objects never win.
            assert config == ["search_path=public, pg_temp"], name
        else:
            assert config is None, name


def test_owner_owns_every_object(database: Engine) -> None:
    with database.connect() as connection:
        table_owners = connection.execute(
            text(
                "SELECT DISTINCT pg_get_userbyid(relowner) FROM pg_class "
                "WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'i', 'S', 'v')"
                " AND NOT EXISTS (SELECT FROM pg_depend e WHERE e.classid = 'pg_class'::regclass"
                " AND e.objid = pg_class.oid AND e.deptype = 'e')"
            )
        ).scalars()
        function_owners = {row[-1] for row in connection.execute(text(OWN_FUNCTIONS))}
        policy_tables = connection.execute(
            text(
                "SELECT DISTINCT pg_get_userbyid(c.relowner) FROM pg_policy p "
                "JOIN pg_class c ON c.oid = p.polrelid"
            )
        ).scalars()

        assert set(table_owners) == {OWNER_ROLE}
        assert function_owners == {OWNER_ROLE}
        assert set(policy_tables) == {OWNER_ROLE}


def test_every_tenant_table_has_row_level_security(database: Engine) -> None:
    # docs/data-model.md: "every table with tenant_id has RLS enabled". Every table of
    # the schema has it, so a table added without protection fails here.
    with database.connect() as connection:
        rows = connection.execute(
            text(
                """
                SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
                FROM pg_class c
                WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p')
                  AND c.relname <> 'alembic_version'
                """
            )
        ).all()

    for name, enabled, forced in rows:
        assert enabled, f"{name} has no Row-Level Security"
        # Not forced: the functions that cross tenants run with the owner's rights.
        assert not forced, name
    assert {name for name, *_ in rows} == set(COLUMNS)


def test_policies(database: Engine) -> None:
    with database.connect() as connection:
        rows = connection.execute(
            text(
                """
                SELECT tablename, policyname, permissive, roles::text[], cmd, qual, with_check
                FROM pg_policies WHERE schemaname = 'public'
                """
            )
        ).all()

    tenant = "(tenant_id = ( SELECT current_tenant_id() AS current_tenant_id))"
    expected = {
        (table, "tenant_rows", "PERMISSIVE", (API_ROLE, WORKER_ROLE), "ALL", tenant, tenant)
        for table in ("documents", "document_files", "chunks")
    } | {
        (table, "operator_rows", "PERMISSIVE", (OPERATOR_ROLE,), "ALL", "true", "true")
        for table in ("tenants", "users", "access_tokens")
    }
    found = {(t, p, m, tuple(sorted(r)), c, q, w) for t, p, m, r, c, q, w in rows}
    assert found == expected


def test_application_roles_are_not_privileged_and_own_nothing(database: Engine) -> None:
    with database.connect() as connection:
        rows = connection.execute(
            text(
                """
                SELECT r.rolname, r.rolsuper, r.rolbypassrls, r.rolcreaterole, r.rolcreatedb,
                       r.rolreplication, r.rolinherit,
                       EXISTS (SELECT FROM pg_class c WHERE c.relowner = r.oid),
                       EXISTS (SELECT FROM pg_proc p WHERE p.proowner = r.oid),
                       EXISTS (SELECT FROM pg_namespace n WHERE n.nspowner = r.oid),
                       EXISTS (SELECT FROM pg_auth_members m WHERE m.member = r.oid)
                FROM pg_roles r WHERE r.rolname = ANY (:roles)
                """
            ),
            {"roles": [OWNER_ROLE, *APPLICATION_ROLES]},
        ).all()

    found = {name: tuple(flags) for name, *flags in rows}
    # rolinherit is PostgreSQL's default; no role is a member of another, so it grants nothing.
    unprivileged = (False, False, False, False, False, True)
    assert found == {
        OWNER_ROLE: (*unprivileged, True, True, False, False),
        **{role: (*unprivileged, False, False, False, False) for role in APPLICATION_ROLES},
    }
