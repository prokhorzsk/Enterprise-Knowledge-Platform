# Architecture Diagrams

**Status:** Drawn from the approved [requirements](requirements.md) ([#5](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/5)) and the approved [architecture](architecture.md), [data model](data-model.md) and [API](api.md) ([#6](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/6)). They show the state after [#11](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/11).
**Tracking issue:** [#10 Reconcile Miro architecture with MVP documentation](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues/10)

These six diagrams give an overview of the MVP. They add no decisions of their own: if a diagram and a document disagree, the document is right and the diagram must be fixed. Features planned after the MVP, such as hybrid retrieval or document versions, are not shown ([requirements, section 10](requirements.md#10-future-releases)).

| Colour | Meaning |
| --- | --- |
| Green | Implemented and tested in CI |
| Yellow | Planned for the MVP, not implemented yet |
| Blue | Outside the system: people, clients and external services |

1. [System architecture](#1-system-architecture)
2. [Document ingestion](#2-document-ingestion)
3. [RAG pipeline](#3-rag-pipeline)
4. [Document lifecycle](#4-document-lifecycle)
5. [Security and tenant isolation](#5-security-and-tenant-isolation)
6. [Continuous integration](#6-continuous-integration)

## 1. System architecture

```mermaid
flowchart LR
    client(["API client"])
    operator(["Operator"])

    subgraph apiSvc["API service"]
        direction TB
        health["GET /health"]
        endpoints["Endpoints /v1<br/>documents · search · answers"]
        qembed["Query embedding<br/>subprocess"]
        endpoints <--> qembed
    end

    subgraph workerSvc["Worker service · 2 containers"]
        direction TB
        supervisor["Supervisor<br/>queue · leases · publishing"]
        pipeline["Pipeline subprocess<br/>extract · split · embed"]
        supervisor <--> pipeline
    end

    subgraph opsJobs["Operations"]
        direction TB
        cli["Operator script<br/>tenants · users · tokens"]
        migrate["Migration job<br/>Alembic"]
    end

    subgraph pg["PostgreSQL 17 + pgvector 0.8.7"]
        direction TB
        dbBase[("Database · vector extension<br/>roles ekp_owner, ekp_api")]
        dbSchema[("Tables · RLS · functions<br/>roles ekp_worker, ekp_operator")]
    end

    claude(["Claude API"])

    client -->|"HTTPS · bearer token"| apiSvc
    operator --> cli
    apiSvc -->|ekp_api| pg
    endpoints -->|"question + up to 5 chunks"| claude
    workerSvc -->|ekp_worker| pg
    cli -->|ekp_operator| pg
    migrate -->|ekp_owner| pg

    classDef done fill:#dcfce7,stroke:#15803d,color:#14532d
    classDef planned fill:#fef9c3,stroke:#a16207,color:#713f12
    classDef outside fill:#dbeafe,stroke:#1d4ed8,color:#1e3a8a
    classDef group fill:transparent,stroke:#94a3b8,stroke-dasharray:4 3
    class health,migrate,dbBase done
    class endpoints,qembed,supervisor,pipeline,cli,dbSchema planned
    class client,operator,claude outside
    class apiSvc,workerSvc,opsJobs,pg group
```

The system is a modular monolith: one codebase and one container image, run as an API service and a worker service. PostgreSQL is the only stateful component, so uploading, publishing and deleting are each a single transaction.

- **API service.** Authenticates every request except `GET /health`, accepts uploads, lists and deletes documents, and runs search and answers. Questions are embedded in a subprocess that can be restarted if it hangs. Only the health check exists today.
- **Worker service.** Two containers, each processing one document at a time. The supervisor takes documents from the queue and publishes results. Untrusted files are parsed and embedded only in a pipeline subprocess without credentials.
- **Operations.** The migration job applies the Alembic migrations as `ekp_owner`, which owns the schema; the first migration is an empty baseline. The operator script will create tenants, users and tokens.
- **PostgreSQL.** Holds users, original files, the queue, chunks and vectors. Each process connects with its own role, and none of them can bypass Row-Level Security.
- **Claude API.** The only external service. It receives the question and at most 5 chunks per answer; indexing and search send nothing outside the deployment.

Sources: [architecture, sections 1 and 2](architecture.md#1-overview), [database roles](data-model.md#database-roles).

## 2. Document ingestion

```mermaid
flowchart LR
    upload(["POST /v1/documents"])

    subgraph receive["1 · API receives the file"]
        direction TB
        auth["Authenticate<br/>check role"]
        checks{"Size, name, type,<br/>encoding valid?"}
        hash["SHA-256 of<br/>the content"]
        rejected["4xx<br/>nothing stored"]
        auth --> checks
        checks -->|Yes| hash
        checks -->|No| rejected
    end

    subgraph accept["2 · One database transaction"]
        direction TB
        dup{"Same file<br/>already active?"}
        quota{"Queue under<br/>100?"}
        insert["Insert document<br/>queued, with file"]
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
        lease["Take a lease<br/>60 s · deadline 10 min"]
        run["Pipeline subprocess<br/>extract · split · embed"]
        verify["Check the output<br/>384 finite numbers"]
        publish{"Lease valid,<br/>not deleted?"}
        ready["Chunks written<br/>ready"]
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
    class auth,checks,hash,dup,quota,insert,lease,run,verify,publish planned
    class upload outside
    class rejected,existing,full,accepted,ready,discarded result
    class receive,accept,process group
```

Results are shown in grey.

- **Receive.** The token and role are checked before the body is read. Size is counted while the file arrives, so a file over 20 MB or one that takes over 120 seconds is rejected without being stored.
- **Accept.** The document row with status `queued` is also its queue entry, so a stored file always has a queue entry. A file the tenant already has returns the existing document, which makes retries safe. Documents being processed count towards the limit of 100, so an interrupted document can always return to the queue.
- **Process.** The supervisor takes the oldest queued document with a lease. A heartbeat every 15 seconds keeps the lease, never past the 10-minute deadline. The subprocess splits text into chunks of at most 400 tokens and embeds them in batches of 32. The supervisor treats its output as untrusted.
- **Publish.** One transaction writes all chunks and sets `ready`, but only while the lease is valid and the document is not deleted. A failed or interrupted document therefore never leaves partial chunks.

Sources: [architecture, section 3](architecture.md#3-document-processing), [upload contract](api.md#upload-a-document).

## 3. RAG pipeline

```mermaid
flowchart LR
    question(["POST /v1/answers<br/>60-second deadline"])

    subgraph retrieve["1 · Retrieval"]
        direction TB
        embed["Embed the question<br/>local model"]
        search["Exact cosine search<br/>top 5 · own tenant"]
        threshold{"Any chunk above<br/>threshold?"}
        noEvidence["200<br/>insufficient_evidence"]
        embed --> search --> threshold
        threshold -->|No| noEvidence
    end

    subgraph generate["2 · Generation · at most 3 calls"]
        direction TB
        check1{"Source<br/>check 1 ok?"}
        llmCall["Call Claude<br/>structured output"]
        usable{"Reply<br/>usable?"}
        blocked["409 or 500<br/>nothing sent"]
        failed["502 or 503<br/>by last failure"]
        check1 -->|Yes| llmCall --> usable
        check1 -->|No| blocked
        usable -->|"No, retry fits"| check1
        usable -->|"No, budget spent"| failed
    end

    subgraph verify["3 · Verification"]
        direction TB
        evidence{"Model found<br/>enough evidence?"}
        check2{"Source<br/>check 2 ok?"}
        modelNoEvidence["200<br/>insufficient_evidence"]
        discarded["409 or 500<br/>answer discarded"]
        answered["200 answered<br/>with citations"]
        evidence -->|Yes| check2
        evidence -->|No| modelNoEvidence
        check2 -->|Yes| answered
        check2 -->|No| discarded
    end

    question --> retrieve
    retrieve -->|"chunks above threshold"| generate
    generate -->|"usable reply"| verify

    classDef planned fill:#fef9c3,stroke:#a16207,color:#713f12
    classDef outside fill:#dbeafe,stroke:#1d4ed8,color:#1e3a8a
    classDef result fill:#f8fafc,stroke:#64748b,color:#1e293b
    classDef group fill:transparent,stroke:#94a3b8,stroke-dasharray:4 3
    class embed,search,threshold,check1,llmCall,usable,evidence,check2 planned
    class question outside
    class noEvidence,blocked,failed,modelNoEvidence,discarded,answered result
    class retrieve,generate,verify group
```

- **Retrieval.** The question is embedded with the same local model as the documents, `BAAI/bge-small-en-v1.5`. PostgreSQL compares it with every searchable chunk of the tenant, with no approximate index, so no result is lost. Only chunks above the calibrated threshold go to the model. `POST /v1/search` runs the same retrieval without the threshold and returns the chunks directly.
- **Generation.** Source check 1 runs before every call, including repeated ones, so deleted or foreign content is never sent outside. The model receives the chunks as data and replies in a fixed JSON schema with numbered sources. One deadline and one budget of 3 calls cover the whole request. At most one of those calls repeats an unreadable reply or invalid citations.
- **Verification.** Source check 2 runs after the reply and before anything is returned. A reply of insufficient evidence skips it, because it contains no document content. The API builds the citations from the database, never from the model's text.
- **Results.** `insufficient_evidence` is a normal result, not an error. Technical problems are always errors: `model_unavailable` (503), `generation_failed` or `answer_validation_failed` (502), depending on the last failure.

Sources: [architecture, section 5](architecture.md#5-search-and-answers), [answers contract](api.md#answers).

## 4. Document lifecycle

```mermaid
stateDiagram-v2
    direction LR
    [*] --> Active: upload accepted

    state Active {
        direction LR
        [*] --> queued
        queued --> processing: lease taken
        processing --> ready: chunks published
        processing --> queued: interrupted, 1st or 2nd time
        processing --> failed: permanent error, limit exceeded or 3rd interruption
        ready --> queued: re-indexing
    }

    Active --> Deleted: DELETE sets deleted_at
    Deleted --> [*]: cleanup removes row, file and chunks

    classDef planned fill:#fef9c3,stroke:#a16207,color:#713f12
    class queued,processing,ready,failed,Deleted planned
```

- **Statuses.** A document is `queued`, `processing`, `ready` or `failed`. Only a `ready` document is searchable, and only the worker can set `ready`.
- **Interruptions.** An expired lease, a crash or a normal stop returns the document to the queue, where it starts again from the beginning. The third interruption fails it. A document that reaches its 10-minute deadline fails with `time_limit_exceeded`.
- **Failures.** Invalid, unreadable or over-limit files fail at once with a specific code. Embedding errors are tried at most 3 times within the same 10 minutes.
- **Re-indexing.** The operator script returns `ready` documents to the queue after a change of embedding model, in a maintenance window while the API is stopped.
- **Deletion** is a marker, not a status, and can be set in any status. The document disappears from every read at once and cannot be restored. A cleanup task runs every minute and removes the row, its file and its chunks once no valid lease remains.

Sources: [architecture, sections 3, 4 and 7](architecture.md#processing), [concurrent operations](data-model.md#concurrent-operations).

## 5. Security and tenant isolation

```mermaid
flowchart LR
    request(["Request<br/>bearer token"])

    subgraph identity["1 · Identity"]
        direction TB
        lookup["authenticate()<br/>SHA-256 token lookup"]
        context["Tenant, user and role<br/>from the token"]
        lookup --> context
    end

    subgraph filter["2 · Query filter"]
        direction TB
        tx["tenant_transaction()<br/>transaction-local tenant"]
        query["Explicit tenant_id<br/>in every query"]
        tx --> query
    end

    subgraph database["PostgreSQL"]
        direction TB
        rls["3 · Row-Level Security<br/>documents · files · chunks"]
        fk["4 · Composite foreign keys<br/>no records across tenants"]
        rls --> fk
    end

    rows["Rows of one tenant only"]

    subgraph roles["Database roles · NOBYPASSRLS"]
        direction TB
        owner["ekp_owner<br/>migrations · owns schema"]
        apiRole["ekp_api<br/>API"]
        workerRole["ekp_worker<br/>worker"]
        operatorRole["ekp_operator<br/>operator script"]
    end

    request --> identity
    identity -->|"tenant from token"| filter
    filter --> database
    database --> rows
    roles -->|"one login per process"| database

    classDef done fill:#dcfce7,stroke:#15803d,color:#14532d
    classDef planned fill:#fef9c3,stroke:#a16207,color:#713f12
    classDef outside fill:#dbeafe,stroke:#1d4ed8,color:#1e3a8a
    classDef result fill:#f8fafc,stroke:#64748b,color:#1e293b
    classDef group fill:transparent,stroke:#94a3b8,stroke-dasharray:4 3
    class owner,apiRole done
    class lookup,context,tx,query,rls,fk,workerRole,operatorRole planned
    class request outside
    class rows result
    class identity,filter,database,roles group
```

Four layers protect tenant data, and each still works if the one before it fails.

1. **Identity.** The tenant comes only from the token lookup, never from the request. A token holds 256 random bits, only its hash is stored, and revocation takes effect on the next request.
2. **Query filter.** Code reaches tenant data only through `tenant_transaction()`, which sets the tenant for one transaction. The setting cannot outlive the transaction on a pooled connection, and every query also filters by `tenant_id`.
3. **Row-Level Security.** PostgreSQL hides other tenants' rows even if a query forgets the filter. Without a tenant, reads find nothing and writes are rejected.
4. **Constraints.** Composite foreign keys make it impossible to attach a file or chunk to another tenant's document.

**Least privilege.** Each process has its own role, and none is a superuser or can bypass RLS. The operator role manages tenants, users and tokens but cannot read documents, files or chunks. The few operations that must cross tenants, such as authentication, the queue and the source checks, are fixed functions that only the named role may call. None of them returns content. Not shown: the pipeline subprocess receives no credentials, and Claude receives only chunks that passed the source check ([diagram 3](#3-rag-pipeline)).

The roles `ekp_owner` and `ekp_api` exist today; the tables, policies, functions and the other two roles are added by later tasks.

Sources: [tenant isolation](data-model.md#tenant-isolation), [database roles](data-model.md#database-roles), [architecture, section 8](architecture.md#8-security-and-privacy).

## 6. Continuous integration

```mermaid
flowchart TB
    trigger(["Pull request · push to main · manual run"])

    subgraph code["Lint, types and unit tests"]
        direction TB
        sync["uv sync --locked"]
        lint["Ruff lint and format check"]
        types["mypy, strict"]
        unit["pytest, unit tests"]
        sync --> lint --> types --> unit
    end

    subgraph containers["Containers and integration tests"]
        direction TB
        env[".env with random passwords"]
        build["Build images"]
        db["Start PostgreSQL + pgvector"]
        migrate["Migrate twice · check head"]
        api["Start API · GET /health"]
        tests["All tests on the<br/>separate test database"]
        after["Application database<br/>unchanged · /health"]
        env --> build --> db --> migrate --> api --> tests --> after
    end

    logs["On failure:<br/>logs with passwords removed"]
    gate{"Both green,<br/>1 approval?"}
    merge(["Merge to main"])

    trigger --> code
    trigger --> containers
    code --> gate
    containers --> gate
    containers -.-> logs
    gate -->|"Yes · branch protection on main"| merge

    classDef done fill:#dcfce7,stroke:#15803d,color:#14532d
    classDef outside fill:#dbeafe,stroke:#1d4ed8,color:#1e3a8a
    classDef result fill:#f8fafc,stroke:#64748b,color:#1e293b
    classDef group fill:transparent,stroke:#94a3b8,stroke-dasharray:4 3
    class sync,lint,types,unit,env,build,db,migrate,api,tests,after,gate done
    class trigger,merge outside
    class logs result
    class code,containers group
```

Both jobs run on every pull request, on every push to `main` and on demand. A new push to a pull request cancels the previous run.

- **Lint, types and unit tests.** Installs the exact versions from `uv.lock` and fails if the lock file does not match `pyproject.toml`. Then it runs Ruff, strict mypy on `backend/app` and `backend/migrations`, and the unit tests, which need no database.
- **Containers and integration tests.** Builds the images and starts the services as the README describes. The migrations must run twice without changes and end at the only head, and `/health` must answer. The integration tests then run against PostgreSQL with pgvector, in a separate test database that they verify before every connection. A final step checks that the application database was not touched.
- **Secrets.** CI needs no repository secrets. Each run creates random database passwords with characters that need escaping, so every component that handles them is tested. Logs are uploaded only after a failure, with the passwords removed.
- **Merging.** Classic branch protection on `main` requires both checks and an approval from the other contributor ([CONTRIBUTING.md](../CONTRIBUTING.md#merging)).

Source: [`.github/workflows/ci.yml`](../.github/workflows/ci.yml).
