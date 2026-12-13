# MVP Architecture

**Status:** Proposed, pending review by both contributors. Nothing described here is implemented yet.
**Tracking issue:** [#2 Design initial architecture and data model](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues/2)

This document explains how the MVP meets the [requirements](requirements.md) (FR, NFR and AC numbers refer to them). The schema is in [data-model.md](data-model.md) and the HTTP contract is in [api.md](api.md).

## 1. Overview

The system is a modular monolith: one Python codebase and one container image, run as two processes. The **API** serves requests, and the **worker** processes documents in the background. PostgreSQL is the only stateful component. It holds users, original files, the task queue, text chunks and vectors.

```mermaid
flowchart LR
    client["API client"]
    operator["Operator"]

    subgraph deployment["Deployment"]
        api["API process<br/>FastAPI + local embedding model"]
        worker["Worker process<br/>processing, recovery, cleanup<br/>+ local embedding model"]
        extractor["Extraction subprocess<br/>one per document"]
        cli["Operator script"]
        db[("PostgreSQL + pgvector<br/>users, files, queue,<br/>chunks, vectors")]
    end

    claude["Claude API<br/>(external)"]

    client -->|HTTPS, bearer token| api
    api <--> db
    api -->|"question + up to 5 chunks"| claude
    worker <--> db
    worker -->|file| extractor
    extractor -->|text by page| worker
    operator --> cli --> db
```

Keeping all state in one database is the choice that simplifies the rest. Accepting an upload, publishing an index and deleting a document are each a single transaction, so no failure can leave a file, a queue entry and an index out of step.

### Components

| Component | Responsibility |
| --- | --- |
| API | Authentication, roles, upload checks, document endpoints, search, answers |
| Worker | Takes documents from the queue, extracts, splits, embeds and publishes them. Also recovers interrupted work and removes deleted documents |
| Extraction subprocess | Parses one untrusted file, under memory and time limits |
| Operator script | Creates tenants and users, issues and revokes tokens, starts re-indexing |
| PostgreSQL + pgvector | All persistent state, and vector search |
| Claude API | Writes answers from the supplied chunks |

Code modules follow the same lines: `auth`, `documents`, `ingestion`, `retrieval`, `answers` and `operator`. Two small interfaces, `Embedder` and `AnswerModel`, isolate the models. Automated tests replace them with simulated versions, so no paid service is called (NFR-11).

## 2. Technology stack

| Area | Choice | Reason |
| --- | --- | --- |
| Language and API | Python, FastAPI, Pydantic | Set by issue #3. Produces the interactive API documentation |
| Database | PostgreSQL 17 or later with pgvector | Set by issue #3. One store for data, vectors and the queue |
| Database access | SQLAlchemy Core, psycopg 3, Alembic | Explicit SQL for locking and vector queries; versioned migrations |
| PDF text | pypdfium2 | Uses PDFium, the PDF engine from Chromium, under a permissive licence. PyMuPDF is AGPL or commercial |
| Embeddings | `BAAI/bge-small-en-v1.5` through FastEmbed | See [D1](#d1-embedding-model) |
| Answers | Claude Opus 5.5 through the official `anthropic` SDK | See [D2](#d2-answer-model) |
| Local environment | Docker Compose: `db`, `migrate`, `api`, `worker` | One command to start |

Exact versions are pinned in issue #3. The embedding model files are built into the image, so nothing is downloaded at run time.

## 3. Document processing

### Upload

1. Before the request body is read, middleware authenticates the caller and checks the role. It counts bytes as they arrive and stops at the size limit. This must happen in middleware because FastAPI reads a form body before it runs endpoint dependencies.
2. The API checks type and encoding and calculates the SHA-256 hash of the content.
3. One transaction stores the document and its file, as shown below. The committed row with status `queued` is also the queue entry.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant D as PostgreSQL
    C->>A: POST /v1/documents
    A->>A: Authenticate, check role, size, type, encoding
    A->>D: BEGIN, lock the tenant row
    A->>D: Find an active document with the same hash
    alt Already exists
        A->>D: COMMIT
        A-->>C: 200 with the existing document
    else Queue is full
        A->>D: ROLLBACK
        A-->>C: 429 queue_full
    else New file
        A->>D: Insert document (queued) and file
        A->>D: COMMIT
        A-->>C: 202 with the new document
    end
```

The tenant lock makes the queue count exact. It also makes simultaneous uploads of the same file wait for each other. Independently of the lock, a partial unique index guarantees that a tenant has only one active document per hash (FR-33). If the insert meets that index, the API reads the existing document again and returns it.

### Processing

```mermaid
stateDiagram-v2
    [*] --> queued: upload accepted
    queued --> processing: worker takes a lease
    processing --> ready: chunks published
    processing --> failed: permanent error or limit exceeded
    processing --> queued: interrupted, 1st or 2nd time
    processing --> failed: interrupted, 3rd time
    ready --> queued: operator re-indexes
```

Deletion is not a status. It is a separate marker that can be set in any state and cannot be undone.

The worker has two processing slots and checks for work every 2 seconds. For each document it does the following:

1. **Take a lease.** In one short transaction, the worker takes the oldest queued document, sets it to `processing`, and records a random lease token that expires in 60 seconds. This transaction holds a global advisory lock and first counts the active leases, so the limit of 2 applies to the whole deployment, even if a second worker is started by mistake.
2. **Keep the lease.** A heartbeat extends it every 15 seconds. If the heartbeat finds that the lease was lost or the document was deleted, the work is cancelled.
3. **Extract text.** A subprocess reads the file and returns text with page or line numbers. It reports corrupted, password-protected, over-long and text-free files, and lists PDF pages without text. NUL characters are removed because PostgreSQL text cannot store them.
4. **Split into chunks.** Chunks are at most 400 tokens, counted with the embedding model's own tokenizer, and overlap by about 50 tokens. Splits prefer paragraph and sentence ends. The limit leaves room below the model's 512-token maximum, so no text is silently cut. Each chunk records its pages or lines.
5. **Embed** in batches of 32, checking the deadline and the lease between batches.
6. **Publish.** One transaction writes all chunks and sets the status to `ready`, but only if the lease token still matches and the document is not deleted. Otherwise it rolls back.

Chunks become visible only in step 6. A failed or interrupted document therefore never leaves partial chunks behind (FR-12, FR-31).

### Enforcing limits

| Limit (FR-34) | How it is enforced |
| --- | --- |
| 10 minutes per document | Deadline set when the lease is taken. The extraction subprocess is killed, and later steps stop between batches |
| 1 GB memory | The worker measures the subprocess several times a second and kills it above the limit. A container limit is the backstop. Splitting and embedding hold only the text and vectors of one document, whose size is bounded by the text limit |
| 20 million characters | Counted during extraction, which stops at the limit |
| 2 documents at once | Lease count, as described above |
| 100 queued per tenant | Counted in the upload transaction |
| 30 seconds per model call | Client timeout for Claude; a time check on each embedding batch |
| 60 seconds per answer | One overall deadline around the whole request |

A subprocess is needed for two reasons: a thread cannot be killed safely, and PDFium does not support use from several threads. The subprocess starts with an empty environment and receives no credentials. This protects stability, but it is not a complete security sandbox. Containers also run as a non-root user with a read-only file system and a size-limited temporary directory.

## 4. Deletion during processing

```mermaid
sequenceDiagram
    participant U as User
    participant A as API
    participant D as PostgreSQL
    participant W as Worker
    W->>D: Take lease (processing)
    W->>W: Extract, split, embed
    U->>A: DELETE /v1/documents/{id}
    A->>D: Set deleted_at, COMMIT
    A-->>U: 204, deletion is confirmed
    W->>D: BEGIN, insert chunks
    W->>D: Set ready if lease matches and not deleted
    D-->>W: 0 rows updated
    W->>D: ROLLBACK
    Note over W,D: Nothing was published
    W->>D: Cleanup: delete the row, cascade to file and chunks
```

- **Confirmation.** Setting `deleted_at` is the confirmation. Every read excludes marked documents, so the document disappears everywhere at once (FR-13).
- **Race with publishing.** Both operations update the same document row, so PostgreSQL puts them in order. If deletion commits first, publishing updates no rows and rolls back. If publishing commits first, deletion marks a `ready` document. Inserting chunks takes only a key-share lock on that row, so a long insert does not delay deletion.
- **Cleanup.** Every minute the worker deletes marked rows that have no active lease. Foreign keys remove the file and chunks in the same transaction. An interrupted cleanup rolls back and runs again (FR-37).
- **New upload of the same file.** It gets a new document ID, and cleanup works by ID, so it is unaffected.

PostgreSQL reclaims the disk space later, through vacuum. Database backups keep deleted data until they expire, so the backup retention period must be documented before real data is used.

## 5. Search and answers

```mermaid
flowchart TD
    q["Question"] --> e["Embed locally"]
    e --> s["Top 5 chunks:<br/>same tenant, ready, not deleted"]
    s --> t{"Any chunk above<br/>the threshold?"}
    t -->|No| ie["insufficient_evidence"]
    t -->|Yes| g["Claude: question + numbered chunks"]
    g --> o{"Reply readable?"}
    o -->|"No, 1st time"| g
    o -->|"No, again"| gf["502 generation_failed"]
    o -->|Yes| m{"Model reports<br/>insufficient evidence?"}
    m -->|Yes| ie
    m -->|No| v{"Citations valid?"}
    v -->|"No, 1st time"| g
    v -->|"No, again"| vf["502 answer_validation_failed"]
    v -->|Yes| r{"All supplied chunks still<br/>available, same tenant?"}
    r -->|Deleted| sc["409 sources_changed"]
    r -->|Other tenant| se["500 + security event"]
    r -->|Yes| a["answered, with citations"]
```

The one new attempt is shared: an unreadable reply followed by an invalid one ends in an error. If the model service is down or the deadline passes, the request ends in 503 `model_unavailable`.

**Retrieval.** The question is embedded with the same model as the documents, using the query instruction that the model's authors recommend. PostgreSQL then compares it with every searchable chunk of the tenant by cosine similarity. This is an exact search with no approximate index, so it cannot lose results (see [D6](#d6-exact-vector-search)).

**Threshold.** Scores from this model family usually fall between about 0.6 and 1, so a threshold that looks strict may reject nothing. It must be calibrated on the tuning questions, which are kept separate from the 60 evaluation questions. The service has no built-in default and refuses to start until a value is configured. Only chunks that reach the threshold are sent to the model.

**Generation.** One call asks Claude for JSON that follows a fixed schema:

```json
{
  "outcome": "answered",
  "statements": [
    { "text": "Remote work requires manager approval.", "source_ids": [2] }
  ],
  "missing_information": ""
}
```

`source_ids` are the numbers 1 to 5 given to the chunks in this request. The model never sees or writes document names, pages or database IDs. The API builds the `[1]` markers from `source_ids` and loads names, locations and quoted text from the database (FR-22).

**Validation.** The schema guarantees the shape, not the truth, of a reply. The API checks that there is at least one statement, that every statement has at least one source, and that every source number was supplied. Requiring a source for every statement is slightly stricter than FR-26 and enforces FR-20 directly. Information that the documents lack goes into `missing_information`, which needs no source (FR-27).

**Final source check.** The last query looks up every supplied chunk again, as FR-38 requires. No database connection or transaction is held during the model call, so this check sees current data.

**Prompt injection.** Rules are in the system prompt. Chunks and the question are passed as JSON-encoded data in the user message. The model has no tools, so injected text cannot trigger actions or reach other data. It could still influence the wording of an answer, which is why TS-1 tests it.

## 6. Background tasks

| Task | Runs | Purpose |
| --- | --- | --- |
| Processing | Every 2 seconds while a slot is free | Take and process queued documents |
| Lease recovery | Every 15 seconds | Return interrupted documents to the queue, or fail them after the third interruption |
| Cleanup | Every minute | Remove documents marked as deleted |

Recovery and cleanup run separately from the processing slots, so long documents do not delay them. All tasks can run more than once without harm. The queue is first in, first out across tenants, so a tenant that uploads many files can delay others. This is accepted for the MVP.

## 7. Errors and recovery

### Retries

| Failure | Handling |
| --- | --- |
| Claude timeout, connection error, 429 or 5xx | At most 3 attempts with increasing delays (the SDK's retries, set to 2), within 60 seconds in total |
| Claude rejects the request (other 4xx) | No retry; logged as a configuration error; 503 `model_unavailable` |
| Reply refused, cut off or not matching the schema | One new attempt, then 502 `generation_failed` |
| Embedding error in the worker | At most 3 attempts, then the document fails with `embedding_unavailable` |
| Invalid, unreadable or over-limit file | No retry; the document fails with a specific code |

Only the SDK retries connection problems. No second retry loop is added around it, because the attempts would multiply.

### Recovery after failures

| Event | Result |
| --- | --- |
| API stops during an upload | The transaction rolls back and nothing is stored. The client can safely send the file again |
| Connection lost after an upload was saved | Sending the file again returns the same document |
| API stops during an answer | The client gets a connection error. Nothing was stored, so there is nothing to clean up |
| Worker is stopped normally | It returns its documents to the queue at once. This counts as an interruption |
| Worker crashes | Leases expire within 60 seconds, then recovery returns the documents to the queue |
| Worker is frozen and wakes up later | Its lease token no longer matches, so it cannot publish |
| PostgreSQL is unavailable | The API returns 503 `service_unavailable`. The worker drops its current work and reconnects; its leases expire |
| PostgreSQL restarts | Committed data is kept, and uploads are confirmed only after commit (NFR-4) |

An interrupted document starts again from the beginning. The 10-minute limit applies to each attempt, and the limit of 3 interruptions bounds the total.

## 8. Security and privacy

- **Tenant isolation.** The tenant comes only from the token. Every data function requires a tenant context and filters by it in SQL. Composite foreign keys stop a chunk or file from being linked to another tenant's document. Details are in [data-model.md](data-model.md#tenant-isolation).
- **External services (NFR-8).** The Claude API is the only one. It receives the question and up to 5 chunks per answer. Searching and indexing send nothing outside the deployment.
- **Data sent to Claude.** Anthropic states that it [deletes API inputs and outputs within 30 days](https://privacy.claude.com/en/articles/7996866-how-long-do-you-store-my-organization-s-data), with exceptions. Only synthetic documents may be used until both contributors have reviewed the current terms and approved other data.
- **Logs (NFR-7, NFR-9).** Logs are structured JSON with request ID, tenant ID, outcome, duration, document status changes and model token counts. Request bodies, SQL parameters and model messages are never logged. File names are not logged either, because they can be confidential.
- **Secrets.** The database password and Claude API key come from the environment. The extraction subprocess does not inherit them.
- **Transport.** Docker Compose publishes ports on `127.0.0.1` only. Any other deployment must put the API behind a proxy with TLS.

## 9. Decisions

Each decision can be changed later. The last line says what would justify it.

### D1. Embedding model

**Decision:** run `BAAI/bge-small-en-v1.5` locally, on the CPU, inside the API and worker processes.

- It is an English model, which matches the MVP's language scope. It has 384 dimensions, a 512-token limit and an MIT licence.
- Whole documents stay inside the deployment, and indexing has no cost per document or external rate limit.
- **Alternatives:** a hosted embedding API may give better retrieval, but it would receive every document in full and add a second external dependency. A larger local model would be slower on a CPU.
- **Trade-off:** large files take CPU time. A TXT file near 20 MB will probably exceed the 10-minute limit, as the requirements already note.
- **Revisit if** Recall@5, hit rate or MRR misses its target after the chunk size has been tuned. Changing the model means re-indexing.

### D2. Answer model

**Decision:** use Claude Opus 5.5 (`claude-opus-5-5`) with effort `low` and structured output.

- The hardest requirements are judgement tasks: abstaining correctly, handling contradictions and resisting injected instructions. Starting with a strong model shows whether the rest of the pipeline works. A cheaper model can then be compared on the same evaluation.
- Structured output makes the reply format reliable. The Claude API also has a built-in citations feature, but the two cannot be combined. The schema was chosen because it returns the outcome, the sources and the missing information as separate fields that the API can check.
- **Cost:** list prices are $4 per million input tokens and $20 per million output tokens (checked November 2026). Assuming 4,000 input and 1,000 output tokens, an answer costs about $0.04. This is an estimate, not a measurement.
- **Alternatives:** Claude Sonnet 5.5 costs half as much. A locally hosted language model would keep all data inside, but needs a GPU and more operational work.
- **Trade-off:** low effort is chosen for the 15-second target (NFR-2), which has not been measured.
- **Revisit if** NFR-2 is missed or cost matters more. Choose by evaluation results. The model ID is a setting and is recorded in every evaluation report.

### D3. Authentication

**Decision:** use random access tokens issued by the operator script and sent as `Authorization: Bearer`.

- A token holds 256 random bits and is shown once. Only its SHA-256 hash is stored, which is sufficient for a random value of that length. Tokens expire after 90 days by default and can be revoked.
- Each request looks up the token, user, role and tenant, so revocation and role changes take effect at once.
- There are no passwords, so there is no login endpoint, password reset or password guessing. This also fits FR-1, where only the health check is public.
- **Alternatives:** JWTs avoid a database lookup but are hard to revoke before they expire. Email and password login, or an external identity provider, adds work that an API without a web interface does not need.
- **Trade-off:** tokens are long-lived and must be delivered to users safely.
- **Revisit when** a web interface or SSO is planned. Only the `auth` module should change.

### D4. Task queue

**Decision:** use the `documents` table as the queue, with `FOR UPDATE SKIP LOCKED` and expiring leases.

- Saving a document and queueing it are the same write, so neither can exist without the other.
- **Alternatives:** Celery or RQ with Redis adds another stateful service and the problem of keeping it consistent with the database. FastAPI background tasks are lost on restart, which breaks NFR-4. A PostgreSQL job library would keep the job state in a second table beside the document status.
- **Trade-off:** we write and test the lease logic ourselves. AC-8 and AC-10 cover it.
- **Revisit if** several kinds of background job appear, or polling becomes a measurable load.

### D5. File storage

**Decision:** store original files in PostgreSQL, in a `bytea` column of a separate table.

- Uploading and deleting are single transactions, so there are no orphaned files and no missing ones. The API and worker need no shared disk, user file names never become paths (NFR-6), and one backup covers everything.
- **Alternatives:** a shared volume or S3-compatible storage is cheaper for large volumes, but needs extra steps to repair files and rows that no longer match after a crash.
- **Trade-off:** the database and its backups grow with the files, and each file is loaded into memory when used. This is acceptable with files of at most 20 MB.
- **Revisit if** stored files reach tens of gigabytes or the size limit rises. File access stays behind one module so that it can be moved.

### D6. Exact vector search

**Decision:** filter by tenant and compare all of that tenant's chunks, with no HNSW or IVFFlat index.

- Exact search returns the true nearest chunks, and the tenant filter is applied before ranking. With an approximate index, filtering can reduce the number or quality of results.
- The performance targets are defined for 10,000 chunks, where exact search is expected to be well within 2 seconds. This is still to be measured.
- **Trade-off:** search time grows with the number of chunks per tenant.
- **Revisit if** NFR-1 is missed. Then add HNSW and compare its results with exact search.

### D7. No document version table

**Decision:** one document is one immutable file. There is no separate version entity.

- Issue #2 mentions document, version and chunk entities. The approved requirements came later, moved version history to a future release, and rule out MVP work done only to prepare for it.
- [data-model.md](data-model.md#adding-versions-later) shows that versions can be added without redesigning chunks or search.

## 10. Points to confirm in review

These are places where the design interprets or slightly extends the requirements.

| Topic | Interpretation |
| --- | --- |
| API documentation and FR-1 | The interactive documentation page cannot send a token when a browser opens it. It is therefore off by default and enabled by a setting for local development. It shows no tenant data |
| File size | 20 MB means 20,000,000 bytes. A TXT file within the limit then always fits the limit of 20 million characters |
| Processing time | The 10-minute limit applies to each attempt, not to all attempts together |
| Final source check and FR-3 | This one query looks up chunks by ID without a tenant filter, because FR-38 must tell a deleted chunk from one of another tenant. It returns only yes/no values and no content |
| Uncited statements | A statement without a source fails validation (stricter than FR-26, in line with FR-20) |
| Extra error | 503 `service_unavailable` is added for database failures, which the requirements do not list |
| Miro board | The [architecture board](https://miro.com/app/board/uXjVED5vou8=/) was not accessible while this was written. Issue #2 asks for it to be reviewed, so differences must be checked |
