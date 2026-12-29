# MVP API

**Status:** Approved in [#6](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/pull/6). Only [`GET /health`](#health) is implemented; the other endpoints are not implemented yet.
**Tracking issue:** [#2 Design initial architecture and data model](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues/2)

This document is the HTTP contract of the MVP. The reasons behind it are in [architecture.md](architecture.md). FR numbers refer to the [requirements](requirements.md). All values in the examples are invented.

## Conventions

- Requests and responses use JSON in UTF-8, except for file upload and download.
- All paths except `/health` start with `/v1`.
- IDs are UUIDs. Times are UTC in ISO 8601 format.
- Every response has an `X-Request-ID` header, created by the server. Errors repeat it in the body.
- Unknown fields in a JSON request are rejected with 422. This includes attempts to send a tenant ID.
- Clients must ignore response fields they do not know, because fields may be added.

## Authentication and roles

Every endpoint except `GET /health` requires an access token:

```http
Authorization: Bearer ekp_<random value>
```

The operator issues tokens with a script, and each is shown only once. The token determines the user, tenant and role. A missing, unknown, expired or revoked token, or one of a disabled user, always gives the same 401 response.

| Endpoint | Viewer | Contributor | Admin |
| --- | :---: | :---: | :---: |
| `GET /health` | Public | Public | Public |
| `GET /v1/documents` | Yes | Yes | Yes |
| `GET /v1/documents/{id}` | Yes | Yes | Yes |
| `GET /v1/documents/{id}/file` | Yes | Yes | Yes |
| `POST /v1/documents` | No | Yes | Yes |
| `DELETE /v1/documents/{id}` | No | Own uploads | Any in the tenant |
| `POST /v1/search` | Yes | Yes | Yes |
| `POST /v1/answers` | Yes | Yes | Yes |

A document that belongs to another tenant, was deleted or never existed gives the same 404 response (FR-4).

## Documents

### The document object

```json
{
  "id": "7b1f3c52-0c3e-4f0e-9d43-6a5f2f1f8c10",
  "name": "travel-policy.pdf",
  "format": "pdf",
  "size_bytes": 482133,
  "status": "ready",
  "failure": null,
  "warnings": [
    {
      "code": "pages_without_text",
      "message": "Some pages have no readable text and cannot be searched.",
      "pages": [4, 5]
    }
  ],
  "uploaded_by": "c0a8e7de-5a0b-4b53-8f6f-0a5f1c1de001",
  "created_at": "2026-12-14T09:30:00Z",
  "finished_at": "2026-12-14T09:30:41Z"
}
```

- `status` is `queued`, `processing`, `ready` or `failed`.
- `failure` is filled only when `status` is `failed`: `{"code": "pdf_password_protected", "message": "The PDF is protected by a password."}`.
- `finished_at` is the time when the document became `ready` or `failed`, and is null until then.

### Upload a document

`POST /v1/documents` with `multipart/form-data` and one part named `file`.

```bash
curl -X POST "$BASE_URL/v1/documents" \
  -H "Authorization: Bearer $TOKEN" \
  -F "file=@travel-policy.pdf"
```

| Response | Meaning |
| --- | --- |
| 202 | A new document was accepted and is `queued` |
| 200 | The tenant already has this file. The existing document is returned unchanged, with its original name |

Both return the document object and a `Location` header with the document's path.

**Safe retries.** A client that gets no response can send the same file again. It receives the same document and never creates a second one. No idempotency key is needed, because the file content is the key (FR-32). Documents that failed or were deleted do not count, so uploading the same file then creates a new document.

Checks run in this order: token, role, size, file name, type, encoding, existing document, queue limit. Because of this order, a file that already exists returns 200 even when the queue is full.

| Check | Rule | Error |
| --- | --- | --- |
| Size | At most 20,000,000 bytes, checked while receiving | 413 `file_too_large` |
| Size | Not empty | 422 `empty_file` |
| Name | 1 to 255 characters after control characters and any path are removed | 422 `invalid_request` |
| Type | The name ends in `.pdf` and the content has a PDF header, or it ends in `.txt` and the content has no PDF header and no NUL characters | 415 `unsupported_file_type` |
| Encoding | TXT is valid UTF-8 | 422 `invalid_encoding` |
| Queue | Fewer than 100 documents of the tenant are waiting or being processed | 429 `queue_full` |

Documents being processed count towards the queue limit because they may have to return to the queue after an interruption.

The whole file must arrive within 120 seconds. Otherwise the API returns 408 `upload_timeout` and stores nothing.

The content type sent by the client is ignored.

### List documents

`GET /v1/documents` returns the newest first, in every status.

| Parameter | Rule |
| --- | --- |
| `status` | Optional; one of the four statuses |
| `limit` | Optional; 1 to 100, default 50 |
| `cursor` | Optional; `next_cursor` from the previous page |

```json
{
  "items": [],
  "next_cursor": null
}
```

`items` contains document objects. `next_cursor` is null on the last page.

### Get a document

`GET /v1/documents/{id}` returns 200 with the document object. Clients use it to follow processing; once every 2 seconds or slower is enough.

### Download the original file

`GET /v1/documents/{id}/file` returns 200 with the unchanged file in any status, so users can check citations (FR-23).

The response uses `application/pdf` or `text/plain; charset=utf-8`, together with `Content-Disposition: attachment`, `X-Content-Type-Options: nosniff` and `Cache-Control: no-store`. A browser therefore saves the file and does not run or display it.

### Delete a document

`DELETE /v1/documents/{id}` returns 204 with no body.

After this response, the document is not found anywhere, even if it was being processed. Stored data is removed within 15 minutes in normal operation. A repeated request returns 404, which a client can treat as "already deleted".

## Search

`POST /v1/search`

The query is in the body, not the URL, so that it does not appear in proxy logs.

```json
{
  "query": "Who approves business travel?",
  "limit": 5
}
```

| Field | Rule |
| --- | --- |
| `query` | Required; 1 to 1,000 characters after surrounding spaces are removed |
| `limit` | Optional; 1 to 20, default 5 |

Response 200, ordered by score:

```json
{
  "results": [
    {
      "document_id": "7b1f3c52-0c3e-4f0e-9d43-6a5f2f1f8c10",
      "document_name": "travel-policy.pdf",
      "location": { "type": "pages", "start": 2, "end": 2 },
      "text": "Business travel must be approved by the employee's manager.",
      "score": 0.83
    }
  ]
}
```

- `location.type` is `pages` for PDF and `lines` for TXT. Numbers start at 1.
- `score` is cosine similarity. It is useful for ordering results of one query, but is not a probability.
- Search does not apply the answer threshold, so it can return weak matches. `results` is empty only if the tenant has no searchable documents.

## Answers

`POST /v1/answers`

```json
{
  "question": "Who approves business travel, and is there a spending limit?"
}
```

`question` is required and has 1 to 1,000 characters after surrounding spaces are removed. Each request is independent of earlier ones.

### Outcome `answered`

Response 200:

```json
{
  "outcome": "answered",
  "answer": "Business travel must be approved by the employee's manager [1]. The documents do not state a spending limit.",
  "missing_information": "The documents do not state a spending limit.",
  "citations": [
    {
      "number": 1,
      "document_id": "7b1f3c52-0c3e-4f0e-9d43-6a5f2f1f8c10",
      "document_name": "travel-policy.pdf",
      "location": { "type": "pages", "start": 2, "end": 2 },
      "text": "Business travel must be approved by the employee's manager."
    }
  ]
}
```

- `citations` is never empty. `number` matches the markers in `answer`.
- `text` is the full cited chunk, exactly as stored. The example is shortened.
- `missing_information` says which part of the question the documents do not cover. It is also included at the end of `answer`, and is null when nothing is missing.

### Outcome `insufficient_evidence`

Response 200:

```json
{
  "outcome": "insufficient_evidence",
  "message": "The available documents do not contain enough information to answer this question."
}
```

This is a normal result and means one of two things: no chunk was similar enough to the question, or the model reported that the chunks do not answer it. Technical problems are always returned as errors (FR-39).

### Source checks

The API checks that every chunk it uses belongs to the caller's tenant and is still available, both before anything is sent to the language model and before an answer is returned (FR-38).

- If a source was deleted, the response is 409 `sources_changed`. The client can ask again at once.
- If a source belongs to another tenant, which would be an internal fault, the response is 500 `internal_error` with no further details.

In both cases, the response contains no answer text.

### Timing and retries

- One deadline of 60 seconds covers the whole request. Clients should use a slightly longer timeout.
- Within it, the server calls the language model at most 3 times in total, whatever the reason. At most one of these calls is a new attempt after an unreadable reply or invalid citations.
- Clients should not repeat a failed request automatically more than once, because each request has its own budget and cost.
- Answers are not streamed, because they must be checked before any text is shown.

The language model is chosen by the deployment. A request cannot select it, and a `model` field is rejected like any other unknown field.

## Health

`GET /health` returns 200 with `{"status": "ok"}` if the API can reach its database and run a query within 3 seconds, and otherwise 503 with `{"status": "unavailable"}`. It needs no token, does not call the Claude API and reveals no other details. This endpoint is already implemented.

## Errors

Every error from `/v1` has the same form:

```json
{
  "error": {
    "code": "queue_full",
    "message": "Too many documents are waiting to be processed. Try again later.",
    "request_id": "0f6f2f3e-7f0e-4f0a-9a53-0d8d3c1c7b11"
  }
}
```

Programs should use `code`; the wording of `message` may change. For `invalid_request`, the error also has a `fields` list with the name and problem of each invalid field. It never repeats the submitted value. The framework's default validation errors are replaced by this form.

| HTTP | Code | When | Retry? |
| --- | --- | --- | --- |
| 401 | `unauthorized` | Token is missing or not valid | No |
| 403 | `forbidden` | Role does not allow the action | No |
| 404 | `not_found` | Document or path does not exist for this tenant | No |
| 405 | `method_not_allowed` | Method is not supported on this path | No |
| 408 | `upload_timeout` | The file did not arrive within 120 seconds | Yes |
| 409 | `sources_changed` | A source was deleted while the answer was prepared | Yes, at once |
| 413 | `file_too_large` | File is over the size limit | No |
| 415 | `unsupported_file_type` | Not PDF or TXT, or the content does not match the name | No |
| 422 | `empty_file` | File has no content | No |
| 422 | `invalid_encoding` | TXT is not valid UTF-8 | No |
| 422 | `invalid_request` | Other invalid input, such as a question that is too long | No |
| 429 | `queue_full` | 100 documents of the tenant are waiting or being processed | Later |
| 500 | `internal_error` | Unexpected fault, including a source from another tenant | Report it |
| 502 | `generation_failed` | The model refused, or its last reply was cut off or unreadable | Once, unless the model refused |
| 502 | `answer_validation_failed` | The last answer had missing or invalid citations | Once |
| 503 | `model_unavailable` | Embedding or language model is down or not configured, or the 60-second deadline passed | Later |
| 503 | `service_unavailable` | Database is unavailable or too slow, or too many uploads are in progress | Later |

The code describes the last failure before the call budget or the deadline was used up. The server has already retried temporary failures within that budget. Responses with 429 or 503 include a `Retry-After` header.

### Document failure codes

These appear in `failure.code` of a document. The upload itself succeeded, so they are not HTTP errors.

| Code | Meaning | What the user can do |
| --- | --- | --- |
| `pdf_corrupted` | The PDF cannot be read | Repair or export it again |
| `pdf_password_protected` | A password is needed to open the PDF | Remove the password |
| `pdf_too_many_pages` | The PDF has more than 300 pages | Split it |
| `no_extractable_text` | The file contains no readable text, for example only scans | Provide a version with text |
| `time_limit_exceeded` | Reading, splitting, embedding and saving took more than 10 minutes | Split the file |
| `memory_limit_exceeded` | Processing, including the embedding model, needed more than 1 GB of memory | Split or simplify the file |
| `text_limit_exceeded` | The file contains more than 20 million characters | Split the file |
| `embedding_unavailable` | The embedding model failed or stopped responding 3 times | Upload it again later |
| `processing_interrupted` | Processing was interrupted 3 times | Upload it again; report it if it repeats |
| `internal_error` | Unexpected fault | Report it |

## Interactive documentation

FastAPI generates an OpenAPI description at `/openapi.json` and an interactive page at `/docs`. The setting `API_DOCS_ENABLED` enables both. They are off by default because they cannot require a token when opened in a browser (FR-1), and `.env.example` turns them on for local development. ReDoc is not served. They contain no tenant data, and requests sent from the page still need a token.
