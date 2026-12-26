# Enterprise-Knowledge-Platform
Enterprise knowledge management platform with AI-powered document analysis, hybrid search, RAG, source-grounded responses, role-based access control, automated quality evaluation, and fault-tolerant document processing.

## Project status

Early development. The backend foundation is in place; the capabilities described above are planned, not yet implemented or benchmarked.

## Architecture and planning

- [Editable architecture board (Miro)](https://miro.com/app/board/uXjVED5vou8=/)
- [Development backlog](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues)

## Initial scope

The MVP will focus on PDF and text ingestion, tenant-aware retrieval, source-grounded answers and evaluation. Hybrid retrieval, advanced query orchestration, resilience, and security hardening will be introduced incrementally.

## Local setup

The backend currently contains only its foundation: the application skeleton, configuration and a health check.

### Run with Docker

Requires Docker with Compose v2.

```bash
cp .env.example .env
docker compose up --build --detach --wait
curl http://127.0.0.1:8000/health
```

The last command prints `{"status":"ok"}`. If the API cannot reach the database, the response is 503 with `{"status":"unavailable"}`. The interactive API documentation is at <http://127.0.0.1:8000/docs>.

If a port is already in use, change `API_PORT` or `POSTGRES_PORT` in `.env`. Both ports are published on `127.0.0.1` only.

```bash
docker compose logs --follow api   # show the API log
docker compose down                # stop and keep the data
docker compose down --volumes      # stop and delete the data
```

### Run the tests

All tests, including those that need PostgreSQL:

```bash
docker compose run --rm --build test
```

Linter, formatting and type checks:

```bash
docker compose run --rm --build --no-deps test sh -c "ruff check --no-cache . && ruff format --no-cache --check . && mypy --cache-dir=/dev/null"
```

### Develop without rebuilding the image

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/getting-started/installation/). Only the database runs in Docker.

```bash
docker compose stop api            # free the API port if the container is running
docker compose up --detach --wait db
cd backend
uv sync
uv run --env-file ../.env uvicorn --factory app.main:create_app --reload
```

In `backend/`:

```bash
uv run pytest                              # fast tests, no database
uv run --env-file ../.env pytest -m ""     # all tests
uv run ruff check . && uv run ruff format --check .
uv run mypy                                # strict type check of app/
```

Dependencies are declared in `backend/pyproject.toml`, and `backend/uv.lock` pins their exact versions. Change them with `uv add` or `uv remove`, and commit both files.

### Configuration

Settings come from environment variables. [.env.example](.env.example) lists them all. The API does not start if `POSTGRES_DB`, `POSTGRES_USER` or `POSTGRES_PASSWORD` is missing.

### Structure

```text
backend/
  app/
    main.py        application factory
    config.py      settings from the environment
    database.py    PostgreSQL connectivity
    api/           HTTP endpoints
  tests/           fast tests; integration/ needs PostgreSQL
  Dockerfile       runtime and test images
compose.yaml       database, API and test runner
```

## Development workflow

Track work in issues, implement changes in feature branches, submit pull requests with tests, and request peer review before merging. [CONTRIBUTING.md](CONTRIBUTING.md) describes the process, the CI checks and the review rules. Use synthetic documents for development and evaluation; never commit credentials or confidential data.
