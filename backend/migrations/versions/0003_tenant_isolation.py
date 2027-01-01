"""Tenant isolation: the tenant context, Row-Level Security and table privileges.

docs/data-model.md, "Tenant context" and "Policies and privileges". Policies and
privileges are created in one transaction: no application role ever holds a privilege on
a table without Row-Level Security.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-30
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("tenants", "users", "access_tokens", "documents", "document_files", "chunks")

ISOLATION = """
CREATE FUNCTION current_tenant_id() RETURNS uuid
LANGUAGE sql STABLE
AS $$ SELECT nullif(current_setting('app.tenant_id', true), '')::uuid $$;

ALTER TABLE tenants        ENABLE ROW LEVEL SECURITY;
ALTER TABLE users          ENABLE ROW LEVEL SECURITY;
ALTER TABLE access_tokens  ENABLE ROW LEVEL SECURITY;
ALTER TABLE documents      ENABLE ROW LEVEL SECURITY;
ALTER TABLE document_files ENABLE ROW LEVEL SECURITY;
ALTER TABLE chunks         ENABLE ROW LEVEL SECURITY;

CREATE POLICY tenant_rows ON documents TO ekp_api, ekp_worker
    USING (tenant_id = (SELECT current_tenant_id()))
    WITH CHECK (tenant_id = (SELECT current_tenant_id()));
CREATE POLICY tenant_rows ON document_files TO ekp_api, ekp_worker
    USING (tenant_id = (SELECT current_tenant_id()))
    WITH CHECK (tenant_id = (SELECT current_tenant_id()));
CREATE POLICY tenant_rows ON chunks TO ekp_api, ekp_worker
    USING (tenant_id = (SELECT current_tenant_id()))
    WITH CHECK (tenant_id = (SELECT current_tenant_id()));

CREATE POLICY operator_rows ON tenants       TO ekp_operator USING (true) WITH CHECK (true);
CREATE POLICY operator_rows ON users         TO ekp_operator USING (true) WITH CHECK (true);
CREATE POLICY operator_rows ON access_tokens TO ekp_operator USING (true) WITH CHECK (true);

-- Not in docs/data-model.md: the default privileges of 0002 already keep PUBLIC from
-- calling the function. Revoking again does not depend on them.
REVOKE ALL ON FUNCTION current_tenant_id() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION current_tenant_id() TO ekp_api, ekp_worker;

GRANT SELECT ON documents, document_files TO ekp_api;
GRANT INSERT (tenant_id, uploaded_by, name, format, size_bytes, content_hash) ON documents TO ekp_api;
GRANT INSERT (document_id, tenant_id, content) ON document_files TO ekp_api;
GRANT UPDATE (deleted_at) ON documents TO ekp_api;
GRANT SELECT ON chunks TO ekp_api;

GRANT SELECT ON documents, document_files TO ekp_worker;
GRANT UPDATE (status, failure_code, pages_without_text, embedding_model, interruptions,
              lease_token, lease_expires_at, finished_at) ON documents TO ekp_worker;
GRANT INSERT ON chunks TO ekp_worker;

GRANT SELECT, INSERT, UPDATE ON tenants, users, access_tokens TO ekp_operator;
"""


def upgrade() -> None:
    op.execute(ISOLATION)


def downgrade() -> None:
    tables = ", ".join(TABLES)
    # Revoking a table privilege also revokes the column privileges of the same kind.
    op.execute(
        f"""
        REVOKE ALL ON {tables} FROM ekp_api, ekp_worker, ekp_operator;
        DROP POLICY tenant_rows ON documents;
        DROP POLICY tenant_rows ON document_files;
        DROP POLICY tenant_rows ON chunks;
        DROP POLICY operator_rows ON tenants;
        DROP POLICY operator_rows ON users;
        DROP POLICY operator_rows ON access_tokens;
        """
    )
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    op.execute("DROP FUNCTION current_tenant_id()")
