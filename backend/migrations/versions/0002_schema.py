"""Schema: the six tables, their constraints and indexes (docs/data-model.md, Schema).

The tables get no privileges and no Row-Level Security here. Both come together in 0003,
so no application role can reach a table before its policies exist.

The SQL is that of docs/data-model.md. The only difference is that CHECK constraints are
named, so that errors and tests can refer to them.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-30
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The policies and privileges of the next revisions name these roles, and only the owner
# role may own the schema. db/init/10-roles.sh creates them.
CHECK_ROLES = """
DO $check$
DECLARE
    v_missing text;
BEGIN
    IF current_user <> 'ekp_owner' THEN
        RAISE EXCEPTION 'Migrations must run as ekp_owner, not as %', current_user;
    END IF;
    SELECT string_agg(r.name, ', ' ORDER BY r.name) INTO v_missing
    FROM unnest(ARRAY['ekp_api', 'ekp_worker', 'ekp_operator']) AS r (name)
    WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = r.name);
    IF v_missing IS NOT NULL THEN
        RAISE EXCEPTION 'Database roles are missing: %', v_missing
            USING HINT = 'Run db/init/10-roles.sh as the database superuser first.';
    END IF;
END
$check$
"""

SCHEMA = """
-- New functions must not be callable by everyone.
ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

CREATE TABLE tenants (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name       text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE users (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id   uuid NOT NULL REFERENCES tenants (id),
    name        text NOT NULL,
    role        text NOT NULL
                CONSTRAINT users_role_check CHECK (role IN ('viewer', 'contributor', 'admin')),
    created_at  timestamptz NOT NULL DEFAULT now(),
    disabled_at timestamptz,
    UNIQUE (tenant_id, name),
    UNIQUE (id, tenant_id)
);

CREATE TABLE access_tokens (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id    uuid NOT NULL,
    tenant_id  uuid NOT NULL,
    token_hash bytea NOT NULL UNIQUE
               CONSTRAINT access_tokens_token_hash_check CHECK (octet_length(token_hash) = 32),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    FOREIGN KEY (user_id, tenant_id) REFERENCES users (id, tenant_id)
);

CREATE TABLE documents (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id             uuid NOT NULL REFERENCES tenants (id),
    uploaded_by           uuid NOT NULL,
    name                  text NOT NULL
                          CONSTRAINT documents_name_check
                          CHECK (char_length(name) BETWEEN 1 AND 255),
    format                text NOT NULL
                          CONSTRAINT documents_format_check CHECK (format IN ('pdf', 'txt')),
    size_bytes            integer NOT NULL
                          CONSTRAINT documents_size_bytes_check
                          CHECK (size_bytes BETWEEN 1 AND 20000000),
    content_hash          bytea NOT NULL
                          CONSTRAINT documents_content_hash_check
                          CHECK (octet_length(content_hash) = 32),
    status                text NOT NULL DEFAULT 'queued'
                          CONSTRAINT documents_status_check
                          CHECK (status IN ('queued', 'processing', 'ready', 'failed')),
    failure_code          text,
    pages_without_text    integer[] NOT NULL DEFAULT '{}',
    embedding_model       text,
    interruptions         smallint NOT NULL DEFAULT 0
                          CONSTRAINT documents_interruptions_check
                          CHECK (interruptions BETWEEN 0 AND 3),
    lease_token           uuid,
    lease_expires_at      timestamptz,
    processing_deadline   timestamptz,
    created_at            timestamptz NOT NULL DEFAULT now(),
    finished_at           timestamptz,
    deleted_at            timestamptz,

    UNIQUE (id, tenant_id),
    FOREIGN KEY (uploaded_by, tenant_id) REFERENCES users (id, tenant_id),
    CONSTRAINT documents_lease_status_check
        CHECK ((status = 'processing') = (lease_token IS NOT NULL)),
    CONSTRAINT documents_lease_expiry_check
        CHECK ((lease_token IS NULL) = (lease_expires_at IS NULL)),
    -- A lease never outlives the processing deadline.
    CONSTRAINT documents_processing_deadline_check
        CHECK (status <> 'processing' OR processing_deadline IS NOT NULL),
    CONSTRAINT documents_lease_deadline_check
        CHECK (lease_expires_at <= processing_deadline),
    CONSTRAINT documents_failure_code_check
        CHECK ((status = 'failed') = (failure_code IS NOT NULL)),
    CONSTRAINT documents_embedding_model_check
        CHECK ((status = 'ready') = (embedding_model IS NOT NULL))
);

CREATE TABLE document_files (
    document_id uuid PRIMARY KEY,
    tenant_id   uuid NOT NULL,
    content     bytea NOT NULL,
    FOREIGN KEY (document_id, tenant_id)
        REFERENCES documents (id, tenant_id) ON DELETE CASCADE
);
ALTER TABLE document_files ALTER COLUMN content SET STORAGE EXTERNAL;

CREATE TABLE chunks (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    document_id uuid NOT NULL,
    tenant_id   uuid NOT NULL,
    ordinal     integer NOT NULL CONSTRAINT chunks_ordinal_check CHECK (ordinal >= 0),
    content     text NOT NULL CONSTRAINT chunks_content_check CHECK (content <> ''),
    page_start  integer,
    page_end    integer,
    line_start  integer,
    line_end    integer,
    embedding   vector(384) NOT NULL,

    UNIQUE (document_id, ordinal),
    FOREIGN KEY (document_id, tenant_id)
        REFERENCES documents (id, tenant_id) ON DELETE CASCADE,
    -- Exactly one kind of location: pages for PDF, lines for TXT.
    CONSTRAINT chunks_location_check CHECK (
        (page_start IS NOT NULL AND page_end IS NOT NULL
            AND line_start IS NULL AND line_end IS NULL
            AND page_start >= 1 AND page_end >= page_start)
        OR
        (line_start IS NOT NULL AND line_end IS NOT NULL
            AND page_start IS NULL AND page_end IS NULL
            AND line_start >= 1 AND line_end >= line_start)
    )
);
ALTER TABLE chunks ALTER COLUMN embedding SET STORAGE PLAIN;

-- One active document per tenant and content (FR-32, FR-33).
CREATE UNIQUE INDEX documents_active_content_uq
    ON documents (tenant_id, content_hash)
    WHERE deleted_at IS NULL AND status <> 'failed';

-- Document list, newest first.
CREATE INDEX documents_list_idx
    ON documents (tenant_id, created_at DESC, id DESC)
    WHERE deleted_at IS NULL;

-- Queue order, queue limit, lease recovery and cleanup.
CREATE INDEX documents_queue_idx
    ON documents (created_at)
    WHERE status = 'queued' AND deleted_at IS NULL;
CREATE INDEX documents_unfinished_idx
    ON documents (tenant_id)
    WHERE status IN ('queued', 'processing') AND deleted_at IS NULL;
CREATE INDEX documents_lease_idx
    ON documents (lease_expires_at)
    WHERE status = 'processing';
CREATE INDEX documents_deleted_idx
    ON documents (deleted_at)
    WHERE deleted_at IS NOT NULL;

-- Tenant filter for exact vector search.
CREATE INDEX chunks_tenant_idx ON chunks (tenant_id);
"""


def upgrade() -> None:
    op.execute(CHECK_ROLES)
    op.execute(SCHEMA)


def downgrade() -> None:
    # Destroys all tenant data. Only the integration tests run it, on the test database.
    op.execute(
        """
        DROP TABLE chunks, document_files, documents, access_tokens, users, tenants;
        -- Back to PostgreSQL's default, which removes the entry from pg_default_acl.
        ALTER DEFAULT PRIVILEGES GRANT EXECUTE ON FUNCTIONS TO PUBLIC;
        """
    )
