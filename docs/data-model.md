# MVP Data Model

**Status:** Proposed, pending review by both contributors.
**Tracking issue:** [#2 Design initial architecture and data model](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues/2)

This document defines the PostgreSQL schema and the queries that the [architecture](architecture.md) depends on. FR and NFR numbers refer to the [requirements](requirements.md). The SQL is the design reference; issue #3 and later work turn it into Alembic migrations.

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

## Schema

```sql
CREATE EXTENSION IF NOT EXISTS vector;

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
    user_id    uuid NOT NULL REFERENCES users (id),
    token_hash bytea NOT NULL UNIQUE CHECK (octet_length(token_hash) = 32),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz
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
    processing_started_at timestamptz,
    created_at            timestamptz NOT NULL DEFAULT now(),
    finished_at           timestamptz,
    deleted_at            timestamptz,

    UNIQUE (id, tenant_id),
    FOREIGN KEY (uploaded_by, tenant_id) REFERENCES users (id, tenant_id),
    CHECK ((status = 'processing') = (lease_token IS NOT NULL)),
    CHECK ((lease_token IS NULL) = (lease_expires_at IS NULL)),
    CHECK ((status = 'failed') = (failure_code IS NOT NULL)),
    CHECK (status <> 'ready' OR embedding_model IS NOT NULL)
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

-- Queue, lease recovery and cleanup. Each covers only a few rows.
CREATE INDEX documents_queue_idx
    ON documents (created_at)
    WHERE status = 'queued' AND deleted_at IS NULL;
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
- **Limits in constraints.** The size limit is repeated in the schema as a safeguard. Raising it needs a migration as well as a setting.
- **Failure codes** are listed in [api.md](api.md#document-failure-codes). They have no `CHECK`, so adding a code needs no migration.

## Tenant isolation

Isolation has three layers:

1. **Identity.** The tenant ID comes from the access token lookup, never from the request (FR-2).
2. **Queries.** Every function that reads or changes tenant data requires a tenant context and puts `tenant_id` in the SQL condition (FR-3). Tests with two tenants cover every endpoint (AC-5).
3. **Constraints.** `tenant_id` is repeated in `documents`, `document_files` and `chunks`. Composite foreign keys make it impossible to attach a file or chunk to another tenant's document, or to record an uploader from another tenant.

There are two exceptions. The worker's queue, recovery and cleanup queries cover all tenants, but return nothing to users; once a document is taken, its own `tenant_id` is used for all further work. The [final source check](#final-source-check) is the other.

**Row-level security** was considered and left out of the MVP. It would catch a forgotten filter, but it needs separate database roles and a tenant setting on every transaction. It should be reconsidered as part of security hardening, before real customer data is stored.

## Key queries

Names starting with `:` are parameters. All times use the database clock, so differences between server clocks do not matter.

### Authenticate

```sql
SELECT u.id, u.tenant_id, u.role
FROM access_tokens t
JOIN users u ON u.id = t.user_id
WHERE t.token_hash = :token_hash
  AND t.revoked_at IS NULL
  AND t.expires_at > now()
  AND u.disabled_at IS NULL;
```

### Upload

All statements run in one transaction.

```sql
-- 1. Uploads of one tenant take turns. This lock does not block inserts
--    that only reference the tenant.
SELECT id FROM tenants WHERE id = :tenant_id FOR NO KEY UPDATE;

-- 2. If this returns a row, return that document with 200.
SELECT id, name, status FROM documents
WHERE tenant_id = :tenant_id AND content_hash = :content_hash
  AND deleted_at IS NULL AND status <> 'failed';

-- 3. If the result is 100 or more, return 429.
SELECT count(*) FROM documents
WHERE tenant_id = :tenant_id AND status = 'queued' AND deleted_at IS NULL;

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

### Take a document from the queue

All statements run in one transaction. The advisory lock makes the count reliable when several workers run.

```sql
SELECT pg_advisory_xact_lock(:claim_lock_key);

-- Continue only if the result is below 2.
SELECT count(*) FROM documents
WHERE status = 'processing' AND lease_expires_at > now();

UPDATE documents
SET status = 'processing',
    lease_token = gen_random_uuid(),
    lease_expires_at = now() + interval '60 seconds',
    processing_started_at = now()
WHERE id = (
    SELECT id FROM documents
    WHERE status = 'queued' AND deleted_at IS NULL
    ORDER BY created_at
    LIMIT 1
    FOR UPDATE SKIP LOCKED
)
RETURNING id, tenant_id, format, lease_token;
```

### Keep the lease

If no row is updated, the worker cancels its work.

```sql
UPDATE documents
SET lease_expires_at = now() + interval '60 seconds'
WHERE id = :document_id AND lease_token = :lease_token
  AND lease_expires_at > now() AND deleted_at IS NULL;
```

### Publish

Inserting the chunks and the update below run in one transaction. If the update changes no row, the transaction is rolled back.

```sql
-- Insert all chunks with COPY, then:

UPDATE documents
SET status = 'ready',
    embedding_model = :embedding_model,
    pages_without_text = :pages_without_text,
    lease_token = NULL,
    lease_expires_at = NULL,
    finished_at = now()
WHERE id = :document_id AND tenant_id = :tenant_id
  AND status = 'processing' AND lease_token = :lease_token
  AND lease_expires_at > clock_timestamp() AND deleted_at IS NULL;
```

`clock_timestamp()` is used here because `now()` returns the start of the transaction, and inserting many chunks takes time.

A failure is recorded the same way, with `status = 'failed'` and a `failure_code`.

### Recover interrupted documents

```sql
UPDATE documents
SET interruptions = interruptions + 1,
    status = CASE WHEN interruptions + 1 >= 3 THEN 'failed' ELSE 'queued' END,
    failure_code = CASE WHEN interruptions + 1 >= 3 THEN 'processing_interrupted' END,
    finished_at = CASE WHEN interruptions + 1 >= 3 THEN now() END,
    lease_token = NULL,
    lease_expires_at = NULL
WHERE status = 'processing' AND lease_expires_at <= now() AND deleted_at IS NULL;
```

A worker that is stopped normally runs the same update for its own lease tokens, without waiting for expiry.

### Delete and clean up

```sql
-- The request: confirm deletion.
UPDATE documents SET deleted_at = now()
WHERE id = :document_id AND tenant_id = :tenant_id AND deleted_at IS NULL
  AND (:is_admin OR uploaded_by = :user_id);

-- The worker, every minute: the file and chunks are removed by cascade.
DELETE FROM documents
WHERE id IN (
    SELECT id FROM documents
    WHERE deleted_at IS NOT NULL
      AND (lease_expires_at IS NULL OR lease_expires_at <= now())
    ORDER BY deleted_at
    LIMIT 10
    FOR UPDATE SKIP LOCKED
);
```

The worker repeats the cleanup until no rows are left.

### Vector search

```sql
SELECT c.id, c.tenant_id, c.document_id, d.name, c.content,
       c.page_start, c.page_end, c.line_start, c.line_end,
       1 - (c.embedding <=> :query_embedding) AS score
FROM chunks c
JOIN documents d ON d.id = c.document_id AND d.tenant_id = c.tenant_id
WHERE c.tenant_id = :tenant_id
  AND d.status = 'ready'
  AND d.deleted_at IS NULL
ORDER BY c.embedding <=> :query_embedding, c.id
LIMIT :limit;
```

### Final source check

This runs after the model call and before an answer is returned (FR-38).

```sql
SELECT s.id,
       c.tenant_id = :tenant_id                      AS same_tenant,
       d.status = 'ready' AND d.deleted_at IS NULL   AS available
FROM unnest(:chunk_ids::uuid[]) AS s (id)
LEFT JOIN chunks c    ON c.id = s.id
LEFT JOIN documents d ON d.id = c.document_id;
```

| Result | Response |
| --- | --- |
| Any row has `same_tenant` false | 500, and a security event is logged |
| Otherwise, any row has `available` false or empty | 409 `sources_changed` |
| All rows are true | The answer is returned |

The query has no tenant filter on purpose. With one, a chunk of another tenant would look like a deleted chunk, and the security event would be missed. It returns only yes/no values.

## Concurrency summary

| Simultaneous operations | What keeps them safe |
| --- | --- |
| Identical uploads | Tenant row lock, and the partial unique index as the guarantee |
| Uploads near the queue limit | Tenant row lock |
| Two workers taking work | Advisory lock and `SKIP LOCKED` |
| Old and new worker on one document | Lease token checked when publishing |
| Deletion and publishing | Both update the same row; publishing requires `deleted_at IS NULL` |
| Deletion and answering | Final source check |
| Cleanup and new upload of the same file | Different document IDs |

Transactions use PostgreSQL's default isolation level, Read Committed.

A deletion that commits after the final source check, while the response is being sent, cannot be caught. The answer was correct when it was checked.

## Changing the embedding model

All searchable documents must use the configured model (FR-16). At startup, the API and worker compare the configured model with `embedding_model` of `ready` documents and refuse to start if they differ. To change the model:

1. Stop the API and worker, and back up the database.
2. Run the operator script's re-index command. In one transaction it deletes all chunks, returns all `ready` documents to `queued` and resets their interruption count. The queue limit does not apply to it.
3. If the vector size changes, alter the empty column in a migration.
4. Start the services with the new model. Documents become searchable again one by one.

## Adding versions later

Atomic replacement of versions is planned for a future release and is not prepared for in the MVP. The likely change is to rename the current `documents` table to `document_versions`, because it already describes one immutable file with its own status, lease and chunks. A new `documents` table would then hold the name and a reference to the active version. Search would join through that reference, and replacing a version would be one update of it.
