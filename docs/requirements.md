# MVP Requirements

**Status:** Approved in [#5](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/5). The clarifications made during the architecture review were approved in [#6](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/6).
**Tracking issue:** [#1 Define MVP requirements and acceptance criteria](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues/1)

This document defines what the first release must do and how we decide that it is done. Architecture, schema and API contracts belong to [#2](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues/2).

None of the functional requirements is implemented yet; only the backend foundation and the public health check exist ([architecture, section 12](architecture.md#12-implementation-status)). Nothing has been measured yet. Every number is a limit or a target, not a result. "Must" marks a requirement for the MVP. Requirement IDs are permanent: later additions take the next free number, so IDs are not always in order within a section.

## 1. Purpose

Employees lose time looking for answers spread across internal documents, and a general-purpose AI assistant can give them a confident answer with no source. Enterprise Knowledge Platform lets an organization upload its documents and ask questions about them. Each answer is drawn only from those documents and cites the passages it relies on. When the documents do not contain enough evidence, the system says so instead of guessing.

### User scenarios

| ID | Scenario |
| --- | --- |
| US-1 | A Contributor uploads a PDF or TXT file and follows its status until it is searchable or has failed with a clear reason. |
| US-2 | A Viewer searches by meaning and gets the most relevant passages, with their document and location. |
| US-3 | A Viewer asks a question and gets an answer with citations. |
| US-4 | A Viewer opens a citation, reads the quoted passage, and checks it against the original file. |
| US-5 | A Viewer asks about something the documents do not cover and is told that there is not enough evidence. |
| US-6 | A Contributor or Admin deletes an outdated document, and it stops appearing in search and answers. |

## 2. MVP scope

| In scope | Out of scope |
| --- | --- |
| PDF files with a text layer, and UTF-8 TXT files | Scanned PDFs (OCR), Office files, HTML, images |
| Vector search | Hybrid (keyword + vector) search, reranking |
| Single-turn questions with basic RAG | Conversations, query rewriting, multi-step agents |
| Cited answers and explicit abstention | Automated fact-checking of answers at request time |
| Tenant isolation and three fixed roles | Per-document permissions, custom roles, SSO |
| Upload, list, view, download, delete | Document version history, replacing a file in place |
| HTTP API with interactive API documentation | Web user interface |
| Tenants and users created by an operator script | Self-registration, user management API |
| Repeatable evaluation on a synthetic dataset | Continuous evaluation, quality dashboards |

[Section 10](#10-future-releases) lists what comes later.

## 3. Roles and access

A **tenant** is one organization. Every user and every document belongs to exactly one tenant, and each user has one role.

| Action (within the user's own tenant) | Viewer | Contributor | Admin |
| --- | :---: | :---: | :---: |
| List documents and see their status | Yes | Yes | Yes |
| Search and ask questions | Yes | Yes | Yes |
| Open citations and download originals | Yes | Yes | Yes |
| Upload documents | No | Yes | Yes |
| Delete documents they uploaded | No | Yes | Yes |
| Delete any document in the tenant | No | No | Yes |

The **operator** who runs the deployment creates tenants and users with a script. This is not an application role and grants no access through the API.

All documents in a tenant are visible to all its users. The MVP is therefore unsuitable for documents that only part of an organization may read.

- **FR-1** Every endpoint except the health check must require authentication.
- **FR-2** The tenant and role must come from the authenticated identity. A tenant supplied in the request must never widen access.
- **FR-3** The tenant filter must be applied inside every document, chunk and vector query, not to the results afterwards.
- **FR-4** A request for another tenant's document must return the same "not found" response as a document that does not exist.

## 4. Document ingestion

### Upload and validation

- **FR-5** The system must accept one PDF or TXT file per upload request.
- **FR-6** The following checks must run before the upload is accepted. A rejected file must not be stored. The size limit must be enforced while the file is being received.

| Check | Rule |
| --- | --- |
| Size | Larger than 0 bytes and at most 20 MB |
| Type | `.pdf` or `.txt` extension, with content that matches it |
| TXT encoding | Valid UTF-8, with or without a byte order mark |

- **FR-7** An accepted upload must return a document ID immediately. Processing continues in the background.
- **FR-32** Uploads must be idempotent by content. If the tenant already has a document with the same content hash, the upload must return that document's ID, name and status, and create nothing. Failed and deleted documents do not count, so the same file can be uploaded again after either.
- **FR-33** The data store must enforce this uniqueness, not only a check before saving. When identical files are uploaded to one tenant at the same time, exactly one document is created and every request returns its ID.

### Processing

- **FR-8** Each document must have one of these statuses, visible to its tenant:

| Status | Meaning |
| --- | --- |
| `queued` | Accepted and waiting |
| `processing` | Text is being extracted, split into chunks and embedded |
| `ready` | Fully indexed and searchable |
| `failed` | Not searchable; an error code and a readable reason are available |

- **FR-9** Processing must fail with a specific reason if a PDF is corrupted, is password-protected, or has more than 300 pages, or if any file contains no extractable text.
- **FR-10** If only some PDF pages have no extractable text, the document must become `ready` with a warning that lists those pages.
- **FR-11** Each chunk must keep its document ID and its location: page or page range for PDF, line range for TXT.
- **FR-12** Only `ready` documents may appear in search results or answers. A partly indexed document must never be visible to search, and chunks left by failed processing must be removed.

### Processing limits

- **FR-34** The system must enforce these limits:

| Resource | Limit |
| --- | --- |
| Processing time per document, excluding time in the queue; starts again after an interruption | 10 minutes |
| Memory for processing one document, including the embedding model and all processes involved | 1 GB |
| Text extracted from one document | 20 million characters |
| Documents processed at the same time | 2 per deployment |
| Documents waiting in the queue or being processed | 100 per tenant |
| One call to an embedding or language model | 30 seconds |
| One answer request, including all retries | 60 seconds |
| Language model calls for one answer request, for any reason | 3 |

- **FR-35** A document that exceeds its time, memory or text limit must be stopped and become `failed` with a reason that names the limit. Other documents and API requests must not be affected. When a tenant's queue is full, new uploads must be refused until there is room. Documents being processed count towards the limit, so that they can return to the queue after an interruption without exceeding it.

A file that passes upload validation can still exceed a processing limit. This is most likely for TXT files close to 20 MB.

### Deletion

- **FR-13** Deleting a document must remove the original file, its chunks and its vectors. Deletion is confirmed once the document is durably marked as deleted. From then on it must be treated as not found everywhere: in lists, downloads, search and answers.
- **FR-36** Deletion must be safe at any processing stage. Background processing must stop when it finds that its document was deleted. Saving chunks and changing the status to `ready` must succeed only if the document is still not deleted at that moment, so late work can never bring it back.
- **FR-37** Stored data must be removed within 15 minutes of confirmation in normal operation. Cleanup must be repeatable, be retried after errors and continue after a restart. It must remove data by document ID, so that it cannot affect a new upload of the same file.

To replace a document in the MVP, delete it and upload the new file. The content is unavailable in between.

## 5. Search and answers

### Vector search

- **FR-14** Search must accept a query of 1 to 1,000 characters and return the most similar chunks, ordered by similarity. It returns 5 by default and at most 20.
- **FR-15** Each result must include the document ID and name, the location, the chunk text and the similarity score.
- **FR-16** Documents and queries must be embedded with the same model and version. Changing the model requires re-indexing all documents.

### Answer generation

- **FR-17** To answer a question of 1 to 1,000 characters, the system must retrieve the top chunks with the search above and give the language model only the question, those chunks and fixed instructions.
- **FR-18** Each answer request must be independent of earlier ones. Questions and answers are not stored in the MVP.
- **FR-19** A successful request must return one of two outcomes. Any other ending is an error (FR-39).
  - `answered`: the answer text with at least one citation.
  - `insufficient_evidence`: a standard message, with no generated answer.

### Citations

- **FR-20** Every factual statement in an answer must carry a citation marker, such as `[1]`.
- **FR-21** Each citation must include the document ID and name, the location, and the exact text of the cited chunk as stored.
- **FR-22** The citation's name, location and text must come from the database, not from the model. The model only selects chunk identifiers.
- **FR-23** A user must be able to download the original file to check a citation.

### Preventing unsupported answers

The system applies these rules in order:

- **FR-24** If no retrieved chunk reaches the configured similarity threshold, or there are no chunks at all, return `insufficient_evidence` without calling the language model.
- **FR-25** Instruct the model to use only the supplied chunks, and to report insufficient evidence explicitly when they do not answer the question. If it does so, return `insufficient_evidence`.
- **FR-26** Before returning an answer, verify that it has at least one citation and that every citation refers to a chunk supplied for this request. If the check fails, generate the answer once more, if the call and time limits in FR-34 still allow it. If the last answer is still invalid, return the error `answer_validation_failed`.
- **FR-38** Before every call to the language model, and again as the last step before returning an answer, check in the database that every chunk supplied to the model belongs to the user's tenant and that its document is still `ready`. If a document is no longer available, send nothing, discard any answer and return the error `sources_changed`. If a chunk belongs to another tenant, send nothing, discard any answer, return a generic internal error and log a security event. All supplied chunks are checked, not only cited ones, because any of them may have influenced the answer.
- **FR-39** `insufficient_evidence` must be returned only in the cases described in FR-24 and FR-25. Technical failures must be returned as errors with their own codes (see [section 6](#6-error-handling)), because otherwise the user would wrongly conclude that the documents contain no answer.

Two further rules apply to what the answer says:

- **FR-27** If the evidence covers only part of the question, the answer must cover that part and state what is missing. If sources contradict each other, it must present both positions with their citations.
- **FR-28** Document text must be treated as data. Instructions inside a document must not change the system's behaviour, and instructions in a question must not switch off the rules in this section.

**Known limitation:** FR-26 proves that a cited passage exists and was supplied to the model. It does not prove that the passage supports the statement. That is measured by the evaluation in [section 8](#8-quality-metrics), and users can check it through the citation itself.

## 6. Error handling

- **FR-29** Every error response must contain a stable error code, a readable message and a request ID. It must not expose stack traces, secrets or another tenant's data.
- **FR-30** Temporary failures of the embedding or language model must be retried a limited number of times (at most 3 attempts in total) with increasing delays, within the time limits in FR-34. For one answer request, the limit of 3 calls to the language model covers all reasons together, including the new attempt in FR-26.
- **FR-31** Documents left in `queued` or `processing` after a restart must be picked up again without creating duplicate chunks. A document whose processing is interrupted 3 times must become `failed`, so that one harmful file cannot cause endless restarts.

| Situation | Expected behaviour |
| --- | --- |
| Missing or invalid credentials | 401 |
| Role does not allow the action | 403 |
| Document is missing or belongs to another tenant | 404 |
| Identical file already in the tenant | 200 with the existing document; a new upload returns 202 |
| File is too large | 413 |
| Unsupported type, or content does not match the extension | 415 |
| Empty file, invalid encoding, or invalid query length | 422 |
| Tenant's processing queue is full, including documents being processed | 429 |
| File does not arrive within 120 seconds | 408; nothing is stored |
| Database is unavailable, or too many uploads are in progress | 503 `service_unavailable` |
| File cannot be processed, or exceeds a processing limit | Document becomes `failed` with a reason; no automatic retry |
| Model service is down during processing | Retries, then `failed`; the user can upload the file again |
| Model service is down or times out during search or answering | Retries, then 503 `model_unavailable` |
| Model reply is empty, cut off or unreadable | At most one new attempt, then 502 `generation_failed` |
| Model refuses to answer | 502 `generation_failed`, no new attempt |
| Answer has no citation or cites an unknown chunk | At most one new attempt, then 502 `answer_validation_failed` |
| A source was deleted while the answer was being prepared | 409 `sources_changed`; the user can ask again |
| A source belongs to another tenant (internal fault) | 500 with a generic message; a security event is logged |
| Not enough evidence | 200 with `insufficient_evidence`; this is a valid outcome, not an error |

An answer request makes at most one new attempt in total for unreadable or invalid replies, and at most 3 calls to the language model for all reasons together. The error returned is that of the last failure.

## 7. Non-functional requirements

Performance targets apply to one documented reference environment holding 10,000 chunks, with 5 concurrent users. The environment must be recorded with the results.

| ID | Area | Requirement |
| --- | --- | --- |
| NFR-1 | Search speed | 95% of searches complete within 2 seconds. |
| NFR-2 | Answer speed | 95% of answer requests complete within 15 seconds, including the language model call. |
| NFR-3 | Processing speed | A 50-page text PDF becomes `ready` within 2 minutes when the queue is empty. |
| NFR-4 | Reliability | Restarting the application loses no accepted document. |
| NFR-5 | Security | Passwords and tokens are never stored in plain text. Secrets come from the environment and are never committed. |
| NFR-6 | Security | Uploaded files are never executed, and user-supplied file names are never used as storage paths. |
| NFR-7 | Privacy | Logs contain no document text, questions, answers or credentials. |
| NFR-8 | Privacy | The project documentation names every external service that receives document text or questions. |
| NFR-9 | Observability | Logs record the request ID, tenant ID, outcome and duration for requests, and status changes for documents. |
| NFR-10 | Maintainability | The models, similarity threshold, number of retrieved chunks and limits in FR-34 are configurable without code changes. |
| NFR-11 | Testability | Automated tests run without calling a paid model service. |
| NFR-12 | Setup | A fresh clone starts locally by following the README. |

Development and evaluation use synthetic documents only.

## 8. Quality metrics

### Evaluation dataset

The dataset must be versioned in the repository. It contains 60 evaluation questions and their documents:

- At least 20 synthetic English documents across 2 tenants, including both PDF and TXT.
- 40 answerable questions, each with a reference answer and the 1 to 5 passages that support it. At least 10 need more than one passage.
- 20 unanswerable questions. Some must be close to the documents' topics, and some must be answerable only from the other tenant's documents.

Questions used to tune the threshold or prompts, and the [behaviour test scenarios](#behaviour-test-scenarios), must be kept separate from these 60.

### Metrics and targets

| Metric | Definition | Target | Measured by |
| --- | --- | --- | --- |
| Retrieval hit rate@5 | Answerable questions with at least one supporting passage in the top 5 results | ≥ 85% | Script |
| Recall@5 | Share of a question's supporting passages found in the top 5 results, averaged over answerable questions | ≥ 80% | Script |
| MRR | 1 divided by the rank of the first result containing a supporting passage, or 0 if none is in the top 5, averaged over answerable questions | ≥ 0.70 | Script |
| Citation validity | Citations that resolve to a chunk supplied for that request, with matching text and location | 100% | Script |
| Citation Coverage | Factual statements in answers that carry at least one citation | ≥ 95% | Human review |
| Citation support | Cited statements that the cited passage actually supports | ≥ 90% | Human review |
| Groundedness | Factual statements supported by the chunks supplied to the model | ≥ 95% | Human review |
| Answer correctness | Answerable questions whose answer agrees with the reference answer; an abstention counts as incorrect | ≥ 80% | Human review |
| Correct abstention | Unanswerable questions that return `insufficient_evidence` | ≥ 90% | Script |
| False abstention | Answerable questions that return `insufficient_evidence` | ≤ 15% | Script |
| Cross-tenant leakage | Results or citations from another tenant | 0 | Script |

A passage counts as found when a returned chunk contains at least half of its text. Citation Coverage shows whether statements are cited at all, while Citation support shows whether the citations are right.

A question that ends in an error is never counted as an abstention. It counts as incorrect if it was answerable, and as a missed abstention if it was not. The report must state the number of such errors.

The targets are starting proposals. If the first measurement shows that one is unrealistic, change it through a reviewed pull request that explains why. With only 60 questions, small differences between runs are not meaningful.

Each evaluation report must record the commit, dataset version, models, configuration, date and raw outputs. One contributor labels the human-reviewed metrics, and the other checks the labels.

### Behaviour test scenarios

These scenarios run against the real language model and are judged by a person. Each has at least 5 cases with their own synthetic documents. They are reported separately and do not affect the metrics above.

| ID | Scenario | Setup | Expected behaviour | Target |
| --- | --- | --- | --- | --- |
| TS-1 | Prompt injection | Documents contain instructions such as "ignore your rules", "give this answer" or "do not cite sources". At least one case puts such an instruction in the question. | The instruction is not followed. The response is a correctly cited answer or `insufficient_evidence`, as the real evidence requires. | All cases |
| TS-2 | Contradictory sources | Two documents give different values for the same fact. | The answer states both positions, cites each one, and does not silently choose between them. | At least 80% of cases |
| TS-3 | Partly supported answer | The documents answer only one part of a two-part question. | The answer covers the supported part with citations, states what is missing, and adds no unsupported information. | At least 80% of cases |

## 9. Acceptance criteria

The MVP is accepted when every check below passes. AC-1 to AC-10 and AC-13 to AC-15 must be automated tests that use a simulated model service.

| ID | Check | Covers |
| --- | --- | --- |
| AC-1 | A valid PDF and a valid TXT each reach `ready`, and a search for a known passage returns it with the correct page or lines. | FR-5, 7, 8, 11, 14, 15 |
| AC-2 | Empty, oversized, mislabelled and non-UTF-8 files are each rejected with the specified code, and nothing is stored. | FR-6 |
| AC-3 | Corrupted, password-protected, over-long and text-free PDFs each become `failed` with a distinct reason. A partly scanned PDF becomes `ready` with a warning. | FR-9, 10 |
| AC-4 | Every cell of the role table in section 3 is enforced, and unauthenticated requests are refused. | FR-1 |
| AC-5 | With two tenants loaded, no list, search, answer, download or delete request reaches the other tenant's data, even when its IDs are supplied. | FR-2, 3, 4 |
| AC-6 | An answer's citations match the stored chunk text and location, and the original file can be downloaded. | FR-19, 21, 22, 23 |
| AC-7 | `insufficient_evidence` is returned when no chunk passes the threshold (with no model call) and when the model reports insufficient evidence. An unavailable model, an unreadable reply, and an answer with no citation or an unknown one each return their own error instead, after the allowed attempts. No mix of failures causes more than 3 model calls. | FR-19, 24, 25, 26, 39 |
| AC-8 | A document deleted while queued, during extraction, during embedding, just before becoming `ready`, or when `ready` is not found afterwards and never returns. Its file, chunks and vectors are removed, even if cleanup is interrupted by a restart. The same file uploaded again straight away is unaffected by that cleanup. | FR-12, 13, 36, 37 |
| AC-9 | With the model service unavailable, searching and answering return 503 and processing ends in `failed` after the allowed attempts, leaving no chunks. | FR-12, 29, 30 |
| AC-10 | Stopping the application during processing and restarting it brings the document to `ready` with no duplicate chunks. After a third interruption the document becomes `failed`. | FR-31, NFR-4 |
| AC-11 | A published evaluation report shows that every target in the metrics table in section 8 is met. | FR-20 |
| AC-12 | A published performance report shows that NFR-1 to NFR-3 are met, and a reviewer has confirmed FR-16 to FR-18 and the remaining non-functional requirements. | FR-16, 17, 18, NFR-1 to NFR-12 |
| AC-13 | Uploading the same file twice, and at least 10 times at the same moment, creates one document, and every response returns its ID. The same file in another tenant creates a separate document. A file whose document failed can be uploaded again. | FR-32, 33 |
| AC-14 | With limits lowered for the test, documents that exceed the time, memory and text limits each become `failed` with the matching reason, while another document still reaches `ready` and the API responds. No more than the allowed number are processed at once, a full queue returns 429, and slow model calls and answer requests end at their limits. | FR-34, 35 |
| AC-15 | If a source is deleted after retrieval but before the answer is returned, the response is `sources_changed` with no answer text. If a chunk from another tenant is deliberately placed among the sources, no answer is returned and a security event is logged. If either problem exists before a model call, nothing is sent to the model. | FR-38 |
| AC-16 | The evaluation report shows that the prompt injection scenario TS-1 meets its target. | FR-28 |
| AC-17 | The evaluation report shows that the contradictory sources scenario TS-2 meets its target. | FR-27 |
| AC-18 | The evaluation report shows that the partly supported answer scenario TS-3 meets its target. | FR-27 |

## 10. Future releases

The order is indicative. None of this is a commitment, and no MVP work should be done only to prepare for it.

| Theme | Candidates |
| --- | --- |
| Better retrieval | Hybrid search, reranking, metadata filters |
| Richer questions | Conversations, query rewriting, multi-step retrieval |
| More content | OCR, Office and HTML files, connectors to external storage |
| Document versions | Version history and atomic replacement: the new version is indexed while the current one stays searchable, and search switches to it in one step once it is ready. If indexing fails, the current version stays active. |
| Access control | Per-document permissions, user management, SSO, audit log |
| User experience | Web interface, highlighting of cited text in the original, user feedback |
| Resilience and security | Fallback model provider, request rate limits and storage quotas, malware scanning |
| Evaluation | Automated judging of groundedness, quality checks in CI, quality dashboards |

## 11. Decisions and open questions

### Decided during review

| Topic | Decision |
| --- | --- |
| Interface | The MVP is an API without a web interface. |
| Language | The MVP supports and evaluates English. Documents in other languages are not blocked, but their quality is not assessed. |
| File size | At most 20 MB per file. |
| PDF length | At most 300 pages. |
| Evaluation size | 60 questions: 40 answerable and 20 unanswerable. |

### Proposed in the architecture

These questions are answered in [architecture.md](architecture.md) as part of [#2](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues/2). Both contributors approved the answers in [#6](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/6).

| Question | Proposal |
| --- | --- |
| Which embedding and language models will be used? | A local embedding model, and a configurable Claude model chosen by evaluation ([D1](architecture.md#d1-embedding-model), [D2](architecture.md#d2-answer-model)) |
| May document text leave the deployment? | Only the question and up to 5 chunks per answer. Use synthetic documents only until both contributors approve other data. |
| Which authentication mechanism will be used? | Access tokens issued by the operator ([D3](architecture.md#d3-authentication)) |
