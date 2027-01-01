# Enterprise-Knowledge-Platform
Enterprise knowledge management platform with AI-powered document analysis, hybrid search, RAG, source-grounded responses, role-based access control, automated quality evaluation, and fault-tolerant document processing.

## Project status

Early development. The MVP requirements and architecture are approved, and the backend foundation is in place: configuration, the health check, database access, migrations and CI. The branch of [#13](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues/13) adds the database schema with tenant isolation; it is not merged yet. The capabilities described above are planned, not yet implemented or benchmarked. [Implementation status](docs/architecture.md#12-implementation-status) lists what exists and what comes next.

## Architecture and planning

- [Architecture diagrams](docs/diagrams.md): system, ingestion, RAG pipeline, document lifecycle, tenant isolation and CI
- Design documents: [requirements](docs/requirements.md), [architecture](docs/architecture.md), [data model](docs/data-model.md), [API](docs/api.md)
- [Project board](https://github.com/users/prokhorzsk/projects/1): the primary roadmap, and the [issues](https://github.com/prokhorzsk/Enterprise-Knowledge-Platform/issues) behind it
- [Miro board](https://miro.com/app/board/uXjVED5vou8=/): historical architecture draft, no longer maintained. It includes ideas planned after the MVP; the documents above take precedence

## Initial scope

The MVP will focus on PDF and text ingestion, tenant-aware retrieval, source-grounded answers and evaluation. Hybrid retrieval, advanced query orchestration, resilience, and security hardening will be introduced incrementally.

## Local setup

The backend currently contains its foundation: the application skeleton, configuration, database access with SQLAlchemy, migrations with Alembic, and a health check. The branch of #13 adds the database schema: tables, Row-Level Security, database functions and two more roles. There are no endpoints for documents yet.

### Run with Docker

Requires Docker with Compose v2.

```bash
cp .env.example .env               # then replace the passwords in .env
docker compose up --build --detach --wait
curl http://127.0.0.1:8000/health
```

Compose starts the services in order: `db`, then `migrate`, which applies the database migrations and exits, then `api`. The API does not start if a migration fails; `docker compose logs migrate` shows why.

The last command prints `{"status":"ok"}`. If the API cannot connect to the database and run a query within 3 seconds, the response is 503 with `{"status":"unavailable"}`. The interactive API documentation is at <http://127.0.0.1:8000/docs>.

If a port is already in use, change `API_PORT` or `POSTGRES_PORT` in `.env`. Both ports are published on `127.0.0.1` only.

```bash
docker compose logs --follow api   # show the API log
docker compose down                # stop and keep the data
```

> **Warning:** `docker compose down --volumes` deletes the database volume and every row in PostgreSQL, with no way back. It is never needed to update the project.

### Updating an existing database

PostgreSQL runs the setup in `db/init/` only when it starts with an empty volume. A volume created earlier lacks the roles added since, `ekp_worker` and `ekp_operator`, and may lack `ekp_owner`, `ekp_api` and the test database too. Add them without losing data:

```bash
# First add every variable of .env.example that your .env lacks, with new passwords:
# WORKER_DATABASE_*, OPERATOR_DATABASE_*, and on older copies API_DATABASE_*,
# MIGRATION_DATABASE_* and TEST_POSTGRES_DB.
docker compose up --detach --wait db                                  # apply the new settings; the data stays
docker compose exec db bash /docker-entrypoint-initdb.d/10-roles.sh   # create or update roles and test database
docker compose up --build --detach --wait                             # migrate and start
```

Until `.env` has `WORKER_DATABASE_PASSWORD` and `OPERATOR_DATABASE_PASSWORD`, every `docker compose` command stops with a message naming the missing variable. Until the setup has run, the migrations stop with "Database roles are missing" and change nothing.

The setup script is safe to run again and never deletes data. Run it also after changing a `*_DATABASE_PASSWORD` in `.env`: it sets the new passwords. Changing `POSTGRES_PASSWORD` in `.env` has no effect on an existing volume.

### Run the tests

All tests, including those that need PostgreSQL:

```bash
docker compose run --rm --build test
```

The integration tests downgrade migrations and write data, so they use their own database, `TEST_POSTGRES_DB` (`knowledge_platform_test` by default), and never the application database. They refuse to run unless `TEST_POSTGRES_DB` is set, differs from `POSTGRES_DB`, ends with `_test`, and the connected database carries the mark that only the setup script can set. If they report that the test database is missing or not marked, run the setup script as described in [Updating an existing database](#updating-an-existing-database).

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
uv run --env-file ../.env alembic upgrade head
uv run --env-file ../.env uvicorn --factory app.main:create_app --reload
```

In `backend/`:

```bash
uv run pytest                              # fast tests, no database
uv run --env-file ../.env pytest -m ""     # all tests, against TEST_POSTGRES_DB
uv run ruff check . && uv run ruff format --check .
uv run mypy                                # strict type check of app/ and migrations/
uv run --env-file ../.env alembic current  # revision of the database
```

Dependencies are declared in `backend/pyproject.toml`, and `backend/uv.lock` pins their exact versions. Change them with `uv add` or `uv remove`, and commit both files.

### Configuration

Settings come from environment variables. [.env.example](.env.example) lists them all.

| Variables | Used by | Purpose |
| --- | --- | --- |
| `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB` | API, migrations | Where the database is |
| `API_DATABASE_USER`, `API_DATABASE_PASSWORD` | API | Role `ekp_api` |
| `MIGRATION_DATABASE_USER`, `MIGRATION_DATABASE_PASSWORD` | Migrations | Role `ekp_owner`, which owns the tables and functions |
| `WORKER_DATABASE_USER`, `WORKER_DATABASE_PASSWORD` | Database setup, tests | Role `ekp_worker`, for the worker once it exists |
| `OPERATOR_DATABASE_USER`, `OPERATOR_DATABASE_PASSWORD` | Database setup, tests | Role `ekp_operator`, for the operator script once it exists |
| `POSTGRES_USER`, `POSTGRES_PASSWORD` | Database container only | Superuser for the one-time setup in `db/init/`; the API and migrations never receive it |
| `DATABASE_POOL_SIZE`, `DATABASE_MAX_OVERFLOW` | API | Connection pool, 5 + 4 by default and at most 9 together: the API may use 10 connections, and the health check has one of its own, which concurrent checks take in turn |
| `MIGRATION_LOCK_WAIT_SECONDS` | Migrations | How long a run waits for another run to finish, 60 by default |
| `TEST_POSTGRES_DB` | Database setup, tests | Database of the integration tests; leave it out where no tests run |

The role names are fixed, because the migrations grant privileges to exactly these names: a `*_DATABASE_USER` may be left out, but if set it must be the name shown. The API does not start if `POSTGRES_DB` or `API_DATABASE_PASSWORD` is missing, and the migrations do not run without `MIGRATION_DATABASE_PASSWORD`. Each service receives only its own password; only the database setup and the test runner receive all four. Passwords may contain any character except a single quote; put a password in single quotes in `.env` if it contains `$`, `#` or spaces.

### Structure

```text
backend/
  app/
    main.py        application factory
    config.py      settings from the environment
    db.py          SQLAlchemy engine, transactions, tenant_transaction() and the health check
    dependencies.py  request dependencies, such as the engine
    api/           HTTP endpoints
  migrations/      Alembic migrations; versions/ holds the revisions
  alembic.ini      Alembic configuration, without credentials
  tests/           fast tests; integration/ needs PostgreSQL and the test database
  Dockerfile       runtime and test images
db/init/           one-time database setup: the four roles, pgvector and the test database
compose.yaml       database, migrations, API and test runner
```

## Development workflow

Track work in issues, implement changes in feature branches, submit pull requests with tests, and request peer review before merging. [CONTRIBUTING.md](CONTRIBUTING.md) describes the process, the CI checks and the review rules. Use synthetic documents for development and evaluation; never commit credentials or confidential data.
