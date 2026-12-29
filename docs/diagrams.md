# Architecture Diagrams

**Status:** Drawn from the approved [requirements](requirements.md) ([#5](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/5)) and the approved [architecture](architecture.md), [data model](data-model.md) and [API](api.md) ([#6](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/6)). They show the state after [#11](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/11).
**Tracking issue:** [#10 Create and align architecture diagrams with MVP documentation](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues/10)

These six diagrams give an overview of the MVP. They add no decisions of their own: if a diagram and a document disagree, the document is right and the diagram must be fixed.

| Colour | Meaning |
| --- | --- |
| Green | Implemented: merged into `main` |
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

```mermaid
flowchart LR
    client(["API client"])
    operator(["Operator<br/>trusted person"])

    subgraph apiSvc["API service"]
        direction TB
        endpoints["Endpoints /v1<br/>documents · search · answers"]
        qembed["Query embedding<br/>subprocess"]
        health["GET /health"]
        endpoints <--> qembed
    end

    subgraph workerSvc["Worker service · 2 containers"]
        direction TB
        supervisor["Supervisor<br/>queue · leases · publishing"]
        pipeline["Pipeline subprocess<br/>extract · split · embed<br/>no credentials"]
        supervisor <-->|"file in, chunks out"| pipeline
    end

    subgraph opsJobs["Operations"]
        direction TB
        cli["Operator script<br/>tenants · users · tokens"]
        migrate["Migration job<br/>Alembic"]
    end

    db[("PostgreSQL 17<br/>+ pgvector 0.8.7<br/>one database")]
    claude(["Claude API"])

    client -->|"HTTPS · bearer token"| endpoints
    client -->|"public"| health
    operator --> cli
    endpoints -->|ekp_api| db
    health -->|ekp_api| db
    endpoints -->|"question + up to 5 chunks"| claude
    supervisor -->|ekp_worker| db
    cli -->|ekp_operator| db
    migrate -->|ekp_owner| db

    classDef done fill:#dcfce7,stroke:#15803d,color:#14532d
    classDef planned fill:#fef9c3,stroke:#a16207,color:#713f12
    classDef outside fill:#dbeafe,stroke:#1d4ed8,color:#1e3a8a
    classDef group fill:transparent,stroke:#94a3b8,stroke-dasharray:4 3
    class health,migrate,db done
    class endpoints,qembed,supervisor,pipeline,cli planned
    class client,operator,claude outside
    class apiSvc,workerSvc,opsJobs group
```

The system is a modular monolith: one codebase and one container image, run as an API service and a worker service. One PostgreSQL database holds all state, so uploading, publishing and deleting are each a single transaction.

- **API service.** Authenticates every request except `GET /health`. It accepts uploads, lists and deletes documents, and runs search and answers. Questions are embedded in a subprocess that can be restarted if it hangs. Only the health check exists today.
- **Worker service.** Two containers, each processing one document at a time. Only the supervisor connects to the database: it takes documents from the queue and publishes results. The pipeline subprocess parses and embeds the untrusted file. It receives the file from the supervisor and returns chunks, with no credentials and no database connection.
- **Operations.** The migration job applies the Alembic migrations as `ekp_owner`, the role that owns the tables and functions. So far there is only an empty baseline migration. The operator script will create tenants, users and tokens. The operator is a trusted person, because they can issue a token for any tenant's user.
- **PostgreSQL.** Will hold users, original files, the queue, chunks and vectors. The database, the `vector` extension and the roles `ekp_owner` and `ekp_api` exist. The tables, Row-Level Security, functions and the roles `ekp_worker` and `ekp_operator` are planned. No role is a superuser or has `BYPASSRLS`. RLS binds the roles of the running services; `ekp_owner` is not bound, as [diagram 5](#5-security-and-tenant-isolation) explains.
- **Claude API.** The only external service. It receives the question and at most 5 chunks per answer. Indexing and search send nothing outside the deployment.

Sources: [architecture, sections 1 and 2](architecture.md#1-overview), [database roles](data-model.md#database-roles).

## 2. Document ingestion

```mermaid
flowchart LR
    upload(["POST /v1/documents"])

    subgraph receive["1 · API receives the file"]
        direction TB
        token{"Valid token?"}
        role{"Role may<br/>upload?"}
        checks{"Size, name, type,<br/>encoding valid?"}
        hash["SHA-256 of<br/>the content"]
        r401["401 unauthorized"]
        r403["403 forbidden"]
        rejected["408 · 413 · 415 · 422<br/>nothing stored"]
        token -->|Yes| role
        token -->|No| r401
        role -->|Yes| checks
        role -->|No| r403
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
    class token,role,checks,hash,dup,quota,insert,lease,run,verify,publish planned
    class upload outside
    class r401,r403,rejected,existing,full,accepted,ready,discarded result
    class receive,accept,process group
```

- **Receive.** The API checks the token and the role before it reads the body. A missing, unknown, expired or revoked token gets 401. A viewer, whose role cannot upload, gets 403. Size is counted while the file arrives. A file over 20 MB gets 413, and a file that takes over 120 seconds gets 408. A wrong type gets 415, and an empty file, an invalid name or invalid UTF-8 gets 422. Nothing is stored in any of these cases.
- **Accept.** The document row with status `queued` is also its queue entry, so a stored file always has a queue entry. If the tenant already has the same file, the API returns the existing document, so retries are safe. Documents being processed count towards the limit of 100, so an interrupted document can always return to the queue.
- **Process.** The supervisor takes the oldest queued document with a lease. A heartbeat every 15 seconds keeps the lease, but never past the 10-minute deadline. The subprocess splits the text into chunks of at most 400 tokens and embeds them in batches of 32. The supervisor treats its output as untrusted.
- **Publish.** One transaction writes all chunks and sets `ready`, but only while the lease is valid and the document is not deleted. A failed or interrupted document therefore never leaves partial chunks.

Sources: [architecture, section 3](architecture.md#3-document-processing), [upload contract](api.md#upload-a-document), [errors](api.md#errors).

## 3. RAG pipeline

```mermaid
flowchart LR
    question(["POST /v1/answers<br/>60-second deadline"])

    subgraph retrieve["1 · Retrieval"]
        direction TB
        embed["Embed the question<br/>local model"]
        search["Exact cosine search<br/>top 5 · own tenant"]
        threshold{"Any chunk above<br/>the threshold?"}
        selected["Chunks above<br/>the threshold"]
        noEvidence["200<br/>insufficient_evidence"]
        embed --> search --> threshold
        threshold -->|Yes| selected
        threshold -->|No| noEvidence
    end

    subgraph generate["2 · Generation · at most 3 calls"]
        direction TB
        check1{"Source check 1"}
        llmCall["Call Claude<br/>structured output"]
        usable{"Reply usable?"}
        reply["Usable reply"]
        changed1["409 sources_changed<br/>nothing sent"]
        foreign1["500 internal_error<br/>security event<br/>nothing sent"]
        failed["502 or 503<br/>by the last failure"]
        check1 -->|"All ok"| llmCall --> usable
        check1 -->|Deleted| changed1
        check1 -->|"Other tenant"| foreign1
        usable -->|Yes| reply
        usable -->|"No, a retry fits"| check1
        usable -->|"No, budget spent"| failed
    end

    subgraph verify["3 · Verification"]
        direction TB
        evidence{"Enough evidence<br/>in the reply?"}
        check2{"Source check 2"}
        modelNoEvidence["200<br/>insufficient_evidence"]
        answered["200 answered<br/>with citations"]
        changed2["409 sources_changed<br/>answer discarded"]
        foreign2["500 internal_error<br/>security event<br/>answer discarded"]
        evidence -->|Yes| check2
        evidence -->|No| modelNoEvidence
        check2 -->|"All ok"| answered
        check2 -->|Deleted| changed2
        check2 -->|"Other tenant"| foreign2
    end

    question --> retrieve
    retrieve --> generate
    generate --> verify

    classDef planned fill:#fef9c3,stroke:#a16207,color:#713f12
    classDef outside fill:#dbeafe,stroke:#1d4ed8,color:#1e3a8a
    classDef result fill:#f8fafc,stroke:#64748b,color:#1e293b
    classDef group fill:transparent,stroke:#94a3b8,stroke-dasharray:4 3
    class embed,search,threshold,selected,check1,llmCall,usable,reply,evidence,check2 planned
    class question outside
    class noEvidence,changed1,foreign1,failed,modelNoEvidence,answered,changed2,foreign2 result
    class retrieve,generate,verify group
```

- **Retrieval.** The question is embedded with the same local model as the documents, `BAAI/bge-small-en-v1.5`. PostgreSQL compares it with every searchable chunk of the tenant. There is no approximate index, so no result is lost. Only chunks above the calibrated threshold go to the model. `POST /v1/search` runs the same retrieval without the threshold and returns the chunks directly.
- **Source checks.** `check_sources` sorts every supplied chunk into one of three groups, and the two problems are handled differently:
  - **Ok:** the chunk belongs to the tenant and is still available.
  - **Deleted:** the source changed while the request ran. The result is 409 `sources_changed`, and the client can ask again at once.
  - **Other tenant:** this would break tenant isolation and can only come from an internal fault. The result is 500 `internal_error`, with a security event and no details.

  Source check 1 runs before every call, including repeated ones, so deleted or foreign content is never sent outside. Source check 2 runs after the reply and before anything is returned. If the database cannot be reached for a check, the request fails with 503, and nothing is sent or returned.
- **Generation.** The model receives the chunks as data and replies in a fixed JSON schema with numbered sources. A reply is usable if the call succeeded, the reply follows the schema and every citation refers to a supplied chunk. One deadline and one budget of 3 calls cover the whole request. At most one of those calls repeats an unreadable reply or invalid citations.
- **Results.** `insufficient_evidence` is a normal result, not an error. If the model itself reports insufficient evidence, the second check is skipped, because the reply contains no document content. Technical problems are always errors: `model_unavailable` (503), or `generation_failed` or `answer_validation_failed` (502), depending on the last failure. The API builds citations from the database, never from the model's text.

Sources: [architecture, section 5](architecture.md#5-search-and-answers), [answers contract](api.md#answers).

## 4. Document lifecycle

```mermaid
flowchart LR
    subgraph statuses["Status of an active document"]
        direction LR
        start(("upload"))
        queued(["queued"])
        processing(["processing"])
        interrupted{"Interruption<br/>count?"}
        ready(["ready"])
        failed(["failed"])
        start -->|"accepted"| queued
        queued -->|"lease taken"| processing
        processing -->|"chunks published"| ready
        processing -->|"permanent error<br/>or limit exceeded"| failed
        processing -->|"interrupted"| interrupted
        interrupted -->|"1st or 2nd"| queued
        interrupted -->|"3rd"| failed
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
- **Interruptions.** An expired lease, a crash or a normal stop of the worker interrupts processing. The first and second interruption return the document to the queue, where it starts again from the beginning. The third fails it. A document that reaches its 10-minute deadline fails with `time_limit_exceeded`.
- **Failures.** Invalid, unreadable or over-limit files fail at once with a specific code. Embedding errors are tried at most 3 times within the same 10 minutes.
- **Re-indexing** (dashed). After a change of embedding model, the operator script returns `ready` documents to the queue. This happens in a maintenance window while the API is stopped.
- **Deletion** is a marker, not a status, and can be set in any status. The document disappears from every read at once and cannot be restored. A cleanup task runs every minute. It removes the row, its file and its chunks once no valid lease remains.

Sources: [architecture, sections 3, 4 and 7](architecture.md#processing), [concurrent operations](data-model.md#concurrent-operations).

## 5. Security and tenant isolation

```mermaid
flowchart LR
    request(["Request<br/>bearer token"])
    operator(["Operator script<br/>ekp_operator · trusted"])

    subgraph ownerPath["Outside the request path"]
        direction TB
        owner["ekp_owner<br/>migration job only<br/>owns tables and functions"]
        definer["SECURITY DEFINER functions<br/>authenticate · check_sources<br/>claim_document · purge"]
        owner -->|"creates and owns"| definer
    end

    subgraph identity["1 · Identity"]
        direction TB
        lookup["authenticate()<br/>token hash lookup"]
        context["Tenant, user and role<br/>from the token"]
        lookup --> context
    end

    subgraph filter["2 · Query filter"]
        direction TB
        tx["tenant_transaction()<br/>transaction-local tenant"]
        query["tenant_id condition<br/>in every query"]
        tx --> query
    end

    subgraph database["PostgreSQL · roles ekp_api, ekp_worker"]
        direction TB
        rls["3 · Row-Level Security<br/>only rows of the tenant<br/>in the transaction"]
        rows["Rows of one tenant"]
        fk["4 · Composite foreign keys<br/>a write cannot link two tenants"]
        rls -->|reads| rows
        rls -->|writes| fk
    end

    request --> identity
    operator -.->|"issues tokens"| identity
    ownerPath -.->|"authenticate() runs<br/>with owner rights"| identity
    identity -->|"tenant from the token"| filter
    filter -->|"reads and writes"| database

    classDef done fill:#dcfce7,stroke:#15803d,color:#14532d
    classDef planned fill:#fef9c3,stroke:#a16207,color:#713f12
    classDef outside fill:#dbeafe,stroke:#1d4ed8,color:#1e3a8a
    classDef result fill:#f8fafc,stroke:#64748b,color:#1e293b
    classDef group fill:transparent,stroke:#94a3b8,stroke-dasharray:4 3
    class owner done
    class lookup,context,tx,query,rls,fk,definer,operator planned
    class request outside
    class rows result
    class identity,filter,database,ownerPath group
```

Four layers protect tenant data on the request path, and each still works if the one before it fails.

1. **Identity.** The tenant comes only from the token lookup, never from the request. A token holds 256 random bits, only its hash is stored, and revocation takes effect on the next request.
2. **Query filter.** Code reaches tenant data only through `tenant_transaction()`, which sets the tenant for one transaction. The setting cannot outlive the transaction on a pooled connection. Every query also filters by `tenant_id`.
3. **Row-Level Security.** PostgreSQL shows `ekp_api` and `ekp_worker` only the rows of the tenant set in the transaction, even if a query forgets the filter. It also rejects writes for another tenant. Without a tenant, reads find nothing and writes are rejected.
4. **Constraints.** Composite foreign keys apply to writes, not reads. They make it impossible to attach a file or chunk to another tenant's document, or to record an uploader from another tenant.

**The table owner and RLS.** `ekp_owner` has the attribute `NOBYPASSRLS`, but PostgreSQL does not apply RLS to the owner of a table. This is intended. A few operations must see more than one tenant: authentication, before the tenant is known; the shared queue; recovery and cleanup for all tenants; and the source check, which must recognise another tenant's chunk. Each is a fixed function with `SECURITY DEFINER`, so it runs with the owner's rights. Only the role named for it may call it, and none returns file content, chunk text or document names. No service logs in as `ekp_owner`; only the migration job does.

**Limits of the model.**

- RLS protects against programming mistakes. It does not stop an attacker who can run arbitrary SQL as `ekp_api`, because such an attacker could also change the tenant setting. Parameterized queries therefore remain essential.
- The operator role manages tenants, users and tokens and cannot read documents, files or chunks. It can issue a token for any tenant's user, though, so the operator remains a trusted person.
- Not shown: the pipeline subprocess receives no credentials, and Claude receives only chunks that passed the source check ([diagram 3](#3-rag-pipeline)).

Today only `ekp_owner` and `ekp_api` exist. The tables, policies, functions and the other two roles are added by later tasks.

Sources: [tenant isolation](data-model.md#tenant-isolation), [database roles](data-model.md#database-roles), [functions that work across tenants](data-model.md#functions-that-work-across-tenants), [architecture, section 8](architecture.md#8-security-and-privacy).

## 6. Continuous integration

```mermaid
flowchart LR
    trigger(["Pull request<br/>push to main<br/>manual run"])

    subgraph ci["GitHub Actions · automated checks"]
        direction TB
        subgraph code["Lint, types and unit tests"]
            direction LR
            sync["uv sync --locked"] --> static["Ruff · mypy strict"] --> unit["Unit tests"]
        end
        subgraph containers["Containers and integration tests"]
            direction LR
            up["Build images<br/>start PostgreSQL"] --> mig["Migrate twice<br/>check head"] --> api["Start API<br/>GET /health"] --> integ["Integration tests<br/>test database"] --> after["Application database<br/>at head · /health"]
        end
    end

    reviewer(["Other contributor"])

    subgraph protection["Branch protection on main"]
        direction TB
        checks{"Both checks<br/>green?"}
        approval{"Approved?"}
    end

    blockedChecks["Merge blocked"]
    merge(["Merge"])
    blockedReview["Merge blocked"]

    trigger --> ci
    ci --> checks
    reviewer -->|"review"| approval
    checks -->|No| blockedChecks
    checks -->|Yes| merge
    approval -->|Yes| merge
    approval -->|No| blockedReview

    classDef done fill:#dcfce7,stroke:#15803d,color:#14532d
    classDef outside fill:#dbeafe,stroke:#1d4ed8,color:#1e3a8a
    classDef result fill:#f8fafc,stroke:#64748b,color:#1e293b
    classDef group fill:transparent,stroke:#94a3b8,stroke-dasharray:4 3
    class sync,static,unit,up,mig,api,integ,after,checks,approval done
    class trigger,reviewer outside
    class merge,blockedChecks,blockedReview result
    class ci,code,containers,protection group
```

Both jobs run on every pull request, on every push to `main` and on demand. A new push to a pull request cancels the previous run.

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
- **Merging.** Merging is decided in two separate steps. CI produces the two checks automatically. A person, the other contributor, gives the approval. Classic branch protection on `main` requires both ([CONTRIBUTING.md](../CONTRIBUTING.md#merging)).

Source: [`.github/workflows/ci.yml`](../.github/workflows/ci.yml).
