# MVP Data Model

**Status:** Approved in [#6](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/6). In `main`, only the roles `ekp_owner` and `ekp_api`, the `vector` extension and an empty baseline migration exist ([#11](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/11)). The branch of [#13](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues/13) implements the roles, schema, policies, privileges and functions below in migrations `0002` to `0004`, and `tenant_transaction()`; it is not merged yet. The key queries run in its tests; the application code that sends them comes with the API and the worker.
**Tracking issue:** [#2 Design initial architecture and data model](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues/2)

This document defines the PostgreSQL schema, the database roles and the queries that the [architecture](architecture.md) depends on. FR, NFR and AC numbers refer to the [requirements](requirements.md). The SQL is the design reference; later tasks turn it into Alembic migrations. The first migration is an empty baseline; the tables below are added by later revisions. The design targets PostgreSQL 17 with pgvector 0.8.7, the agreed versions.

## Entities

```mermaid
erDiagram
    tenants ||--o{ users : has
    tenants ||--o{ documents : owns
    users ||--o{ access_tokens : uses
    users ||--o{ documents : uploads
    documents ||--|| document_files : stores
    documents ||--o{ chunks : "is split into"

    tenants {
        uuid id PK
        text name UK
    }
    users {
        uuid id PK
        uuid tenant_id FK
        text name
        text role
        timestamptz disabled_at
    }
    access_tokens {
        uuid id PK
        uuid user_id FK
        uuid tenant_id FK
        bytea token_hash UK
        timestamptz expires_at
        timestamptz revoked_at
    }
    documents {
        uuid id PK
        uuid tenant_id FK
        uuid uploaded_by FK
        text name
        bytea content_hash
        text status
        uuid lease_token
        timestamptz lease_expires_at
        timestamptz deleted_at
    }
    document_files {
        uuid document_id PK
        uuid tenant_id FK
        bytea content
    }
    chunks {
        uuid id PK
        uuid document_id FK
        uuid tenant_id FK
        int ordinal
        text content
        vector embedding
    }
```

| Table | Contents |
| --- | --- |
| `tenants` | One row per organization |
| `users` | Users with exactly one tenant and one role |
| `access_tokens` | Hashes of issued tokens. A user can have several, which allows replacement without downtime |
| `documents` | Document details, processing status, lease and deletion marker. Also serves as the task queue |
| `document_files` | Original file content, kept apart so that listing documents never reads it |
| `chunks` | Text, location and vector of each chunk |

Questions, answers and search queries are not stored (FR-18).

## Database roles

Each process connects with its own PostgreSQL role and password. No application role is a superuser, owns a table or can bypass Row-Level Security (RLS).

| Role | Used by | Can do |
| --- | --- | --- |
| `ekp_owner` | Migration job only, never a running service | Owns tables and functions |
| `ekp_api` | API | Reads documents, files and chunks of one tenant. Adds documents and files, and marks documents as deleted |
| `ekp_worker` | Worker | Reads documents and files of one tenant, updates processing fields and adds chunks |
| `ekp_operator` | Operator script | Manages tenants, users and tokens. Starts re-indexing. Cannot read documents, files or chunks |

The operator role cannot read content directly, but it can issue a token for any tenant's user. The operator therefore remains a trusted person.

```sql
-- Run once by the database superuser. Passwords are set from the environment.
CREATE ROLE ekp_owner    LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
CREATE ROLE ekp_api      LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
CREATE ROLE ekp_worker   LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
CREATE ROLE ekp_operator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;

CREATE EXTENSION IF NOT EXISTS vector;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO ekp_api, ekp_worker, ekp_operator;
GRANT USAGE, CREATE ON SCHEMA public TO ekp_owner;

-- Limits that apply even if the application has a fault.
ALTER ROLE ekp_api    SET statement_timeout = '10s';
ALTER ROLE ekp_api    SET lock_timeout = '5s';
ALTER ROLE ekp_api    SET idle_in_transaction_session_timeout = '15s';
ALTER ROLE ekp_worker SET lock_timeout = '5s';
ALTER ROLE ekp_worker SET idle_in_transaction_session_timeout = '15s';
```

The worker role also gets `transaction_timeout = '60s'`, a setting that exists from PostgreSQL 17. It ends a publishing transaction even if the worker is frozen.

This setup runs as the account that the database image creates from `POSTGRES_USER`. That account is a superuser and bypasses RLS, so no service may use it once the roles exist. It is also the only account that can run `CREATE EXTENSION vector`, because pgvector 0.8.7 is not marked as a trusted extension. The extension is therefore created here and not by the `ekp_owner` migrations. `db/init/10-roles.sh` runs this setup for all four roles; it accepts no other role names, because the migrations grant privileges to these.

## Schema

All statements from here on are run by `ekp_owner`.

```sql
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
    role        text NOT NULL CHECK (role IN ('viewer', 'contributor', 'admin')),
    created_at  timestamptz NOT NULL DEFAULT now(),
    disabled_at timestamptz,
    UNIQUE (tenant_id, name),
    UNIQUE (id, tenant_id)
);

CREATE TABLE access_tokens (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id    uuid NOT NULL,
    tenant_id  uuid NOT NULL,
    token_hash bytea NOT NULL UNIQUE CHECK (octet_length(token_hash) = 32),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    FOREIGN KEY (user_id, tenant_id) REFERENCES users (id, tenant_id)
);

CREATE TABLE documents (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id             uuid NOT NULL REFERENCES tenants (id),
    uploaded_by           uuid NOT NULL,
    name                  text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 255),
    format                text NOT NULL CHECK (format IN ('pdf', 'txt')),
    size_bytes            integer NOT NULL CHECK (size_bytes BETWEEN 1 AND 20000000),
    content_hash          bytea NOT NULL CHECK (octet_length(content_hash) = 32),
    status                text NOT NULL DEFAULT 'queued'
                          CHECK (status IN ('queued', 'processing', 'ready', 'failed')),
    failure_code          text,
    pages_without_text    integer[] NOT NULL DEFAULT '{}',
    embedding_model       text,
    interruptions         smallint NOT NULL DEFAULT 0 CHECK (interruptions BETWEEN 0 AND 3),
    lease_token           uuid,
    lease_expires_at      timestamptz,
    processing_deadline   timestamptz,
    created_at            timestamptz NOT NULL DEFAULT now(),
    finished_at           timestamptz,
    deleted_at            timestamptz,

    UNIQUE (id, tenant_id),
    FOREIGN KEY (uploaded_by, tenant_id) REFERENCES users (id, tenant_id),
    CHECK ((status = 'processing') = (lease_token IS NOT NULL)),
    CHECK ((lease_token IS NULL) = (lease_expires_at IS NULL)),
    -- A lease never outlives the processing deadline.
    CHECK (status <> 'processing' OR processing_deadline IS NOT NULL),
    CHECK (lease_expires_at <= processing_deadline),
    CHECK ((status = 'failed') = (failure_code IS NOT NULL)),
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
    ordinal     integer NOT NULL CHECK (ordinal >= 0),
    content     text NOT NULL CHECK (content <> ''),
    page_start  integer,
    page_end    integer,
    line_start  integer,
    line_end    integer,
    embedding   vector(384) NOT NULL,

    UNIQUE (document_id, ordinal),
    FOREIGN KEY (document_id, tenant_id)
        REFERENCES documents (id, tenant_id) ON DELETE CASCADE,
    -- Exactly one kind of location: pages for PDF, lines for TXT.
    CHECK (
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
```

### Notes on the schema

- **No vector index.** Search is exact, for the reasons in [architecture decision D6](architecture.md#d6-exact-vector-search).
- **Vector storage.** `PLAIN` keeps vectors inside the main table rows, as pgvector recommends for scan speed. Long chunk text is moved out of the row instead.
- **File storage.** `EXTERNAL` skips compression, because PDF files are already compressed.
- **Vector size.** `vector(384)` matches the chosen embedding model. A model with another size needs a migration.
- **Limits in constraints.** The file size limit is repeated in the schema as a safeguard. Raising it needs a migration as well as a setting.
- **Failure codes** are listed in [api.md](api.md#document-failure-codes). They have no `CHECK`, so adding a code needs no migration.
- **In the migrations,** each `CHECK` has a name ending in `_check`, such as `documents_lease_deadline_check`, so that errors and tests can refer to it. The functions also get an explicit `REVOKE ALL ... FROM PUBLIC`, which does not rely on the default privileges above. Apart from that, the SQL of the migrations is the SQL of this document.

## Tenant isolation

Four layers protect tenant data. Each one still works if the one before it fails.

1. **Identity.** The tenant ID comes from the access token lookup, never from the request (FR-2).
2. **Query filter.** Every query on tenant data has an explicit `tenant_id` condition (FR-3).
3. **Row-Level Security.** PostgreSQL itself hides rows of other tenants, even if a query forgets the filter.
4. **Constraints.** Composite foreign keys make it impossible to attach a file or chunk to another tenant's document, or to record an uploader from another tenant.

RLS protects against programming mistakes. It does not stop an attacker who can run arbitrary SQL as `ekp_api`, because such an attacker could also change the tenant setting. Parameterized queries remain essential.

### Tenant context

Every transaction on tenant data begins by naming its tenant:

```sql
SELECT set_config('app.tenant_id', :tenant_id, true);
```

The last argument, `true`, limits the setting to the current transaction. Policies read it through this function:

```sql
CREATE FUNCTION current_tenant_id() RETURNS uuid
LANGUAGE sql STABLE
AS $$ SELECT nullif(current_setting('app.tenant_id', true), '')::uuid $$;
```

Without a tenant, the function returns NULL, so reads find nothing and writes are rejected. `nullif` is needed because PostgreSQL may report the setting as an empty string, not NULL, after the transaction in which it was set.

### Policies and privileges

```sql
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
```

The API can set only the listed columns, so a new document always starts as `queued`, and only the worker can make it `ready`.

A table with RLS and no matching policy shows no rows. The API role also has no privileges on `tenants`, `users` or `access_tokens`, so it cannot list tokens or users at all.

RLS does not apply to the table owner. This is intended: the functions below run with the owner's rights, and only the migration job can log in as the owner.

### Functions that work across tenants

A few operations must see more than one tenant. Each is a fixed function with the owner's rights (`SECURITY DEFINER`), and only the named role may call it. None returns file content, chunk text or document names.

| Function | Caller | Why it crosses tenants |
| --- | --- | --- |
| `authenticate` | API | The tenant is not known until the token is checked |
| `check_sources` | API | Must tell a deleted chunk from another tenant's chunk (FR-38) |
| `index_status` | API, operator | Counts documents indexed with another embedding model |
| `claim_document` | Worker | The queue is shared by all tenants |
| `recover_expired_leases` | Worker | Recovers work of all tenants |
| `purge_deleted_documents` | Worker | Cleans up after all tenants |
| `requeue_outdated_documents` | Operator | Re-indexes all tenants |

After `claim_document` returns a document, the worker sets that document's tenant as its context and is bound by RLS like the API.

```sql
CREATE FUNCTION authenticate(p_token_hash bytea)
RETURNS TABLE (user_id uuid, tenant_id uuid, role text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT u.id, u.tenant_id, u.role
    FROM access_tokens t
    JOIN users u ON u.id = t.user_id
    WHERE t.token_hash = p_token_hash
      AND t.revoked_at IS NULL
      AND t.expires_at > now()
      AND u.disabled_at IS NULL
$$;

-- Returns one row per requested chunk: 'ok', 'unavailable' or 'foreign'.
CREATE FUNCTION check_sources(p_chunk_ids uuid[])
RETURNS TABLE (chunk_id uuid, result text)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    IF current_tenant_id() IS NULL THEN
        RAISE EXCEPTION 'tenant context is not set';
    END IF;
    RETURN QUERY
        SELECT s.id,
               CASE
                   WHEN c.tenant_id <> current_tenant_id() THEN 'foreign'
                   WHEN d.status = 'ready' AND d.deleted_at IS NULL THEN 'ok'
                   ELSE 'unavailable'
               END
        FROM unnest(p_chunk_ids) AS s (id)
        LEFT JOIN chunks c ON c.id = s.id
        LEFT JOIN documents d ON d.id = c.document_id;
END
$$;

CREATE FUNCTION index_status(p_model text)
RETURNS TABLE (outdated bigint, unfinished bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT count(*) FILTER (WHERE d.status = 'ready' AND d.embedding_model <> p_model),
           count(*) FILTER (WHERE d.status IN ('queued', 'processing'))
    FROM documents d
    WHERE d.deleted_at IS NULL
$$;

-- Takes the oldest queued document, unless p_max_active documents are being processed.
CREATE FUNCTION claim_document(p_max_active integer, p_time_limit interval)
RETURNS TABLE (document_id uuid, tenant_id uuid, format text, lease_token uuid)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    v_now timestamptz;
BEGIN
    PERFORM pg_advisory_xact_lock(2, 0);
    v_now := clock_timestamp();  -- read after waiting for the lock
    IF (SELECT count(*) FROM documents d
        WHERE d.status = 'processing'
          AND d.lease_expires_at > v_now) >= p_max_active THEN
        RETURN;
    END IF;
    RETURN QUERY
        UPDATE documents d
        SET status = 'processing',
            lease_token = gen_random_uuid(),
            lease_expires_at = v_now + least(interval '60 seconds', p_time_limit),
            processing_deadline = v_now + p_time_limit
        WHERE d.id = (
            SELECT q.id FROM documents q
            WHERE q.status = 'queued' AND q.deleted_at IS NULL
            ORDER BY q.created_at
            LIMIT 1
            FOR NO KEY UPDATE SKIP LOCKED
        )
        RETURNING d.id, d.tenant_id, d.format, d.lease_token;
END
$$;

-- A lease that reached the processing deadline means that the time limit was used up.
-- Any other expired lease is an interruption.
CREATE FUNCTION recover_expired_leases()
RETURNS TABLE (document_id uuid, tenant_id uuid, new_status text)
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    UPDATE documents d
    SET interruptions = d.interruptions + 1,
        status = CASE WHEN d.lease_expires_at >= d.processing_deadline
                        OR d.interruptions + 1 >= 3 THEN 'failed' ELSE 'queued' END,
        failure_code = CASE WHEN d.lease_expires_at >= d.processing_deadline THEN 'time_limit_exceeded'
                            WHEN d.interruptions + 1 >= 3 THEN 'processing_interrupted' END,
        finished_at = CASE WHEN d.lease_expires_at >= d.processing_deadline
                             OR d.interruptions + 1 >= 3 THEN clock_timestamp() END,
        lease_token = NULL,
        lease_expires_at = NULL
    WHERE d.id IN (
        SELECT e.id FROM documents e
        WHERE e.status = 'processing'
          AND e.lease_expires_at <= clock_timestamp()
          AND e.deleted_at IS NULL
        FOR NO KEY UPDATE SKIP LOCKED
    )
    RETURNING d.id, d.tenant_id, d.status
$$;

-- Removes marked documents. Files and chunks go with them by cascade.
CREATE FUNCTION purge_deleted_documents(p_limit integer)
RETURNS bigint
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    WITH removed AS (
        DELETE FROM documents d
        WHERE d.id IN (
            SELECT e.id FROM documents e
            WHERE e.deleted_at IS NOT NULL
              AND (e.lease_expires_at IS NULL OR e.lease_expires_at <= clock_timestamp())
            ORDER BY e.deleted_at
            LIMIT p_limit
            FOR UPDATE SKIP LOCKED
        )
        RETURNING d.id
    )
    SELECT count(*) FROM removed
$$;

-- Returns outdated documents to the queue, but only into free places.
CREATE FUNCTION requeue_outdated_documents(p_model text, p_queue_limit integer)
RETURNS bigint
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    v_tenant uuid;
    v_free   bigint;
    v_ids    uuid[];
    v_total  bigint := 0;
BEGIN
    FOR v_tenant IN
        SELECT DISTINCT d.tenant_id FROM documents d
        WHERE d.status = 'ready' AND d.deleted_at IS NULL AND d.embedding_model <> p_model
        ORDER BY d.tenant_id
    LOOP
        PERFORM pg_advisory_xact_lock(1, hashtext(v_tenant::text));
        SELECT p_queue_limit - count(*) INTO v_free FROM documents d
        WHERE d.tenant_id = v_tenant
          AND d.status IN ('queued', 'processing') AND d.deleted_at IS NULL;

        SELECT array_agg(p.id) INTO v_ids FROM (
            SELECT d.id FROM documents d
            WHERE d.tenant_id = v_tenant AND d.status = 'ready'
              AND d.deleted_at IS NULL AND d.embedding_model <> p_model
            ORDER BY d.created_at
            LIMIT greatest(v_free, 0)
            FOR NO KEY UPDATE
        ) p;

        DELETE FROM chunks c WHERE c.document_id = ANY (v_ids);
        UPDATE documents d
        SET status = 'queued', embedding_model = NULL, interruptions = 0, finished_at = NULL
        WHERE d.id = ANY (v_ids);
        v_total := v_total + coalesce(cardinality(v_ids), 0);
    END LOOP;
    RETURN v_total;
END
$$;

GRANT EXECUTE ON FUNCTION authenticate(bytea), check_sources(uuid[]) TO ekp_api;
GRANT EXECUTE ON FUNCTION index_status(text) TO ekp_api, ekp_operator;
GRANT EXECUTE ON FUNCTION claim_document(integer, interval), recover_expired_leases(),
    purge_deleted_documents(integer) TO ekp_worker;
GRANT EXECUTE ON FUNCTION requeue_outdated_documents(text, integer) TO ekp_operator;
```

### Connection pooling

A pooled connection serves many tenants in turn, so a tenant setting must never outlive its transaction.

- The setting is always transaction-local. Commit and rollback both remove it, including after an error.
- Application code gets a connection only through one helper, `tenant_transaction(tenant_id)`. It opens the transaction, sets the tenant and closes the transaction. Session-wide `SET app.tenant_id` and autocommit queries on tenant data are forbidden.
- If a query runs without the helper, it sees no rows. It cannot see the previous tenant's rows.
- The API and worker each have their own pool with their own role. They never switch roles with `SET ROLE`.
- No pooled connection is held during a model call.

Each process uses SQLAlchemy's built-in pool, with at most 10 connections for the API and 5 for the worker. One of the API's 10 is used by the health check, which opens its own connection outside the pool so that one deadline covers all of its work. Each process lets one health check at a time connect; checks that arrive meanwhile wait for it within the same 3-second deadline. A separate pooler is not needed in the MVP. The design would also work with one that assigns connections per transaction, because it uses only transaction-local settings and locks.

### Isolation tests

These tests run in CI against a real PostgreSQL with the real roles. They extend AC-5 and AC-15.

| Test | Expected result |
| --- | --- |
| Every endpoint, as tenant A, with IDs of tenant B | 404 or empty results (AC-5) |
| Each data query, with its `tenant_id` condition removed | Still no rows of tenant B |
| Query without a tenant context | No rows |
| Insert or update with tenant B's ID in the context of tenant A | Rejected |
| Pool with one connection: tenant A, then tenant B, then no tenant | Each sees only its own rows, and the last sees none |
| The same, with an error and a rollback after tenant A | No trace of tenant A |
| Many simultaneous requests of both tenants on a small pool | No mixed results |
| Worker, in the context of tenant A, reads or writes tenant B's document | No rows, or rejected |
| API reads users or tokens; operator reads documents, files or chunks | Permission denied |
| Each role calls functions meant for another role | Permission denied |
| API inserts a document with the status `ready`; worker changes `processing_deadline` | Permission denied |
| Every query in this document, run with the role that uses it | Succeeds |
| Chunk of tenant B placed among the sources before the model call | No call to the model, 500, security event (AC-15) |
| Chunk of tenant B placed among the sources during the model call | Answer discarded, 500, security event (AC-15) |
| Schema check: every table with `tenant_id` has RLS enabled, and no application role owns a table, is a superuser or can bypass RLS | Passes. This catches new tables added without protection |

## Key queries

Names starting with `:` are parameters. The queries in this section run inside `tenant_transaction`.

Lease times use `clock_timestamp()`, not `now()`. `now()` is the start of the transaction, which can be long past after waiting for a lock or inserting many chunks. All times come from the database, so differences between server clocks do not matter.

### Upload

All statements run in one transaction.

```sql
-- 1. Uploads and re-indexing of one tenant take turns.
SELECT pg_advisory_xact_lock(1, hashtext(:tenant_id::text));

-- 2. If this returns a row, return that document with 200.
SELECT id, name, status FROM documents
WHERE tenant_id = :tenant_id AND content_hash = :content_hash
  AND deleted_at IS NULL AND status <> 'failed';

-- 3. If the result is 100 or more, return 429.
SELECT count(*) FROM documents
WHERE tenant_id = :tenant_id AND status IN ('queued', 'processing')
  AND deleted_at IS NULL;

-- 4. If this returns no row, start again from step 2.
INSERT INTO documents (tenant_id, uploaded_by, name, format, size_bytes, content_hash)
VALUES (:tenant_id, :user_id, :name, :format, :size_bytes, :content_hash)
ON CONFLICT (tenant_id, content_hash)
    WHERE deleted_at IS NULL AND status <> 'failed'
    DO NOTHING
RETURNING id;

-- 5.
INSERT INTO document_files (document_id, tenant_id, content)
VALUES (:document_id, :tenant_id, :content);
```

### Why the queue limit always holds

Step 3 counts documents that are `processing` as well as `queued`. A document being processed therefore keeps its place in the queue reserved, in case it has to return.

| Event | Effect on `queued` + `processing` |
| --- | --- |
| Upload | Plus 1, only if the sum is below 100 |
| Document taken by the worker | None |
| Interrupted document returns to the queue | None |
| Document finishes, fails or is deleted | Minus 1 |
| Re-indexing | Plus the number of free places at most |

Uploads and re-indexing hold the same per-tenant lock while they count and add. The sum can therefore never exceed 100, and neither can the number of waiting documents, with no exception. The cost is that uploads may be refused when 98 documents are waiting and 2 are being processed.

### Keep the lease

If no row is updated, the worker stops its work. `processing_deadline` is set once, when the document is taken, and the worker has no privilege to change it. The lease is extended by 60 seconds or up to the deadline, whichever is earlier. A `CHECK` constraint enforces the same rule, so even a faulty query cannot extend a lease further.

```sql
UPDATE documents
SET lease_expires_at = least(clock_timestamp() + interval '60 seconds', processing_deadline)
WHERE id = :document_id AND tenant_id = :tenant_id
  AND status = 'processing' AND lease_token = :lease_token
  AND lease_expires_at > clock_timestamp() AND deleted_at IS NULL;
```

### Publish

Inserting the chunks and the update below run in one transaction. If the update changes no row, the transaction is rolled back.

```sql
-- Insert all chunks with multi-row INSERT statements, then:

UPDATE documents
SET status = 'ready',
    embedding_model = :embedding_model,
    pages_without_text = :pages_without_text,
    lease_token = NULL,
    lease_expires_at = NULL,
    finished_at = clock_timestamp()
WHERE id = :document_id AND tenant_id = :tenant_id
  AND status = 'processing' AND lease_token = :lease_token
  AND lease_expires_at > clock_timestamp() AND deleted_at IS NULL;
```

PostgreSQL does not support `COPY FROM` into a table while RLS applies to the role. For this reason `INSERT` is used. Because publishing requires a valid lease, it can never succeed after the deadline.

A failure is recorded in the same way, with `status = 'failed'` and a `failure_code`, but without the condition on `lease_expires_at`. The worker can then still record `time_limit_exceeded` when the lease has just ended at the deadline. This is safe, because the lease token stops matching as soon as anyone else takes over. If the worker cannot record it, `recover_expired_leases` does.

A worker that is stopped normally records an interruption for its own lease token without waiting for expiry: `queued`, or `failed` with `processing_interrupted` the third time.

### Delete

```sql
UPDATE documents SET deleted_at = clock_timestamp()
WHERE id = :document_id AND tenant_id = :tenant_id AND deleted_at IS NULL
  AND (:is_admin OR uploaded_by = :user_id);
```

Once a minute, the worker calls `purge_deleted_documents(10)` until it returns 0.

### Vector search

```sql
SELECT c.id, c.document_id, d.name, c.content,
       c.page_start, c.page_end, c.line_start, c.line_end,
       1 - (c.embedding <=> :query_embedding) AS score
FROM chunks c
JOIN documents d ON d.id = c.document_id AND d.tenant_id = c.tenant_id
WHERE c.tenant_id = :tenant_id
  AND d.status = 'ready'
  AND d.deleted_at IS NULL
  AND d.embedding_model = :embedding_model
ORDER BY c.embedding <=> :query_embedding, c.id
LIMIT :limit;
```

The condition on `embedding_model` makes it impossible to compare vectors of different models (FR-16).

### Source check

`SELECT * FROM check_sources(:chunk_ids)` runs before every model call and again before an answer is returned.

| Result | Response |
| --- | --- |
| Any chunk is `foreign` | 500, and a security event is logged |
| Otherwise, any chunk is `unavailable` | 409 `sources_changed` |
| All chunks are `ok` | Continue |

## Concurrent operations

Transactions use PostgreSQL's default isolation level, Read Committed. When two transactions update the same row, the second waits for the first and then checks its own conditions again on the new version of the row. The rules below rely on this.

### Lease expiry, publishing and deletion

| First to commit | Then | Result |
| --- | --- | --- |
| Publish | Recovery | The document is `ready`, so recovery skips it |
| Recovery | Publish by the old worker | Lease token no longer matches. Publishing rolls back, and its chunks disappear |
| Recovery, then a new worker takes the document | Publish by the old worker | The new lease token differs. The old worker rolls back |
| Lease expires, recovery has not run yet | Publish | Rejected because the lease has expired. Recovery then handles the document |
| Processing deadline passes | Heartbeat or publish | Rejected, because the lease ended at the deadline. The document fails with `time_limit_exceeded` and does not return to the queue |
| Deletion | Publish | Rejected because the document is marked as deleted |
| Publish | Deletion | The `ready` document is marked as deleted and disappears from search at once |
| Deletion | Recovery | Recovery ignores deleted documents |
| Deletion | Heartbeat | No row is updated, so the worker stops |
| Cleanup | Anything from the old worker | The row is gone. Updates change nothing, and the foreign key rejects new chunks |

Four details make this hold:

- **Long inserts do not block others.** Inserting chunks takes only a key-share lock on the document row. Heartbeats, recovery and deletion continue meanwhile. For this reason, `claim_document` and `recover_expired_leases` lock rows with `FOR NO KEY UPDATE`. With the stronger `FOR UPDATE`, they would skip a document for as long as a frozen worker holds uncommitted chunks.
- **Old and new worker at once.** If an old worker has uncommitted chunks, the new worker's insert of the same `(document_id, ordinal)` waits for it. The old worker then rolls back or is ended by the 60-second transaction timeout, and the new worker continues. Its own `lock_timeout` may end the wait sooner; publishing is then tried again while the lease is valid.
- **Cleanup waits for the worker.** A deleted document is removed only when it has no valid lease. Because heartbeats stop after deletion, this takes at most 60 seconds. Rows that are locked are skipped and cleaned up in the next run.
- **No document is searchable twice.** Chunks become visible only together with the status `ready`, in one commit.

### Other cases

| Simultaneous operations | What keeps them safe |
| --- | --- |
| Identical uploads | Per-tenant lock, and the partial unique index as the guarantee |
| Uploads near the queue limit; upload and re-indexing | Per-tenant lock |
| Two workers taking work | Global lock in `claim_document`, and `SKIP LOCKED` |
| Deletion and answering | Source check before each model call and before the answer |
| Cleanup and new upload of the same file | Different document IDs |

A deletion that commits after the last source check, while the response is being sent, cannot be caught. The answer was correct when it was checked.

## Changing the embedding model

Re-indexing needs a maintenance window, because a document that is being re-indexed is not searchable.

1. Stop the API and worker, and back up the database.
2. If the vector size changes, run a migration that deletes all chunks and alters the column.
3. Start the worker with the new model.
4. Run the operator script's re-index command. It calls `requeue_outdated_documents` repeatedly, filling only free queue places, until `index_status` reports no outdated and no unfinished documents. Documents that failed are named by ID in the worker's log and shown to their tenant in the document list. The operator role cannot read them.
5. Start the API with the new model.

The API refuses to start while `index_status` reports outdated documents. Users therefore never see a document with the status `ready` that cannot be searched.

## Adding versions later

Atomic replacement of versions is planned for a future release and is not prepared for in the MVP. The likely change is to rename the current `documents` table to `document_versions`, because it already describes one immutable file with its own status, lease and chunks. A new `documents` table would then hold the name and a reference to the active version. Search would join through that reference, and replacing a version would be one update of it.

## Open questions

Deferred when the schema was implemented ([#13](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues/13)). The schema above does not change until each is decided.

| Question | Decide |
| --- | --- |
| The API's `UPDATE (deleted_at)` privilege also allows setting `deleted_at` back to `NULL`, although deletion cannot be undone. Should the database prevent restoring a deleted document? | Before the Documents API is complete |
| `claim_document` takes the limit of active documents, `p_max_active`, from its caller. A misconfigured worker could therefore process more documents at once than intended | When the worker is implemented |
| `access_tokens` has no index on `(user_id, tenant_id)`, the columns of its foreign key | In the performance analysis |
