# Architecture Diagrams

**Status:** Drawn from the approved [requirements](requirements.md) ([#5](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/5)) and the approved [architecture](architecture.md), [data model](data-model.md) and [API](api.md) ([#6](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/6)). Green shows the state of `main` after [#11](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/11); purple shows what the branch of [#13](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues/13) adds before it is merged.
**Tracking issue:** [#10 Create and align architecture diagrams with MVP documentation](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues/10)

These six diagrams give an overview of the MVP. Two of them have two parts. They add no decisions of their own: if a diagram and a document disagree, the document is right and the diagram must be fixed. Each diagram shows only the main elements; the text below it gives the details.

| Colour | Meaning |
| --- | --- |
| Green | Implemented: merged into `main` |
| Purple | Implemented in the branch of [#13](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues/13), not merged into `main` yet |
| Yellow | Planned for the MVP, not implemented yet |
| Blue | Outside the system: people, API clients and external services |
| Grey | Result of a flow: a response, an error or a final state |

Features planned after the MVP, such as hybrid retrieval or document versions, are not drawn. They are listed in [requirements, section 10](requirements.md#10-future-releases).

1. [System architecture](#1-system-architecture)
2. [Document ingestion](#2-document-ingestion)
3. [RAG pipeline](#3-rag-pipeline)
4. [Document lifecycle](#4-document-lifecycle)
5. [Security and tenant isolation](#5-security-and-tenant-isolation)
6. [Continuous integration](#6-continuous-integration)

## 1. System architecture

The system is a modular monolith: one codebase and one container image, run as an API service and a worker service. One PostgreSQL database holds all state, so uploading, publishing and deleting are each a single transaction.

**1a. Services at run time**

```mermaid
flowchart TB
    client(["API client"])

    subgraph workerSvc["Worker · 2 containers · ekp_worker"]
        direction LR
        supervisor["Supervisor"]
        pipeline["Pipeline<br/>subprocess<br/>no credentials"]
    end

    subgraph apiSvc["API service · ekp_api"]
        direction TB
        endpoints["Endpoints /v1"]
        health["GET /health"]
    end

    claude(["Claude API"])

    subgraph dbBox["PostgreSQL · one database"]
        infra[("PostgreSQL 17<br/>pgvector · 2 roles")]
        schema["Application schema<br/>tables · RLS · functions<br/>roles ekp_worker, ekp_operator"]
    end

    supervisor <-->|"file,<br/>chunks"| pipeline
    client -->|"token"| endpoints
    client -->|"public"| health
    endpoints --> dbBox
    health --> dbBox
    workerSvc --> dbBox
    endpoints -->|"question,<br/>≤ 5 chunks"| claude

    classDef done fill:#dcfce7,stroke:#15803d,color:#14532d
    classDef branch fill:#ede9fe,stroke:#6d28d9,color:#4c1d95
    classDef planned fill:#fef9c3,stroke:#a16207,color:#713f12
    classDef outside fill:#dbeafe,stroke:#1d4ed8,color:#1e3a8a
    classDef group fill:transparent,stroke:#94a3b8,stroke-dasharray:4 3
    class health,infra done
    class schema branch
    class endpoints,supervisor,pipeline planned
    class client,claude outside
    class apiSvc,workerSvc,dbBox group
```

**1b. Operations**

```mermaid
flowchart TB
    operator(["Operator<br/>trusted person"])
    cli["Operator script<br/>ekp_operator"]
    migrate["Migration job · Alembic<br/>ekp_owner"]
    db[("PostgreSQL<br/>the same database")]

    operator --> cli
    cli -->|"tenants, users, tokens"| db
    migrate -->|"creates and owns<br/>tables and functions"| db

    classDef done fill:#dcfce7,stroke:#15803d,color:#14532d
    classDef planned fill:#fef9c3,stroke:#a16207,color:#713f12
    classDef outside fill:#dbeafe,stroke:#1d4ed8,color:#1e3a8a
    class migrate,db done
    class cli planned
    class operator outside
```

- **API service.** Connects as `ekp_api`. It authenticates every request except `GET /health`. It accepts uploads, lists and deletes documents, and runs search and answers. Questions are embedded in a separate subprocess that can be restarted if it hangs. Only the health check exists today.
- **Worker service.** Two containers, each processing one document at a time. Only the supervisor connects to the database, as `ekp_worker`: it takes documents from the queue and publishes results. The pipeline subprocess parses and embeds the untrusted file. It receives the file from the supervisor and returns chunks. It starts with an empty environment and has no credentials and no database connection. This limits the damage a malicious file can do, but it is not a complete security sandbox.
- **Claude API.** The only external service. It receives the question and at most 5 chunks per answer. Indexing and search send nothing outside the deployment.
- **PostgreSQL.** One database will hold users, original files, the queue, chunks and vectors.
  - Implemented: the database server (PostgreSQL 17), the `vector` extension (pgvector 0.8.7) and the two roles `ekp_owner` and `ekp_api`.
  - Implemented in the branch of #13, not merged yet: the application schema, that is the six tables, Row-Level Security policies and functions, and the roles `ekp_worker` and `ekp_operator`.
  - No role is a superuser or has `BYPASSRLS`. RLS binds the roles of the running services; `ekp_owner` is not bound, as [diagram 5](#5-security-and-tenant-isolation) explains.
- **Migration job.** Applies the Alembic migrations as `ekp_owner`, the role that owns the tables and functions. In `main` there is only an empty baseline migration; the branch of #13 adds the schema in three more.
- **Operator script.** Will create tenants, users and tokens as `ekp_operator`. The operator is a trusted person, because they can issue a token for any tenant's user.

Sources: [architecture, sections 1 and 2](architecture.md#1-overview), [database roles](data-model.md#database-roles).

## 2. Document ingestion

```mermaid
flowchart TB
    upload(["POST /v1/documents"])

    subgraph receive["1 · API receives the file"]
        direction TB
        token{"Valid token?"}
        role{"Role may upload?"}
        checks{"File valid?"}
        r401["401<br/>unauthorized"]
        r403["403<br/>forbidden"]
        rejected["408 · 413 · 415 · 422<br/>nothing stored"]
        token -->|Yes| role
        token -->|No| r401
        role -->|Yes| checks
        role -->|No| r403
        checks -->|Yes| hash["SHA-256 of<br/>the content"]
        checks -->|No| rejected
    end

    subgraph accept["2 · One database transaction"]
        direction TB
        dup{"Same file<br/>already active?"}
        quota{"Fewer than 100<br/>in the queue?"}
        insert["Insert document<br/>status queued"]
        existing["200<br/>existing document"]
        full["429<br/>queue_full"]
        accepted["202<br/>new document"]
        dup -->|No| quota
        dup -->|Yes| existing
        quota -->|Yes| insert
        quota -->|No| full
        insert --> accepted
    end

    subgraph process["3 · Worker processes it"]
        direction TB
        lease["Take a lease"]
        run["Pipeline subprocess<br/>extract · split · embed"]
        verify["Check the output"]
        publish{"Lease valid,<br/>not deleted?"}
        ready["Chunks written<br/>status ready"]
        discarded["Rolled back<br/>nothing published"]
        lease --> run --> verify --> publish
        publish -->|Yes| ready
        publish -->|No| discarded
    end

    upload --> receive
    receive -->|"valid file"| accept
    accept -.->|"queue entry"| process

    classDef planned fill:#fef9c3,stroke:#a16207,color:#713f12
    classDef outside fill:#dbeafe,stroke:#1d4ed8,color:#1e3a8a
    classDef result fill:#f8fafc,stroke:#64748b,color:#1e293b
    classDef group fill:transparent,stroke:#94a3b8,stroke-dasharray:4 3
    class token,role,checks,hash,dup,quota,insert,lease,run,verify,publish planned
    class upload outside
    class r401,r403,rejected,existing,full,accepted,ready,discarded result
    class receive,accept,process group
```

- **Receive.** The API checks the token and the role before it reads the body. A missing, unknown, expired or revoked token gets 401. A viewer, whose role cannot upload, gets 403. Size is counted while the file arrives. A file over 20 MB gets 413, and a file that takes over 120 seconds gets 408. A wrong type gets 415, and an empty file, an invalid name or invalid UTF-8 gets 422. Nothing is stored in any of these cases. A valid file gets a SHA-256 hash of its content.
- **Accept.** The document row with status `queued` is also its queue entry, so a stored file always has a queue entry. If the tenant already has the same file, the API returns the existing document, so retries are safe. Documents being processed count towards the limit of 100, so an interrupted document can always return to the queue.
- **Process.** The supervisor takes the oldest queued document with a lease of 60 seconds. A heartbeat every 15 seconds keeps the lease, but never past the 10-minute deadline. The subprocess splits the text into chunks of at most 400 tokens and embeds them in batches of 32. The supervisor treats its output as untrusted and checks, among other things, that every vector has 384 finite numbers.
- **Publish.** One transaction writes all chunks and sets `ready`, but only while the lease is valid and the document is not deleted. A failed or interrupted document therefore never leaves partial chunks.

Sources: [architecture, section 3](architecture.md#3-document-processing), [upload contract](api.md#upload-a-document), [errors](api.md#errors).

## 3. RAG pipeline

```mermaid
flowchart TB
    question(["POST /v1/answers"])

    subgraph retrieve["1 · Retrieval"]
        direction TB
        embed["Embed the question"]
        search["Exact search<br/>top 5 · own tenant"]
        threshold{"Any chunk above<br/>the threshold?"}
        noEvidence["200<br/>insufficient_evidence"]
        embed --> search --> threshold
        threshold -->|Yes| selected["Chunks above<br/>the threshold"]
        threshold -->|No| noEvidence
    end

    subgraph generate["2 · Generation · at most 3 calls"]
        direction TB
        check1{"Source check 1"}
        llmCall["Call Claude"]
        usable{"Usable reply?"}
        retry{"Retry allowed,<br/>budget left?"}
        changed1["409<br/>sources_changed"]
        foreign1["500 internal_error<br/>security event"]
        failed["502 or 503<br/>by the last failure"]
        check1 -->|"All ok"| llmCall --> usable
        check1 -->|Deleted| changed1
        check1 -->|"Other tenant"| foreign1
        usable -->|Yes| reply["Usable reply"]
        usable -->|No| retry
        retry -->|Yes| check1
        retry -->|No| failed
    end

    subgraph verify["3 · Verification"]
        direction TB
        evidence{"Enough evidence<br/>in the reply?"}
        check2{"Source check 2"}
        modelNoEvidence["200<br/>insufficient_evidence"]
        answered["200 answered<br/>with citations"]
        changed2["409<br/>sources_changed"]
        foreign2["500 internal_error<br/>security event"]
        evidence -->|Yes| check2
        evidence -->|No| modelNoEvidence
        check2 -->|"All ok"| answered
        check2 -->|Deleted| changed2
        check2 -->|"Other tenant"| foreign2
    end

    question --> retrieve
    retrieve -->|"chunks above<br/>the threshold"| generate
    generate -->|"usable reply"| verify

    classDef planned fill:#fef9c3,stroke:#a16207,color:#713f12
    classDef outside fill:#dbeafe,stroke:#1d4ed8,color:#1e3a8a
    classDef result fill:#f8fafc,stroke:#64748b,color:#1e293b
    classDef group fill:transparent,stroke:#94a3b8,stroke-dasharray:4 3
    class embed,search,threshold,selected,reply,check1,llmCall,usable,retry,evidence,check2 planned
    class question outside
    class noEvidence,changed1,foreign1,failed,modelNoEvidence,answered,changed2,foreign2 result
    class retrieve,generate,verify group
```

- **Retrieval.** One deadline of 60 seconds covers the whole request. The question is embedded with the same local model as the documents, `BAAI/bge-small-en-v1.5`. PostgreSQL compares it by cosine similarity with every searchable chunk of the tenant. There is no approximate index, so no result is lost. Only chunks above the calibrated threshold go to the model. `POST /v1/search` runs the same retrieval without the threshold and returns the chunks directly.
- **Source checks.** `check_sources` sorts every supplied chunk into one of three groups, and the two problems are handled differently:
  - **Ok:** the chunk belongs to the tenant and is still available.
  - **Deleted:** the source changed while the request ran. The result is 409 `sources_changed`, and the client can ask again at once.
  - **Other tenant:** this would break tenant isolation and can only come from an internal fault. The result is 500 `internal_error`, with a security event and no details.

  Source check 1 runs before every call, including repeated ones, so deleted or foreign content is never sent outside. Source check 2 runs after the reply and before anything is returned. If the database cannot be reached for a check, the request fails with 503, and nothing is sent or returned.
- **Generation.** The model receives the chunks as data and replies in a fixed JSON schema with numbered sources. A reply is usable if the call succeeded, the reply follows the schema and every citation refers to a supplied chunk. One budget of 3 calls covers the whole request, and at most one of them repeats an unreadable reply or invalid citations.
- **Retries.** "Retry allowed, budget left?" is Yes only if all of these hold:
  - the failure is temporary (a connection error, a timeout, 408, 409, 429 or 5xx) or the reply was unusable, within the single repeat allowed for that;
  - a call is left in the budget;
  - the next call can start with at least 5 seconds left, after any wait the service requests.

  A failure that cannot be retried ends the request at once, whatever budget remains. This covers other 4xx errors, which are configuration faults, a refusal by the model, and a requested wait that does not fit in the deadline.
- **Results.** `insufficient_evidence` is a normal result, not an error. If the model itself reports insufficient evidence, the second check is skipped, because the reply contains no document content. Technical problems are always errors: `model_unavailable` (503), or `generation_failed` or `answer_validation_failed` (502), depending on the last failure. The API builds citations from the database, never from the model's text.

Sources: [architecture, section 5](architecture.md#5-search-and-answers), [answers contract](api.md#answers).

## 4. Document lifecycle

```mermaid
flowchart TB
    subgraph statuses["Status of an active document"]
        direction TB
        start(("upload"))
        queued(["queued"])
        processing(["processing"])
        interrupted{"Which<br/>interruption?"}
        ready(["ready"])
        failed(["failed"])
        start -->|"accepted"| queued
        queued -->|"lease taken"| processing
        processing -->|"interrupted"| interrupted
        interrupted -->|"1st or 2nd"| queued
        interrupted -->|"3rd"| failed
        processing -->|"permanent error"| failed
        processing -->|"published"| ready
        ready -.->|"re-indexing"| queued
    end

    deleted(["deleted_at set<br/>hidden from every read"])
    removed(["Row, file and chunks<br/>removed"])

    statuses -->|"DELETE, in any status"| deleted
    deleted -->|"cleanup, once no<br/>lease is valid"| removed

    classDef planned fill:#fef9c3,stroke:#a16207,color:#713f12
    classDef outside fill:#dbeafe,stroke:#1d4ed8,color:#1e3a8a
    classDef result fill:#f8fafc,stroke:#64748b,color:#1e293b
    classDef group fill:transparent,stroke:#94a3b8,stroke-dasharray:4 3
    class queued,processing,interrupted,ready,failed,deleted planned
    class start outside
    class removed result
    class statuses group
```

- **Statuses.** A document is `queued`, `processing`, `ready` or `failed`. Only a `ready` document is searchable, and only the worker can set `ready`.
- **Interruptions.** An expired lease, a crash or a normal stop of the worker interrupts processing. The first and second interruption return the document to the queue, where it starts again from the beginning. The third fails it.
- **Failures** ("permanent error"). Invalid, unreadable or over-limit files fail at once with a specific code. A document that reaches its 10-minute deadline fails with `time_limit_exceeded`. Embedding errors are tried at most 3 times within the same 10 minutes.
- **Re-indexing** (dashed). After a change of embedding model, the operator script returns `ready` documents to the queue. This happens in a maintenance window while the API is stopped.
- **Deletion** is a marker, not a status, and can be set in any status. The document disappears from every read at once and cannot be restored. A cleanup task runs every minute. It removes the row, its file and its chunks once no valid lease remains.

Sources: [architecture, sections 3, 4 and 7](architecture.md#processing), [concurrent operations](data-model.md#concurrent-operations).

## 5. Security and tenant isolation

```mermaid
flowchart TB
    request(["Request<br/>bearer token"])

    subgraph reqPath["Request path · ekp_api, ekp_worker"]
        direction TB
        identity["1 · Identity<br/>tenant from the token"]
        filter["2 · Query filter<br/>tenant_transaction()<br/>tenant_id in every query"]
        rls["3 · Row-Level Security"]
        rows["Rows of one tenant"]
        fk["4 · Composite<br/>foreign keys"]
        identity --> filter --> rls
        rls -->|reads| rows
        rls -->|writes| fk
    end

    subgraph ownerRights["Owner rights — not bound by RLS"]
        direction TB
        definer["SECURITY DEFINER<br/>functions of ekp_owner<br/>authenticate()<br/>check_sources()<br/>and 5 more"]
    end

    request --> reqPath
    reqPath -.->|"called within requests,<br/>run with owner rights"| ownerRights

    classDef branch fill:#ede9fe,stroke:#6d28d9,color:#4c1d95
    classDef planned fill:#fef9c3,stroke:#a16207,color:#713f12
    classDef outside fill:#dbeafe,stroke:#1d4ed8,color:#1e3a8a
    classDef result fill:#f8fafc,stroke:#64748b,color:#1e293b
    classDef group fill:transparent,stroke:#94a3b8,stroke-dasharray:4 3
    class rls,fk,definer branch
    class identity,filter planned
    class request outside
    class rows result
    class reqPath,ownerRights group
```

Four layers protect tenant data on the request path, and each still works if the one before it fails.

1. **Identity.** The tenant comes only from the token lookup, never from the request. A token holds 256 random bits, only its hash is stored, and revocation takes effect on the next request.
2. **Query filter.** Code reaches tenant data only through `tenant_transaction()`, which sets the tenant for one transaction. The setting cannot outlive the transaction on a pooled connection. Every query also filters by `tenant_id`.
3. **Row-Level Security.** PostgreSQL shows `ekp_api` and `ekp_worker` only the rows of the tenant set in the transaction, even if a query forgets the filter. It also rejects writes for another tenant. Without a tenant, reads find nothing and writes are rejected.
4. **Constraints.** Composite foreign keys apply to writes, not reads. They make it impossible to attach a file or chunk to another tenant's document, or to record an uploader from another tenant.

**Owner rights and RLS.** `ekp_owner` has the attribute `NOBYPASSRLS`, but PostgreSQL does not apply RLS to the owner of a table. This is intended. No service logs in as `ekp_owner`; only the migration job does. A few operations must still see more than one tenant, so each is a fixed function that `ekp_owner` owns and that runs with its rights (`SECURITY DEFINER`). These functions are part of normal request processing: the API calls `authenticate()` for every authenticated request and `check_sources()` while it prepares an answer.

| Function | Called by |
| --- | --- |
| `authenticate` | API |
| `check_sources` | API |
| `index_status` | API, operator |
| `claim_document` | Worker |
| `recover_expired_leases` | Worker |
| `purge_deleted_documents` | Worker |
| `requeue_outdated_documents` | Operator |

- Only the role named for a function may call it, and none returns file content, chunk text or document names.
- Each function is declared with `SET search_path = public, pg_temp`, as the [data model](data-model.md#functions-that-work-across-tenants) defines. It therefore does not depend on the caller's search path, and temporary objects come last.
- After `claim_document` returns a document, the worker sets that document's tenant and is bound by RLS like the API.

**Limits of the model.**

- RLS protects against programming mistakes. It does not stop an attacker who can run arbitrary SQL as `ekp_api`, because such an attacker could also change the tenant setting. Parameterized queries therefore remain essential.
- The operator role manages tenants, users and tokens and cannot read documents, files or chunks. It can issue a token for any tenant's user, though, so the operator remains a trusted person.
- Not shown: the pipeline subprocess receives no credentials ([diagram 1](#1-system-architecture)), and Claude receives only chunks that passed the source check ([diagram 3](#3-rag-pipeline)).

In `main`, only `ekp_owner` and `ekp_api` exist. The branch of #13 adds the tables, policies, functions, the other two roles and the helper `tenant_transaction()` (layers 3 and 4, purple). Layers 1 and 2 stay planned: authentication and the queries of the application come with the API and the worker.

Sources: [tenant isolation](data-model.md#tenant-isolation), [database roles](data-model.md#database-roles), [functions that work across tenants](data-model.md#functions-that-work-across-tenants), [architecture, section 8](architecture.md#8-security-and-privacy).

## 6. Continuous integration

The same workflow runs in two situations with different purposes.

**6a. Pull request to `main`: merge requirements**

```mermaid
flowchart TB
    pr(["Pull request to main"])
    code["Lint, types and unit tests<br/>Ruff · mypy · pytest"]
    containers["Containers and integration tests<br/>build · migrate · test"]
    reviewer(["Other contributor"])
    gate{"Both checks green<br/>AND approved?"}
    merge(["Merge allowed"])
    blocked["Merge blocked"]

    pr --> code
    pr --> containers
    code -->|"check"| gate
    containers -->|"check"| gate
    reviewer -->|"approval"| gate
    gate -->|Yes| merge
    gate -->|No| blocked

    classDef done fill:#dcfce7,stroke:#15803d,color:#14532d
    classDef outside fill:#dbeafe,stroke:#1d4ed8,color:#1e3a8a
    classDef result fill:#f8fafc,stroke:#64748b,color:#1e293b
    class code,containers,gate done
    class pr,reviewer outside
    class merge,blocked result
```

**6b. Push to `main` or manual run**

```mermaid
flowchart TB
    push(["Push to main<br/>or manual run"])
    jobs["The same two jobs<br/>never cancelled"]
    status["Status of the commit<br/>no merge decision"]
    push --> jobs --> status

    classDef done fill:#dcfce7,stroke:#15803d,color:#14532d
    classDef outside fill:#dbeafe,stroke:#1d4ed8,color:#1e3a8a
    classDef result fill:#f8fafc,stroke:#64748b,color:#1e293b
    class jobs done
    class push outside
    class status result
```

- **Pull requests.** Both jobs run for every pull request. A new push to the pull request cancels the previous run. Classic branch protection on `main` allows a merge only if both checks are green **and** the other contributor has approved. Neither condition is enough on its own. A new commit dismisses an earlier approval ([CONTRIBUTING.md](../CONTRIBUTING.md#merging)).
- **Pushes to `main` and manual runs.** The same two jobs run again after each merge, and on demand from the Actions tab. These runs are never cancelled. They report the state of the commit they ran on, usually `main`, and do not decide any merge.
- **Lint, types and unit tests.** Installs the exact versions from `uv.lock` and fails if the lock file does not match `pyproject.toml`. Then it runs Ruff, strict mypy on `backend/app` and `backend/migrations`, and the unit tests, which need no database.
- **Containers and integration tests.**
  - Builds the images and starts the services as the README describes.
  - The migrations must run twice without changes and end at the only head, and `/health` must answer.
  - The integration tests then run against PostgreSQL with pgvector, in a separate test database.
  - The tests downgrade and upgrade their own database. A final step checks that the application database is still at the latest migration and that the API still answers.
- **Test database guard.** It is a safeguard inside the test suite, not a database permission.
  - The integration tests refuse to start unless `TEST_POSTGRES_DB` is set, differs from the application database, ends in `_test` and carries a mark that only the superuser can set.
  - For the whole session, the database settings point to the test database.
  - The shared engines and the migration connections check every connection they open.
  - Connections made in another way rely on the redirected settings and are not checked one by one. The `alembic` subprocess is one example, which is why it runs only a command that changes nothing.
- **Secrets.** CI needs no repository secrets. Each run creates random database passwords with characters that need escaping, so every component that handles them is tested. Logs are uploaded only after a failure, with the passwords removed.

Source: [`.github/workflows/ci.yml`](../.github/workflows/ci.yml).
