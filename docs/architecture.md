# MVP Architecture

**Status:** Approved in [#6](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/6). The backend foundation is implemented, and the database schema is in review; [section 12](#12-implementation-status) lists what exists and what comes next. Diagrams of the design are in [diagrams.md](diagrams.md).
**Tracking issue:** [#2 Design initial architecture and data model](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues/2)

This document explains how the MVP meets the [requirements](requirements.md) (FR, NFR and AC numbers refer to them). The schema and database roles are in [data-model.md](data-model.md), and the HTTP contract is in [api.md](api.md). [Section 10](#10-requirements-coverage) maps components to requirements.

## 1. Overview

The system is a modular monolith: one Python codebase and one container image, run as two services. The **API** serves requests, and the **worker** processes documents in the background. PostgreSQL is the only stateful component. It holds users, original files, the task queue, text chunks and vectors.

```mermaid
flowchart LR
    client["API client"]
    operator["Operator"]

    subgraph deployment["Deployment"]
        subgraph apiservice["API service"]
            api["API process<br/>FastAPI"]
            qembed["Query embedding<br/>subprocess"]
        end
        subgraph workerservice["Worker service, 2 containers"]
            worker["Supervisor<br/>queue, limits, publishing,<br/>recovery, cleanup"]
            pipeline["Pipeline subprocess<br/>one document at a time:<br/>extract, split, embed"]
        end
        cli["Operator script"]
        db[("PostgreSQL + pgvector<br/>users, files, queue,<br/>chunks, vectors")]
    end

    claude["Claude API<br/>(external)"]

    client -->|HTTPS, bearer token| api
    api <--> qembed
    api <-->|role ekp_api| db
    api -->|"question + up to 5 chunks"| claude
    worker <-->|role ekp_worker| db
    worker <-->|"file in, chunks out"| pipeline
    operator --> cli -->|role ekp_operator| db
```

Keeping all state in one database is the choice that simplifies the rest. Accepting an upload, publishing an index and deleting a document are each a single transaction, so no failure can leave a file, a queue entry and an index out of step.

### Components

| Component | Responsibility |
| --- | --- |
| API | Authentication, roles, upload checks, document endpoints, search, answers |
| Query embedding subprocess | Turns questions and search queries into vectors. Can be stopped and restarted if it hangs |
| Worker supervisor | Takes documents from the queue, enforces limits, publishes results, recovers interrupted work, removes deleted documents. Never parses files or runs the embedding model itself |
| Pipeline subprocess | Extracts, splits and embeds one untrusted file, under hard limits and without credentials |
| Operator script | Creates tenants and users, issues and revokes tokens, starts re-indexing |
| PostgreSQL + pgvector | All persistent state, vector search and Row-Level Security |
| Claude API | Writes answers from the supplied chunks |

Code modules follow the same lines: `auth`, `documents`, `ingestion`, `retrieval`, `answers`, `evaluation` and `operator`. Two small interfaces, `Embedder` and `AnswerModel`, isolate the models. Automated tests replace them with simulated versions, so no paid service is called (NFR-11).

## 2. Technology stack

Both contributors have agreed on this stack. The backend foundation uses it, and CI checks it on every pull request. Exact versions are pinned in `backend/uv.lock`, `backend/Dockerfile`, `compose.yaml` and `.github/workflows/ci.yml`. A change of Python, PostgreSQL or pgvector is discussed in an issue first ([CONTRIBUTING.md](../CONTRIBUTING.md)).

| Area | Choice | Version | Where it is set | Reason |
| --- | --- | --- | --- | --- |
| Language | Python | 3.12 | `requires-python = ">=3.12,<3.13"`; image `python:3.12.16-slim-bookworm` | Supported by every library below. Receives security fixes until October 2028 |
| Database | PostgreSQL | 17 | Image `pgvector/pgvector:0.8.7-pg17-bookworm` | At least 17 is required for `transaction_timeout` ([data model](data-model.md#database-roles)) |
| Vectors | pgvector | 0.8.7 | Same image | Provides `vector(384)` and the cosine distance `<=>`. Exact search needs no feature of a later version ([D6](#d6-exact-vector-search)) |
| API | FastAPI, Pydantic, pydantic-settings, Uvicorn | 0.168, 2.14, 2.16, 0.56 | `uv.lock` | FastAPI produces the API documentation. Settings come from environment variables |
| Database driver | psycopg | 3.3 | `uv.lock` | Driver used by SQLAlchemy |
| Database access | SQLAlchemy Core, Alembic | 2.1, 1.20 | `uv.lock` | Explicit SQL for locking and vector queries; versioned migrations |
| Dependencies | uv | 0.13.15 | `Dockerfile`, `ci.yml` | One lock file for development, images and CI |
| Code checks | Ruff, mypy (strict), pytest | 0.17, 2.4, 9.2 | `uv.lock`, development group | Lint and formatting, types of `backend/app` and `backend/migrations`, unit and integration tests |
| CI | GitHub Actions | Actions pinned to commit hashes | `ci.yml` | Two required checks: code (lint, types, unit tests), and containers (images, Compose, migrations, `/health`, integration tests with pgvector in a separate test database) |
| Local environment | Docker Compose | Compose v2 | `compose.yaml` | Today `db`, `migrate`, `api` and `test`. `worker` is added by the task that needs it |

The libraries below are not in `uv.lock` yet. Each is added with `uv add` by the task that first needs it, at the newest version of the listed line. All support Python 3.12 (checked on PyPI on 22 December 2026).

| Area | Choice | Version line | Reason |
| --- | --- | --- | --- |
| PDF text | pypdfium2 | 5.15 | Uses PDFium, the PDF engine from Chromium, under a permissive licence. PyMuPDF is AGPL or commercial |
| Embeddings | FastEmbed with `BAAI/bge-small-en-v1.5` | 0.9 | See [D1](#d1-embedding-model) |
| Answers | `anthropic` SDK | 2.20 | Version 2 uses the Claude API version `2026-10-21`. See [D2](#d2-answer-model) |

The embedding model files are built into the image at a fixed revision, so nothing is downloaded at run time.

A fresh clone must start without a paid account (NFR-12). Today `.env.example` holds only the database, port and documentation settings. When answers are added, it also gets a provisional answer threshold, marked as not calibrated, and still no API key. Without a key, everything except answers works, and answers return 503 `model_unavailable`.

## 3. Document processing

### Upload

1. Middleware authenticates the caller and checks the role before the request body is read. It counts bytes as they arrive and stops at the size limit. This must happen in middleware because FastAPI reads a form body before it runs endpoint dependencies.
2. The API checks type and encoding and calculates the SHA-256 hash of the content.
3. One transaction stores the document and its file. The committed row with status `queued` is also the queue entry.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant D as PostgreSQL
    C->>A: POST /v1/documents
    A->>A: Authenticate, check role, size, type, encoding
    A->>D: BEGIN, set tenant, lock the tenant's queue
    A->>D: Find an active document with the same hash
    alt Already exists
        A->>D: COMMIT
        A-->>C: 200 with the existing document
    else 100 documents queued or processing
        A->>D: ROLLBACK
        A-->>C: 429 queue_full
    else New file
        A->>D: Insert document (queued) and file
        A->>D: COMMIT
        A-->>C: 202 with the new document
    end
```

A partial unique index guarantees that a tenant has only one active document per hash, independently of the lock (FR-33).

**Queue limit.** A document being processed keeps its place in the queue reserved. It can therefore always return after an interruption without exceeding 100 waiting documents. Re-indexing also uses only free places. The limit has no exceptions, and [data-model.md](data-model.md#why-the-queue-limit-always-holds) shows why.

### Processing

```mermaid
stateDiagram-v2
    [*] --> queued: upload accepted
    queued --> processing: worker takes a lease
    processing --> ready: chunks published
    processing --> failed: permanent error or limit exceeded
    processing --> queued: interrupted, 1st or 2nd time
    processing --> failed: interrupted, 3rd time
    ready --> queued: re-indexing in a maintenance window
```

Deletion is not a status. It is a separate marker that can be set in any state and cannot be undone.

The worker service runs as two containers from the same image. Each has one supervisor that processes one document at a time and checks for work every 2 seconds. For each document:

1. **Take a lease.** The oldest queued document becomes `processing`, with a random lease token that expires in 60 seconds and an absolute deadline 10 minutes away. At most 2 leases exist in the whole deployment, even if a third worker container is started by mistake.
2. **Keep the lease.** A heartbeat extends it every 15 seconds, but never beyond the deadline. If the lease is lost or the document was deleted, the supervisor kills the subprocess. It also does so if it could not extend the lease for 50 seconds, so work stops before the lease expires.
3. **Run the pipeline.** A new subprocess does three stages and reports progress after each page and each batch:
   - **Extract** text with page or line numbers. Corrupted, password-protected, over-long and text-free files are reported, and so are PDF pages without text. NUL characters are removed because PostgreSQL text cannot store them.
   - **Split** into chunks of at most 400 tokens, counted with the embedding model's own tokenizer, with an overlap of about 50 tokens. Splits prefer paragraph and sentence ends. This stays below the model's 512-token maximum, so no text is silently cut.
   - **Embed** in batches of at most 32 chunks, and write the result to a temporary file.
4. **Check the result.** The supervisor treats the file as untrusted, because the subprocess handled an untrusted document. It checks sizes, locations, and that every vector has 384 finite numbers.
5. **Publish.** One transaction writes all chunks and sets the status to `ready`, but only if the lease is still valid and the document is not deleted. Otherwise it rolls back.

Chunks become visible only in step 5. A failed or interrupted document therefore never leaves partial chunks behind (FR-12, FR-31).

### Limits for the whole pipeline

A thread that hangs in native code cannot be stopped, but a process can. For this reason everything that parses files or runs the embedding model is in a subprocess, and the supervisor only waits with a timer.

**Time**

| Stage | Limit | When it is exceeded |
| --- | --- | --- |
| Receiving an upload | 120 seconds | 408 `upload_timeout`, nothing is stored |
| Whole processing attempt, from lease to publication | 10 minutes | Subprocess killed; `time_limit_exceeded` |
| Loading the embedding model | 60 seconds | Subprocess killed and started again |
| One embedding batch | 30 seconds without a finished batch | Subprocess killed and started again |
| Publishing transaction | Time left in the 10 minutes, at most 60 seconds | PostgreSQL ends it; the document fails with `time_limit_exceeded` if the 10 minutes are over |
| One document query in the API | 10 seconds | PostgreSQL ends it; 503 `service_unavailable` |

- The 10-minute timer uses a monotonic clock and starts when the lease is taken. Restarting the subprocess does not reset it.
- An embedding failure or hang is tried at most 3 times in total, and then the document fails with `embedding_unavailable`.
- As a second line of defence, the database stores the deadline and never lets a lease end after it. Without a valid lease nothing can be published, whatever the worker does. A document whose lease reached the deadline fails with `time_limit_exceeded` and is not processed again. This includes the rare case of a worker that crashes in the last minute before the deadline.
- If the supervisor itself stops responding for 30 seconds, a separate watchdog thread ends the process. Docker Compose restarts it, and the leases expire.
- To stop the pipeline, the supervisor kills every other process in its container. Nothing can escape by starting a new process group, because the container holds only this one document's work.

**Memory and disk**

| What | Limit | How it is enforced |
| --- | --- | --- |
| One worker container: supervisor, pipeline subprocess, anything it starts, and the embedding model | 1 GB in total, no swap | The container's cgroup v2 limit (`memory.max`), enforced by the kernel |
| Processes in one worker container | 64 | The container's `pids.max` |
| Output file of one document | 200 MB | `RLIMIT_FSIZE` |
| Extracted text | 20 million characters | Counted during extraction, which stops at the limit |
| Uploads handled at once | 5 per API process | Others wait up to 10 seconds, then get 503 `service_unavailable` |

```yaml
worker:
  scale: 2                    # one document per container
  mem_limit: 1000000000       # bytes; memory.max for the whole process tree
  memswap_limit: 1000000000   # equal to mem_limit, so no swap
  pids_limit: 64
  restart: unless-stopped
  read_only: true
  volumes:
    - /work                   # anonymous volume: one per container, for temporary files
```

- **Why the container is the limit.** A cgroup counts the memory of all its processes together, and new processes join it automatically. Limits per process (`RLIMIT_*`) would not stop several processes that are each below the limit, and regular measurements could miss a fast increase.
- **Why one document per container.** The limit then applies to exactly one document, and running out of memory cannot affect another one (FR-35). A separate cgroup per document inside a shared container was rejected, because containers normally cannot create cgroups without extra privileges. This adds no new service: both containers run the same worker.
- **What happens at the limit.** The kernel kills a process in this container only. The pipeline subprocess is marked as the preferred victim (`oom_score_adj`), so the supervisor should survive. It sees the `oom_kill` counter in `memory.events` rise, stops the rest of the pipeline and records `memory_limit_exceeded`. If the supervisor is killed too, the container restarts and the document counts as interrupted, at most 3 times.
- **Temporary files** are on a disk volume, not in memory (`tmpfs`), because `tmpfs` would use up the same 1 GB. Each container has its own anonymous volume, so one supervisor never sees the other's files. The supervisor empties it before each document. The worker therefore does not use the `/tmp` `tmpfs` that `compose.yaml` gives the API.
- **Check at startup.** The worker reads `memory.max` and `memory.swap.max` and refuses to start if cgroup v2 is missing, the memory limit is absent or above 1 GB, or swap is allowed. A wrong deployment therefore cannot run without limits.
- The supervisor streams files and results in parts, so its own memory does not grow with the document.
- A memory failure is not retried, because it would happen again. The document fails with `memory_limit_exceeded`.

**To verify before relying on it:** the memory needed by the supervisor, the embedding model and its runtime together inside the 1 GB limit has not been measured. The first ingestion task must measure it. If it does not fit, smaller batches come first. Raising the limit would need a change of FR-34.

The subprocess starts with an empty environment and receives no credentials or database connection. This limits damage, but it is not a complete security sandbox. Containers also run as a non-root user with a read-only file system.

## 4. Deletion during processing

```mermaid
sequenceDiagram
    participant U as User
    participant A as API
    participant D as PostgreSQL
    participant W as Worker
    W->>D: Take lease (processing)
    W->>W: Extract, split, embed
    W->>D: BEGIN, insert chunks
    U->>A: DELETE /v1/documents/{id}
    A->>D: Set deleted_at, COMMIT
    A-->>U: 204, deletion is confirmed
    W->>D: Set ready if lease is valid and not deleted
    D-->>W: 0 rows updated
    W->>D: ROLLBACK
    Note over W,D: Nothing was published
    W->>D: Cleanup after the lease ends: row, file and chunks
```

- **Confirmation.** Setting `deleted_at` is the confirmation. Every read excludes marked documents, so the document disappears everywhere at once (FR-13).
- **Race with publishing.** Both operations update the same document row, so PostgreSQL puts them in order. Whichever commits first, the document is not searchable afterwards. Inserting chunks does not delay a deletion.
- **Cleanup.** Every minute the worker deletes marked rows without a valid lease. Foreign keys remove the file and chunks in the same transaction. An interrupted cleanup rolls back and runs again (FR-37).
- **New upload of the same file.** It gets a new document ID, and cleanup works by ID, so it is unaffected.

All orderings of lease expiry, recovery, publishing, deletion and cleanup are listed in [data-model.md](data-model.md#concurrent-operations).

PostgreSQL reclaims the disk space later, through vacuum. Database backups keep deleted data until they expire, so the backup retention period must be documented before real data is used.

## 5. Search and answers

```mermaid
flowchart TD
    q["Question<br/>60-second deadline starts"] --> e["Embed in subprocess"]
    e --> s["Top 5 chunks:<br/>same tenant, ready, not deleted"]
    s --> t{"Any chunk above<br/>the threshold?"}
    t -->|No| ie["insufficient_evidence"]
    t -->|Yes| c1{"Source check 1:<br/>all chunks ok?"}
    c1 -->|Deleted| sc["409 sources_changed"]
    c1 -->|Other tenant| se["500 + security event<br/>nothing sent or returned"]
    c1 -->|Yes| g["Call Claude<br/>uses 1 of 3 calls"]
    g --> o{"Usable reply?"}
    o -->|"No, call and time left"| c1
    o -->|"No, budget used up"| err["503 or 502,<br/>by the last failure"]
    o -->|Yes| m{"Model reports<br/>insufficient evidence?"}
    m -->|Yes| ie
    m -->|No| c2{"Source check 2:<br/>all chunks ok?"}
    c2 -->|Deleted| sc
    c2 -->|Other tenant| se
    c2 -->|Yes| a["answered, with citations"]
```

"Usable" means that the call succeeded, the reply follows the schema and its citations are valid.

**Retrieval.** The question is embedded with the same model as the documents, using the query instruction that the model's authors recommend. PostgreSQL then compares it with every searchable chunk of the tenant by cosine similarity. This is an exact search with no approximate index, so it cannot lose results (see [D6](#d6-exact-vector-search)).

**Threshold.** Scores from this model family usually fall between about 0.6 and 1, so a threshold that looks strict may reject nothing. It must be calibrated on the tuning questions, which are kept separate from the 60 evaluation questions. Evaluation refuses to run while the threshold is marked as not calibrated. Only chunks that reach the threshold are sent to the model.

### Tenant checks around the model call

| Check | When | What it prevents |
| --- | --- | --- |
| Query filter and RLS | During retrieval | Another tenant's chunks being found at all |
| Source check 1 | Immediately before **every** call, including repeated ones | Sending another tenant's or deleted content to an external service |
| Source check 2 | After the reply, before anything is returned | Returning an answer based on content that was deleted or never belonged to the tenant |

Both checks cover every supplied chunk, not only cited ones. They use the database function `check_sources`, which reads the tenant from the transaction and returns only `ok`, `unavailable` or `foreign` for each chunk. If the first check finds a problem, no call is made. If the database cannot be reached for a check, the request fails with 503, and nothing is sent or returned.

An `insufficient_evidence` reply skips the second check, because the standard message contains no document content.

### Generation and validation

One call asks Claude for JSON that follows a fixed schema:

```json
{
  "outcome": "answered",
  "statements": [
    { "text": "Remote work requires manager approval.", "source_ids": [2] }
  ],
  "missing_information": ""
}
```

`source_ids` are the numbers 1 to 5 given to the chunks in this request. The model never sees or writes document names, pages or database IDs. The API builds the `[1]` markers from `source_ids` and takes names, locations and quoted text from the database (FR-22).

The schema guarantees the shape, not the truth, of a reply. The API checks that there is at least one statement, that every statement has at least one source, and that every source number was supplied. Requiring a source for every statement is slightly stricter than FR-26 and enforces FR-20 directly. Information that the documents lack goes into `missing_information`, which needs no source (FR-27).

**Prompt injection.** Rules are in the system prompt. Chunks and the question are passed as JSON-encoded data in the user message. The model has no tools, so injected text cannot trigger actions or reach other data. It could still influence the wording of an answer, which is why TS-1 tests it.

### One deadline and one call budget

Each answer request has one deadline and one budget, created when the request arrives and passed to every step.

| Rule | Value |
| --- | --- |
| Deadline for the whole request | 60 seconds, including database, embedding, calls and waiting between them |
| Calls to the Claude API | At most 3 in total, for any reason (FR-30, FR-34) |
| New attempts because a reply was unreadable or had invalid citations | At most 1 of those 3 calls |
| Timeout of one call | 30 seconds, or the time left minus 2 seconds if that is shorter |
| Last moment to start a call | When at least 5 seconds are left |
| Query embedding | At most 2 attempts of 5 seconds. A hanging subprocess is killed and restarted |

- **Retries cannot multiply.** The SDK's own retries are switched off (`max_retries=0`), and no other layer retries. The `answers` module is the only place that decides to call again.
- **Reasons to call again:** connection error, timeout, 408, 409, 429 and 5xx. If the service sends `x-should-retry` or `retry-after`, they are followed. If the requested wait does not fit in the deadline, the request ends at once.
- **Waiting** starts at about 0.5 seconds and doubles, with a random part.
- **No new call** is made for other 4xx errors, which are configuration faults, or if the model refuses the request, because the same input would probably be refused again.
- **The final error** follows the last failure: `model_unavailable` (503) for a failed call or a passed deadline, `generation_failed` (502) for an unreadable or refused reply, and `answer_validation_failed` (502) for invalid citations.

For example, if the first call times out and the second returns invalid citations, one call is left. If that one also times out, the request ends with `model_unavailable` after 3 calls.

The budget limits cost as well as time. A call that timed out on our side may still be charged.

## 6. Background tasks

| Task | Runs | Purpose |
| --- | --- | --- |
| Processing | Every 2 seconds while the container is idle | Take and process queued documents |
| Lease recovery | Every 15 seconds | Return interrupted documents to the queue, or fail them after the third interruption |
| Cleanup | Every minute | Remove documents marked as deleted |

Recovery and cleanup run in both worker containers, separately from processing, so long documents do not delay them. All tasks can run more than once or at the same time without harm. The queue is first in, first out across tenants, so a tenant that uploads many files can delay others. This is accepted for the MVP.

## 7. Errors and recovery

| Failure during processing | Handling |
| --- | --- |
| Invalid, unreadable or over-limit file | No retry; the document fails with a specific code |
| Embedding error or hang | At most 3 attempts within the same 10 minutes, then `embedding_unavailable` |
| Short database fault while publishing | Publishing is tried again while the lease is valid |
| Any other fault of the subprocess | The document fails with `internal_error` |

Failures of the answer model are covered in [section 5](#one-deadline-and-one-call-budget).

| Event | Result |
| --- | --- |
| API stops during an upload | The transaction rolls back and nothing is stored. The client can safely send the file again |
| Connection lost after an upload was saved | Sending the file again returns the same document |
| API stops during an answer | The client gets a connection error. Nothing was stored, so there is nothing to clean up |
| Worker is stopped normally | It returns its documents to the queue at once. This counts as an interruption |
| Worker crashes | Leases expire within 60 seconds, then recovery returns the documents to the queue |
| Worker is frozen and wakes up later | Its lease is no longer valid, so it cannot publish |
| PostgreSQL is unavailable | The API returns 503 `service_unavailable`. The worker stops its current work and reconnects; its leases expire |
| PostgreSQL restarts | Committed data is kept, and uploads are confirmed only after commit (NFR-4) |

An interrupted document starts again from the beginning. The 10-minute limit applies to each attempt, and the limit of 3 interruptions bounds the total.

## 8. Security and privacy

- **Tenant isolation.** Four layers: the tenant comes only from the token, every query filters by it, PostgreSQL Row-Level Security hides other tenants' rows, and composite foreign keys prevent mixed records. Roles, policies, pooling rules and tests are in [data-model.md](data-model.md#tenant-isolation).
- **Least privilege.** The API, worker and operator script each have their own database role. None can bypass Row-Level Security.
- **External services (NFR-8).** The Claude API is the only one. It receives the question and up to 5 chunks per answer. Searching and indexing send nothing outside the deployment.
- **Data sent to Claude.** Anthropic states that it [deletes API inputs and outputs within 30 days](https://privacy.claude.com/en/articles/7996866-how-long-do-you-store-my-organization-s-data), with exceptions. Only synthetic documents may be used until both contributors have reviewed the current terms and approved other data.
- **Logs (NFR-7, NFR-9).** Logs are structured JSON with request ID, tenant ID, outcome, duration, document status changes, and the model, number of calls and token counts of each answer. Request bodies, SQL parameters, file names and model messages are never logged. The SDK's debug logging stays off, because it prints request bodies.
- **Secrets.** The Claude API key and one database password per role come from the environment. Each service receives only its own. Subprocesses receive none.
- **Transport.** Docker Compose publishes ports on `127.0.0.1` only. Any other deployment must put the API behind a proxy with TLS.

## 9. Decisions

Each decision can be changed later. The last line says what would justify it.

### D1. Embedding model

**Decision:** run `BAAI/bge-small-en-v1.5` locally, on the CPU, in subprocesses of the API and worker.

- It is an English model, which matches the MVP's language scope. It has 384 dimensions, a 512-token limit and an MIT licence.
- Whole documents stay inside the deployment, and indexing has no cost per document or external rate limit.
- **Alternatives:** a hosted embedding API may give better retrieval, but it would receive every document in full and add a second external dependency. A larger local model would be slower on a CPU.
- **Trade-off:** large files take CPU time, and loading the model for each document adds a short delay. A TXT file near 20 MB will probably exceed the 10-minute limit, as the requirements already note.
- **Revisit if** Recall@5, hit rate or MRR misses its target after the chunk size has been tuned, or the model does not fit the memory limit. Changing the model means re-indexing.

### D2. Answer model

**Decision:** start with Claude Opus 5.5 at effort `low` with structured output, and choose the final model by comparing three models on the same evaluation dataset.

The candidates were checked against Anthropic's [models](https://platform.claude.com/docs/en/about-claude/models/overview), [pricing](https://platform.claude.com/docs/en/about-claude/pricing), [deprecation](https://platform.claude.com/docs/en/about-claude/model-deprecations) and [structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs) pages on 13 December 2026. All three are active and support structured outputs. No test call has been made yet.

| Model | Model ID | Input / output per million tokens | Retirement not before | Estimated cost per answer |
| --- | --- | --- | --- | --- |
| Claude Opus 5.5 | `claude-opus-5-5` | $4 / $20 | 22 September 2027 | $0.036 |
| Claude Sonnet 5.5 | `claude-sonnet-5-5` | $2 / $10 | 28 September 2027 | $0.018 |
| Claude Haiku 5.5 | `claude-haiku-5-5` | $0.10 / $0.50 (prompts up to 100,000 tokens) | 7 October 2027 | $0.0009 |

The estimates assume one call with 4,000 input and 1,000 output tokens. They are not measurements, and repeated calls cost extra.

- **Why start with Opus 5.5:** the hardest requirements are judgement tasks, such as abstaining correctly, handling contradictions and resisting injected instructions. A strong model shows whether the rest of the pipeline works.
- **Why structured output:** it makes the reply format reliable. The Claude API also has a built-in citations feature, but the two cannot be combined. The schema was chosen because it returns the outcome, sources and missing information as separate fields that the API can check.
- **Alternative:** a locally hosted language model would keep all data inside, but needs a GPU and more operational work.
- **Trade-off:** low effort is chosen for the 15-second target (NFR-2), which has not been measured.

**Configuration.** The model is a setting of the deployment (NFR-10), not a request parameter, so API clients cannot raise costs.

| Setting | Initial value |
| --- | --- |
| `ANSWER_MODEL` | `claude-opus-5-5` |
| `ANSWER_EFFORT` | `low` |
| `ANSWER_MAX_TOKENS` | `16000` |

The request uses only features that all three models share: structured output, effort and default thinking, with no sampling parameters. Switching models therefore needs no code change. At startup the API looks up the configured ID in Anthropic's Models API. An unknown ID, or a model without structured outputs, stops the start with a clear error. If the Models API cannot be reached or no key is set, the API starts with a warning. The lookup sends no tenant data.

**Comparing models.** The evaluation script takes a list of models and efforts and runs each on the same dataset version.

- Retrieval runs once per question, and every model receives exactly the same chunks, prompt and threshold. Differences then come only from the model.
- Each model uses the same code as the API, including the checks, deadline and call budget.
- The report records for each run the model requested and the model reported by the API, effort, prompt version, dataset version, commit, chunk IDs, number of calls, tokens, cost and duration.
- Reviewers judge answers without seeing which model wrote them.
- Prompts are tuned only on the tuning questions. With 60 evaluation questions, small differences do not show that one model is better.
- The choice is the cheapest model that meets all quality targets and NFR-2. It is recorded here by pull request.

### D3. Authentication

**Decision:** use random access tokens issued by the operator script and sent as `Authorization: Bearer`.

- A token holds 256 random bits and is shown once. Only its SHA-256 hash is stored, which is sufficient for a random value of that length. Tokens expire after 90 days by default and can be revoked.
- Each request looks up the token, user, role and tenant, so revocation and role changes take effect on the next request.
- There are no passwords, so there is no login endpoint, password reset or password guessing. This also fits FR-1, where only the health check is public.
- **Alternatives:** JWTs avoid a database lookup but are hard to revoke before they expire. Email and password login, or an external identity provider, adds work that an API without a web interface does not need.
- **Trade-off:** tokens are long-lived and must be delivered to users safely.
- **Revisit when** a web interface or SSO is planned. Only the `auth` module should change.

### D4. Task queue

**Decision:** use the `documents` table as the queue, with `SKIP LOCKED` and expiring leases.

- Saving a document and queueing it are the same write, so neither can exist without the other.
- **Alternatives:** Celery or RQ with Redis adds another stateful service and the problem of keeping it consistent with the database. FastAPI background tasks are lost on restart, which breaks NFR-4. A PostgreSQL job library would keep the job state in a second table beside the document status.
- **Trade-off:** we write and test the lease logic ourselves. AC-8 and AC-10 cover it.
- **Revisit if** several kinds of background job appear, or polling becomes a measurable load.

### D5. File storage

**Decision:** store original files in PostgreSQL, in a `bytea` column of a separate table.

- Uploading and deleting are single transactions, so there are no orphaned files and no missing ones. Row-Level Security covers files too. The API and worker need no shared disk, user file names never become paths (NFR-6), and one backup covers everything.
- **Alternatives:** a shared volume or S3-compatible storage is cheaper for large volumes, but needs extra steps to repair files and rows that no longer match after a crash.
- **Trade-off:** the database and its backups grow with the files. This is acceptable with files of at most 20 MB.
- **Revisit if** stored files reach tens of gigabytes or the size limit rises. File access stays behind one module so that it can be moved.

### D6. Exact vector search

**Decision:** filter by tenant and compare all of that tenant's chunks, with no HNSW or IVFFlat index.

- Exact search returns the true nearest chunks, and the tenant filter is applied before ranking. With an approximate index, filtering can reduce the number or quality of results.
- The performance targets are defined for 10,000 chunks, where exact search is expected to be well within 2 seconds. This is still to be measured.
- **Trade-off:** search time grows with the number of chunks per tenant.
- **Revisit if** NFR-1 is missed. Then add HNSW and compare its results with exact search.

### D7. No document version table

**Decision:** one document is one immutable file. There is no separate version entity.

- Issue #2 mentions document, version and chunk entities. The approved requirements moved version history to a future release and rule out MVP work done only to prepare for it.
- [data-model.md](data-model.md#adding-versions-later) shows that versions can be added without redesigning chunks or search.

### D8. Row-Level Security

**Decision:** enable RLS on all tenant tables, in addition to the filter in every query.

- A single forgotten filter would otherwise expose one customer's documents to another.
- **Alternatives:** filters alone are simpler but have no safety net. A schema or database per tenant isolates more strongly, but complicates migrations, the queue and pooling.
- **Trade-off:** every transaction must set its tenant, and a few operations across tenants need dedicated database functions. `COPY` cannot be used to load chunks.
- **Revisit if** a customer requires physical separation.

### D9. Processing in a subprocess

**Decision:** run extraction, splitting and embedding of each document in its own subprocess, with one document per worker container.

- A subprocess can be stopped when native code hangs. The container's cgroup limits the memory of the whole process tree.
- **Alternatives:** threads cannot be stopped or limited. One long-lived embedding process for all documents would avoid loading the model repeatedly, but one document could then delay or break another.
- **Trade-off:** the model is loaded for each document.
- **Revisit if** loading takes a significant share of the time for typical documents.

## 10. Requirements coverage

"Verified by" names the acceptance criteria that test the component.

| Component | Functional requirements | Non-functional requirements | Verified by |
| --- | --- | --- | --- |
| `auth` module: tokens, roles, tenant identity | FR-1, FR-2 | NFR-5 | AC-4, AC-5 |
| Database roles, RLS, composite keys | FR-2, FR-3, FR-4 | NFR-5 | AC-5, AC-15 |
| `documents` module: upload, list, download, delete | FR-4, FR-5, FR-6, FR-7, FR-8, FR-13, FR-23, FR-32, FR-33, FR-34, FR-35 | NFR-6 | AC-1, AC-2, AC-4, AC-6, AC-8, AC-13, AC-14 |
| Worker supervisor: queue, leases, limits, publishing | FR-7, FR-8, FR-12, FR-30, FR-31, FR-34, FR-35, FR-36 | NFR-3, NFR-4 | AC-1, AC-8, AC-9, AC-10, AC-14 |
| Pipeline subprocess: extract, split, embed | FR-9, FR-10, FR-11, FR-16, FR-34, FR-35 | NFR-3, NFR-6 | AC-1, AC-3, AC-14 |
| Cleanup task | FR-13, FR-37 | | AC-8 |
| `retrieval` module and exact search | FR-3, FR-12, FR-14, FR-15, FR-16 | NFR-1 | AC-1, AC-5, AC-9, AC-11, AC-12 |
| `answers` module: prompt, schema, validation | FR-17, FR-18, FR-19, FR-20, FR-21, FR-22, FR-24, FR-25, FR-26, FR-27, FR-28, FR-39 | NFR-2 | AC-6, AC-7, AC-11, AC-12, AC-16, AC-17, AC-18 |
| Source checks before and after the model call | FR-3, FR-38 | NFR-8 | AC-5, AC-15 |
| Deadline and call budget | FR-26, FR-30, FR-34, FR-39 | NFR-2 | AC-7, AC-9, AC-14 |
| Error format and logging | FR-29 | NFR-7, NFR-9 | AC-9, AC-12 |
| Settings and model interfaces | FR-16 | NFR-10, NFR-11 | AC-12 |
| `evaluation` module: dataset, comparison, report | FR-20, FR-27, FR-28 | NFR-1, NFR-2, NFR-3, NFR-10 | AC-11, AC-12, AC-16, AC-17, AC-18 |
| Docker Compose, CI, migrations, README | | NFR-4, NFR-5, NFR-8, NFR-11, NFR-12 | AC-10, AC-12 |

## 11. Interpretations of the requirements

These are places where the design interprets or slightly extends the requirements, or where the sources disagree. Both contributors accepted them in [#6](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/6). Points that a later task must measure or settle remain open until that task.

| Topic | Interpretation |
| --- | --- |
| Changes to the requirements | FR-26, FR-30, FR-34, FR-35, FR-38, the error table, AC-7 and AC-15 were clarified to match this design. The main points are that documents being processed count towards the queue limit, and that 3 model calls per answer cover all reasons. Approved in [#6](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/6) |
| Tenant filter (FR-3) and source check (FR-38) | FR-38 needs to recognize another tenant's chunk, which a tenant filter hides. The function `check_sources` is the only place where this is possible |
| Status `ready` (FR-8) and re-indexing (FR-16) | Documents indexed with an old model are `ready` but not searchable. Re-indexing therefore happens while the API is stopped |
| Version entity | Issue #2 names it, the requirements exclude it (see D7) |
| Processing time | The 10-minute deadline is set anew for each attempt after an interruption, so the time of all attempts together can be longer |
| Memory limit | The 1 GB covers the whole worker container. Whether the embedding model fits is not yet measured |
| File size | 20 MB means 20,000,000 bytes. A TXT file within the limit then always fits the limit of 20 million characters |
| Uncited statements | A statement without a source fails validation (stricter than FR-26, in line with FR-20) |
| API documentation and FR-1 | The interactive documentation page cannot send a token when a browser opens it. It is off by default and enabled by a setting for local development. It shows no tenant data |
| Upload buffering | FastAPI writes upload parts above 1 MB to a temporary file. In `compose.yaml` the API's `/tmp` is a 64 MB `tmpfs`, which counts as memory and is smaller than 5 uploads of 20 MB. The upload task must either raise it to at least 128 MB, which then counts towards the API's memory, or move the temporary directory to a disk volume |
| Database account of the image | `POSTGRES_USER` is created by the database image as a superuser, and it bypasses RLS. It is used only for the one-time setup in `db/init/10-roles.sh` ([data-model.md](data-model.md#database-roles)). The services never receive its credentials: the API connects as `ekp_api` and the migrations as `ekp_owner` |
| Miro board | The [Miro board](https://miro.com/app/board/uXjVED5vou8=/) is a historical architecture draft and is no longer maintained. It also shows features planned after the MVP, such as hybrid retrieval and document versions. [diagrams.md](diagrams.md), created in [#10](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues/10), replaces it as the reference |

## 12. Implementation status

The design above is approved. This section records how much of it exists; [diagrams.md](diagrams.md) marks the same in colour.

**Implemented**

| Part | Pull request |
| --- | --- |
| Application skeleton, settings from the environment, `GET /health`, Docker Compose with PostgreSQL 17 and pgvector 0.8.7 | [#7](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/7) |
| CI with the two required checks | [#8](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/8) |
| SQLAlchemy engine and transactions, Alembic with an empty baseline migration, the `migrate` service, roles `ekp_owner` and `ekp_api`, a separate test database for the integration tests | [#11](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/11) |

**Implemented in a branch, not merged into `main` yet**

| Part | Issue |
| --- | --- |
| The six tables with their constraints and indexes, Row-Level Security and the privileges of every role, the seven `SECURITY DEFINER` functions and `current_tenant_id()`, the roles `ekp_worker` and `ekp_operator`, and `tenant_transaction()`. Layers 3 and 4 of tenant isolation ([data-model.md](data-model.md#tenant-isolation)) | [#13](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues/13) |

**Planned for the MVP.** The order below is indicative. The [GitHub project board](https://github.com/users/prokhorzsk/projects/1) is the primary roadmap and shows the current plan.

1. Authentication and the operator script
2. Documents API
3. Worker and processing pipeline
4. Vector search
5. Answers, citations and validation
6. Evaluation dataset, reports and acceptance against AC-1 to AC-18

Each step gets its own issue on the project board when work on it starts, and the order may change there.

**After the MVP:** the features in [requirements, section 10](requirements.md#10-future-releases). They are not part of this design.
