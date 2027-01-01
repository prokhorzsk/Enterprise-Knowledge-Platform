"""Privileges of every role, exactly as docs/data-model.md grants them, and nothing more.

Two kinds of checks: the access control lists in the catalog must hold exactly the
approved entries, and the roles must actually be refused everything else.
"""

import itertools
import uuid
from collections.abc import Iterator

import psycopg
import pytest
import sqlalchemy.exc
from sqlalchemy import Engine, text

from app.config import API_ROLE, OPERATOR_ROLE, OWNER_ROLE, WORKER_ROLE
from tests.database_guard import role_engine
from tests.integration import factories
from tests.integration.checks import refused, run

pytestmark = pytest.mark.integration

PUBLIC = "PUBLIC"
APPLICATION_ROLES = (API_ROLE, WORKER_ROLE, OPERATOR_ROLE)
TABLES = ("tenants", "users", "access_tokens", "documents", "document_files", "chunks")
TABLE_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
COLUMN_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "REFERENCES")

API_INSERT_DOCUMENT = ("tenant_id", "uploaded_by", "name", "format", "size_bytes", "content_hash")
WORKER_UPDATE_DOCUMENT = (
    "status",
    "failure_code",
    "pages_without_text",
    "embedding_model",
    "interruptions",
    "lease_token",
    "lease_expires_at",
    "finished_at",
)

# (table, role) -> privileges on the whole table.
TABLE_GRANTS = {
    ("documents", API_ROLE): {"SELECT"},
    ("document_files", API_ROLE): {"SELECT"},
    ("chunks", API_ROLE): {"SELECT"},
    ("documents", WORKER_ROLE): {"SELECT"},
    ("document_files", WORKER_ROLE): {"SELECT"},
    ("chunks", WORKER_ROLE): {"INSERT"},
    **{
        (table, OPERATOR_ROLE): {"SELECT", "INSERT", "UPDATE"}
        for table in ("tenants", "users", "access_tokens")
    },
}

# (table, column, role) -> privileges on that column only.
COLUMN_GRANTS = {
    **{("documents", column, API_ROLE): {"INSERT"} for column in API_INSERT_DOCUMENT},
    ("documents", "deleted_at", API_ROLE): {"UPDATE"},
    **{
        ("document_files", column, API_ROLE): {"INSERT"}
        for column in ("document_id", "tenant_id", "content")
    },
    **{("documents", column, WORKER_ROLE): {"UPDATE"} for column in WORKER_UPDATE_DOCUMENT},
}

FUNCTION_GRANTS = {
    "current_tenant_id()": {API_ROLE, WORKER_ROLE},
    "authenticate(bytea)": {API_ROLE},
    "check_sources(uuid[])": {API_ROLE},
    "index_status(text)": {API_ROLE, OPERATOR_ROLE},
    "claim_document(integer,interval)": {WORKER_ROLE},
    "recover_expired_leases()": {WORKER_ROLE},
    "purge_deleted_documents(integer)": {WORKER_ROLE},
    "requeue_outdated_documents(text,integer)": {OPERATOR_ROLE},
}

# A call of each function, with harmless arguments.
FUNCTION_CALLS = {
    "current_tenant_id()": "SELECT current_tenant_id()",
    "authenticate(bytea)": "SELECT * FROM authenticate(sha256('unknown'))",
    "check_sources(uuid[])": "SELECT * FROM check_sources(ARRAY[]::uuid[])",
    "index_status(text)": "SELECT * FROM index_status('model-a')",
    "claim_document(integer,interval)": "SELECT * FROM claim_document(0, interval '1 minute')",
    "recover_expired_leases()": "SELECT * FROM recover_expired_leases()",
    "purge_deleted_documents(integer)": "SELECT purge_deleted_documents(0)",
    "requeue_outdated_documents(text,integer)": "SELECT requeue_outdated_documents('m', 0)",
}

# Every entry of every access control list in the schema, except those of the owner for
# itself, which are implicit. Objects of extensions (pgvector) are left out.
ACL_ENTRIES = """
WITH entries AS (
    SELECT 'table ' || c.relname AS object, a.grantee, a.privilege_type
    FROM pg_class c, aclexplode(c.relacl) a
    WHERE c.relnamespace = 'public'::regnamespace
      AND NOT EXISTS (SELECT FROM pg_depend e WHERE e.classid = 'pg_class'::regclass
                      AND e.objid = c.oid AND e.deptype = 'e')
    UNION ALL
    SELECT 'column ' || c.relname || '.' || t.attname, a.grantee, a.privilege_type
    FROM pg_attribute t JOIN pg_class c ON c.oid = t.attrelid, aclexplode(t.attacl) a
    WHERE c.relnamespace = 'public'::regnamespace
    UNION ALL
    SELECT 'function ' || p.oid::regprocedure::text, a.grantee, a.privilege_type
    FROM pg_proc p, aclexplode(p.proacl) a
    WHERE p.pronamespace = 'public'::regnamespace
      AND NOT EXISTS (SELECT FROM pg_depend e WHERE e.classid = 'pg_proc'::regclass
                      AND e.objid = p.oid AND e.deptype = 'e')
    UNION ALL
    SELECT 'schema public', a.grantee, a.privilege_type
    FROM pg_namespace n, aclexplode(n.nspacl) a WHERE n.nspname = 'public'
)
SELECT object, CASE grantee WHEN 0 THEN 'PUBLIC' ELSE pg_get_userbyid(grantee) END,
       privilege_type
FROM entries
WHERE grantee <> 'ekp_owner'::regrole OR object = 'schema public'
"""


def _expected_acl() -> set[tuple[str, str, str]]:
    expected = {
        (f"table {table}", role, privilege)
        for (table, role), privileges in TABLE_GRANTS.items()
        for privilege in privileges
    }
    expected |= {
        (f"column {table}.{column}", role, privilege)
        for (table, column, role), privileges in COLUMN_GRANTS.items()
        for privilege in privileges
    }
    expected |= {
        (f"function {signature}", role, "EXECUTE")
        for signature, roles in FUNCTION_GRANTS.items()
        for role in roles
    }
    # The schema: usage for every role, CREATE for the owner only (db/init/10-roles.sh).
    # PUBLIC keeps PostgreSQL's default USAGE; it gives access to no object by itself.
    expected |= {("schema public", role, "USAGE") for role in (PUBLIC, *APPLICATION_ROLES)}
    expected |= {("schema public", OWNER_ROLE, "USAGE"), ("schema public", OWNER_ROLE, "CREATE")}
    # The schema's own owner, PostgreSQL's pg_database_owner: the owner of the database,
    # which is the superuser (test_databases_belong_to_no_service_role).
    expected |= {("schema public", "pg_database_owner", p) for p in ("USAGE", "CREATE")}
    return expected


def _expected_table_privilege(role: str, table: str, privilege: str) -> bool:
    return privilege in TABLE_GRANTS.get((table, role), set())


def _expected_column_privilege(role: str, table: str, column: str, privilege: str) -> bool:
    return _expected_table_privilege(role, table, privilege) or privilege in COLUMN_GRANTS.get(
        (table, column, role), set()
    )


@pytest.fixture
def engines(use_test_database: str, database: Engine) -> Iterator[dict[str, Engine]]:
    engines = {role: role_engine(role, use_test_database) for role in APPLICATION_ROLES}
    yield engines
    for engine in engines.values():
        engine.dispose()


def test_access_control_lists_hold_exactly_the_approved_grants(database: Engine) -> None:
    with database.connect() as connection:
        rows = connection.execute(text(ACL_ENTRIES)).all()
        # A function with no list at all (NULL) would be callable by PUBLIC.
        unset = connection.execute(
            text(
                "SELECT count(*) FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace "
                "AND p.proowner = 'ekp_owner'::regrole AND p.proacl IS NULL"
            )
        ).scalar()

    assert {tuple(row) for row in rows} == _expected_acl()
    assert unset == 0


def test_new_functions_of_the_owner_are_not_executable_by_public(database: Engine) -> None:
    with database.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT pg_get_userbyid(defaclrole), defaclnamespace, defaclobjtype, "
                "defaclacl::text[] FROM pg_default_acl"
            )
        ).all()

    # Only the owner's own EXECUTE is left; PUBLIC's is revoked for all schemas.
    assert [tuple(row) for row in rows] == [(OWNER_ROLE, 0, "f", ["ekp_owner=X/ekp_owner"])]


@pytest.mark.parametrize("role", [*APPLICATION_ROLES, "public"])
def test_effective_table_and_column_privileges(database: Engine, role: str) -> None:
    # has_*_privilege also counts privileges a role gets through membership or PUBLIC.
    with database.connect() as connection:
        for table, privilege in itertools.product(TABLES, TABLE_PRIVILEGES):
            granted = connection.execute(
                text("SELECT has_table_privilege(:role, :table, :privilege)"),
                {"role": role, "table": table, "privilege": privilege},
            ).scalar()
            expected = _expected_table_privilege(role, table, privilege)
            assert granted is expected, (role, table, privilege)
        columns = connection.execute(
            text(
                "SELECT c.relname, a.attname FROM pg_attribute a JOIN pg_class c "
                "ON c.oid = a.attrelid WHERE c.relname = ANY (:tables) AND a.attnum > 0 "
                "AND c.relnamespace = 'public'::regnamespace AND NOT a.attisdropped"
            ),
            {"tables": list(TABLES)},
        ).all()
        for (table, column), privilege in itertools.product(columns, COLUMN_PRIVILEGES):
            granted = connection.execute(
                text("SELECT has_column_privilege(:role, :table, :column, :privilege)"),
                {"role": role, "table": table, "column": column, "privilege": privilege},
            ).scalar()
            expected = _expected_column_privilege(role, table, column, privilege)
            assert granted is expected, (role, table, column, privilege)
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            granted = connection.execute(
                text("SELECT has_table_privilege(:role, 'alembic_version', :privilege)"),
                {"role": role, "privilege": privilege},
            ).scalar()
            assert granted is False, ("alembic_version", privilege)


@pytest.mark.parametrize("role", [*APPLICATION_ROLES, "public"])
def test_effective_function_privileges(database: Engine, role: str) -> None:
    with database.connect() as connection:
        for signature, roles in FUNCTION_GRANTS.items():
            granted = connection.execute(
                text("SELECT has_function_privilege(:role, :function, 'EXECUTE')"),
                {"role": role, "function": signature},
            ).scalar()
            assert granted is (role in roles), (role, signature)


@pytest.mark.parametrize("role", [OWNER_ROLE, *APPLICATION_ROLES])
def test_no_role_can_create_schemas(database: Engine, role: str) -> None:
    with database.connect() as connection:
        create = connection.execute(
            text("SELECT has_database_privilege(:role, current_database(), 'CREATE')"),
            {"role": role},
        ).scalar()
    assert create is False


@pytest.mark.parametrize("role", APPLICATION_ROLES)
def test_application_roles_cannot_create_objects(use_test_database: str, role: str) -> None:
    engine = role_engine(role, use_test_database)
    try:
        refused(engine, "CREATE TABLE public.not_allowed (id int)")
        refused(
            engine, "CREATE FUNCTION public.not_allowed() RETURNS int LANGUAGE sql AS 'SELECT 1'"
        )
        refused(engine, "CREATE SCHEMA not_allowed")
    finally:
        engine.dispose()


@pytest.mark.parametrize("role", APPLICATION_ROLES)
def test_application_roles_cannot_change_the_protection(
    engines: dict[str, Engine], role: str
) -> None:
    engine = engines[role]
    for statement in (
        "ALTER TABLE documents DISABLE ROW LEVEL SECURITY",
        "ALTER TABLE users DISABLE ROW LEVEL SECURITY",
        "DROP POLICY tenant_rows ON documents",
        "CREATE POLICY everything ON documents USING (true)",
        "ALTER FUNCTION authenticate(bytea) SECURITY INVOKER",
        "ALTER FUNCTION current_tenant_id() OWNER TO CURRENT_USER",
        "SET ROLE ekp_owner",
    ):
        refused(engine, statement)


@pytest.mark.parametrize("role", APPLICATION_ROLES)
def test_application_roles_cannot_pass_privileges_on(
    engines: dict[str, Engine], database: Engine, role: str
) -> None:
    # Without the grant option, PostgreSQL only warns (or refuses, for a role with no
    # privilege at all): either way nothing is granted.
    for statement in (
        "GRANT SELECT ON documents, users, chunks TO PUBLIC",
        "GRANT EXECUTE ON FUNCTION index_status(text) TO PUBLIC",
    ):
        try:
            run(engines[role], statement)
        except sqlalchemy.exc.ProgrammingError as error:
            assert isinstance(error.orig, psycopg.errors.InsufficientPrivilege)
    with database.connect() as connection:
        rows = connection.execute(text(ACL_ENTRIES)).all()
    assert {tuple(row) for row in rows} == _expected_acl()


@pytest.mark.parametrize(
    ("role", "table"),
    [
        (API_ROLE, "tenants"),
        (API_ROLE, "users"),
        (API_ROLE, "access_tokens"),
        (WORKER_ROLE, "tenants"),
        (WORKER_ROLE, "users"),
        (WORKER_ROLE, "access_tokens"),
        (WORKER_ROLE, "chunks"),
        (OPERATOR_ROLE, "documents"),
        (OPERATOR_ROLE, "document_files"),
        (OPERATOR_ROLE, "chunks"),
    ],
)
def test_reads_outside_the_role_are_refused(
    engines: dict[str, Engine], role: str, table: str
) -> None:
    # Refused even with a tenant set: privileges come before policies.
    message = refused(engines[role], f"SELECT * FROM {table}", tenant=uuid.uuid4())  # noqa: S608
    assert "permission denied for table" in message


def test_api_cannot_set_processing_columns(engines: dict[str, Engine], database: Engine) -> None:
    with database.begin() as connection:
        tenant = factories.tenant(connection)
        user = factories.user(connection, tenant)
        document = factories.document(connection, tenant, user)
    api = engines[API_ROLE]
    values = {"tenant": tenant, "user": user, "hash": factories.digest("ready")}

    # A new document always starts as queued; only the worker can make it ready.
    for column, value in (
        ("status", "'ready'"),
        ("embedding_model", "'model-a'"),
        ("lease_token", "gen_random_uuid()"),
        ("deleted_at", "now()"),
        ("id", "gen_random_uuid()"),
        ("created_at", "now()"),
    ):
        refused(
            api,
            "INSERT INTO documents (tenant_id, uploaded_by, name, format, size_bytes, "  # noqa: S608
            f"content_hash, {column}) VALUES (:tenant, :user, 'a.txt', 'txt', 1, :hash, {value})",
            values,
            tenant=tenant,
        )
    for assignment in (
        "status = 'ready'",
        "embedding_model = 'model-a'",
        "tenant_id = tenant_id",
        "processing_deadline = now()",
        "content_hash = content_hash",
    ):
        refused(
            api,
            f"UPDATE documents SET {assignment} WHERE id = :id",  # noqa: S608
            {"id": document},
            tenant=tenant,
        )
    refused(api, "DELETE FROM documents WHERE id = :id", {"id": document}, tenant=tenant)
    refused(api, "UPDATE document_files SET content = 'x'", tenant=tenant)
    refused(api, "DELETE FROM document_files", tenant=tenant)
    refused(
        api,
        "INSERT INTO chunks (document_id, tenant_id, ordinal, content, line_start, line_end, "
        "embedding) VALUES (:id, :tenant, 0, 'x', 1, 1, CAST(:embedding AS vector))",
        {"id": document, "tenant": tenant, "embedding": factories.vector()},
        tenant=tenant,
    )
    refused(api, "TRUNCATE documents")


def test_worker_cannot_change_what_it_does_not_process(
    engines: dict[str, Engine], database: Engine
) -> None:
    with database.begin() as connection:
        tenant = factories.tenant(connection)
        user = factories.user(connection, tenant)
        document = factories.processing_document(connection, tenant, user)
    worker = engines[WORKER_ROLE]

    for assignment in (
        "processing_deadline = processing_deadline + interval '1 hour'",
        "deleted_at = NULL",
        "tenant_id = tenant_id",
        "uploaded_by = uploaded_by",
        "name = 'renamed'",
        "content_hash = content_hash",
        "created_at = now()",
    ):
        refused(
            worker,
            f"UPDATE documents SET {assignment} WHERE id = :id",  # noqa: S608
            {"id": document},
            tenant=tenant,
        )
    refused(worker, "DELETE FROM documents WHERE id = :id", {"id": document}, tenant=tenant)
    refused(
        worker,
        "INSERT INTO documents (tenant_id, uploaded_by, name, format, size_bytes, content_hash) "
        "VALUES (:tenant, :user, 'a.txt', 'txt', 1, :hash)",
        {"tenant": tenant, "user": user, "hash": factories.digest("worker")},
        tenant=tenant,
    )
    refused(
        worker,
        "INSERT INTO document_files VALUES (:id, :tenant, 'x')",
        {"id": document, "tenant": tenant},
        tenant=tenant,
    )
    refused(worker, "DELETE FROM chunks", tenant=tenant)
    refused(worker, "UPDATE chunks SET content = 'x'", tenant=tenant)


def test_operator_cannot_delete_or_reach_content(engines: dict[str, Engine]) -> None:
    operator = engines[OPERATOR_ROLE]

    for table in ("tenants", "users", "access_tokens"):
        refused(operator, f"DELETE FROM {table}")  # noqa: S608
        refused(operator, f"TRUNCATE {table}")
    refused(operator, "UPDATE documents SET deleted_at = now()")
    refused(operator, "SELECT current_tenant_id()")


@pytest.mark.parametrize(("signature", "call"), list(FUNCTION_CALLS.items()))
def test_functions_refuse_every_role_but_their_own(
    engines: dict[str, Engine], signature: str, call: str
) -> None:
    allowed = FUNCTION_GRANTS[signature]
    for role in APPLICATION_ROLES:
        engine = engines[role]
        if role in allowed:
            # The call is permitted. check_sources needs a tenant to run at all.
            run(engine, call, tenant=uuid.uuid4())
        else:
            message = refused(engine, call, tenant=uuid.uuid4())
            assert "permission denied for function" in message


def test_owner_is_the_only_role_that_bypasses_row_level_security(
    engines: dict[str, Engine], database: Engine
) -> None:
    with database.begin() as connection:
        tenant = factories.tenant(connection)
        factories.document(connection, tenant, factories.user(connection, tenant))

    for role in (API_ROLE, WORKER_ROLE):
        assert run(engines[role], "SELECT count(*) FROM documents")[0][0] == 0
    with database.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM documents")).scalar() == 1


def test_role_limits(engines: dict[str, Engine]) -> None:
    names = (
        "statement_timeout",
        "lock_timeout",
        "idle_in_transaction_session_timeout",
        "transaction_timeout",
    )
    found = {}
    for role in APPLICATION_ROLES:
        with engines[role].connect() as connection:
            found[role] = {
                name: connection.execute(text(f"SHOW {name}")).scalar() for name in names
            }

    assert found == {
        API_ROLE: {
            "statement_timeout": "10s",
            "lock_timeout": "5s",
            "idle_in_transaction_session_timeout": "15s",
            "transaction_timeout": "0",
        },
        # transaction_timeout ends a publishing transaction even if the worker is frozen.
        WORKER_ROLE: {
            "statement_timeout": "0",
            "lock_timeout": "5s",
            "idle_in_transaction_session_timeout": "15s",
            "transaction_timeout": "1min",
        },
        OPERATOR_ROLE: {
            "statement_timeout": "0",
            "lock_timeout": "0",
            "idle_in_transaction_session_timeout": "0",
            "transaction_timeout": "0",
        },
    }


def test_privilege_errors_are_the_expected_kind() -> None:
    # The checks above compare against this class; make sure it is the SQLSTATE 42501 one.
    assert psycopg.errors.InsufficientPrivilege.sqlstate == "42501"
