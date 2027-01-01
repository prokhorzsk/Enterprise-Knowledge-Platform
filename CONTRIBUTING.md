# Contributing

## Workflow

1. Start from an issue. If there is none, create one first.
2. Create a branch from an up-to-date `main`: `<type>/<issue number>-<short name>`, for example `feature/4-ci-setup` or `docs/2-architecture`.
3. Commit with a short prefix that names the kind of change, such as `feat:`, `fix:`, `docs:`, `test:` or `ci:`.
4. Run the fast checks before pushing. They do not need Docker:

   ```bash
   cd backend
   uv sync --locked
   uv run ruff check .
   uv run ruff format --check .
   uv run mypy
   uv run pytest
   ```

5. Open a pull request to `main`. Open it as a draft if it is not ready for review.

If a branch depends on a pull request that is not merged yet, set that pull request's branch as the base. The diff then shows only your own changes. CI runs whatever the base branch is. Change the base to `main` after the first pull request is merged. This alone does not start CI, so update your branch from `main` and push to check the final combination.

## Pull requests

The description must contain:

- **The issue.** Use `Closes #4` if merging completes the issue, or `Refs #4` if work remains.
- **What changed and why.**
- **How it was checked,** with actual results. Name everything that failed or was not checked.

Keep a pull request to one issue. Never include credentials or real documents: the repository and its CI logs are public.

## Continuous integration

[ci.yml](.github/workflows/ci.yml) runs for every pull request and every push to `main`. To start it by hand, open **Actions → CI → Run workflow**. GitHub shows this button once the workflow is on `main`.

| Check | What it proves |
| --- | --- |
| **Lint, types and unit tests** | `uv.lock` matches `pyproject.toml` and installs, Ruff finds no problems, the code is formatted, mypy finds no type errors in `backend/app` and `backend/migrations`, and the unit tests pass, including checks of the migration scripts |
| **Containers and integration tests** | The images build, PostgreSQL with pgvector starts, the migrations run twice and end at the only head, the API starts with Docker Compose, `/health` returns `{"status":"ok"}`, all tests pass against the separate test database, and afterwards the application database is still at the head and the API still answers |

Pushing to a pull request cancels its previous run. Runs on `main` are never cancelled.

### When a check fails

1. Open the failed step in the run. Test failures are shown there.
2. If containers were involved, read the step **Collect container logs**. The same log is attached to the run as `container-logs-attempt-<number>` for 7 days.
3. Fix the cause and push again. Re-run without a change only if the cause was outside the project, such as a registry that was unavailable.

Do not skip, disable or weaken a failing test to make CI pass. If the test itself is wrong, correct it and explain why in the pull request.

### Type checking

mypy checks `backend/app` and `backend/migrations` in strict mode. Fix the types instead of silencing the check:

- Do not set `ignore_missing_imports` for the whole project. If a library has no types, look for a stub package first. Otherwise add an override for that module only.
- Do not use `Any` to avoid an error.
- Use `# type: ignore[code]` only if the tool or a library is wrong. Name the error code and explain the reason in a comment. mypy rejects ignores that have no code or are no longer needed.

### Database migrations

Migrations are written by hand with SQLAlchemy Core or SQL; there are no ORM models to generate them from. In `backend/`:

```bash
uv run alembic revision --rev-id 0005 -m "add an index"
```

- Number revisions in order: `0005`, `0006`, and so on. Keep the history linear, with one head.
- Implement `downgrade()` as well. CI runs upgrade, downgrade and upgrade again.
- Each revision runs in its own transaction. A failed revision is rolled back completely.
- Migrations run as `ekp_owner`, which owns every table. The role names are fixed: policies and privileges name `ekp_api`, `ekp_worker` and `ekp_operator` directly.
- Never give a service role a privilege on a table without Row-Level Security. Enable RLS, create the policies and grant the privileges in one revision, following [data-model.md](docs/data-model.md). A revision may create a table without any privileges, as `0002` does. `tests/integration/test_schema.py` fails for a table without RLS, and `test_privileges.py` for any privilege it does not list.
- New functions are not executable by `PUBLIC`: `0002` changed the owner's default privileges. Grant `EXECUTE` to the one role that needs it, and give a `SECURITY DEFINER` function `SET search_path = public, pg_temp`.
- Never edit a revision that is already on `main`. Add a new one instead.

### Integration tests

Integration tests run against `TEST_POSTGRES_DB`, never against `POSTGRES_DB`. A session fixture points the application, Alembic and its subprocesses at the test database, after checking that it is configured, differs from the application database, ends with `_test`, and is marked by `db/init/10-roles.sh`. Tests that downgrade migrations check the mark again just before. Do not bypass these checks, and do not connect to the application database from a test except to read it. Connect as any of the four roles with `role_engine()` from `tests/database_guard.py`, which applies the same check to every connection. The `database` fixture brings the test database to the latest revision and empties its tables; `tests/integration/factories.py` adds rows as the owner, whom RLS does not restrict.

### Secrets

CI needs no repository secrets. It creates random database passwords for each run, with characters that need escaping in SQL, URLs and shells, and removes them from the log before uploading, including in escaped form. Do not add steps that print environment variables or the output of `docker inspect` or `docker compose config`.

### Updating versions

- Actions are pinned to a full commit hash, with the version in a comment, because a tag can be moved to different code. Update both together.
- The uv version is set in `ci.yml` and in `backend/Dockerfile`. Keep them the same.
- Python, PostgreSQL and pgvector versions are agreed by both contributors. Discuss a change in an issue first.

## Review

Every pull request needs an approval from the other contributor. Authors do not approve or merge their own work without it.

The reviewer checks that:

- the change does what the issue asks, and nothing unrelated;
- it follows the [requirements](docs/requirements.md), especially tenant isolation and what may be logged;
- new behaviour has tests, and no test was disabled or weakened;
- no secrets or confidential data are included;
- the documentation still matches the code.

Say clearly which comments must be resolved before merging and which are suggestions. The author answers every comment, with a change or a reason. If new commits change the substance after approval, ask for another review.

## Merging

Merge only when both checks are green, the other contributor has approved, and all required comments are resolved. Then delete the branch.

GitHub enforces this with a classic branch protection rule for `main`, which a repository administrator manages under **Settings → Branches**:

- require a pull request with 1 approval, and dismiss approvals when new commits are pushed;
- require the status checks `Lint, types and unit tests` and `Containers and integration tests`;
- block force pushes and deletion.

The checks can be selected after CI has run once. Renaming a job in `ci.yml` changes the name of its check, so update the rule at the same time.
