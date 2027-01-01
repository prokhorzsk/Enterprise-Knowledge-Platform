"""Migrations and database roles, against PostgreSQL 17."""

import itertools
import os
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import quote

import pytest
import sqlalchemy.exc
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text

from app.config import API_ROLE, OPERATOR_ROLE, OWNER_ROLE, WORKER_ROLE

pytestmark = pytest.mark.integration

BACKEND = Path(__file__).parent.parent.parent

LOCK_ID = 7_391_006_201  # MIGRATION_LOCK_ID in migrations/env.py
OWNER = OWNER_ROLE
API = API_ROLE
REVISIONS = ["0001", "0002", "0003", "0004"]

# Everything the migrations create or change, in a comparable form: objects of the schema
# with their definitions, owners and access control lists, and the default privileges.
# An access control list is compared by what it grants: after a REVOKE, PostgreSQL writes
# the owner's privileges out instead of leaving the list unset, which grants the same.
CATALOG = {
    "relations": """
        SELECT c.relname, c.relkind, pg_get_userbyid(c.relowner),
               coalesce(c.relacl, acldefault('r', c.relowner))::text,
               c.relrowsecurity, c.relforcerowsecurity
        FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace
          AND NOT EXISTS (SELECT FROM pg_depend e WHERE e.classid = 'pg_class'::regclass
                          AND e.objid = c.oid AND e.deptype = 'e')
    """,
    "columns": """
        SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
               a.attstorage, nullif(a.attacl::text, '{}'), pg_get_expr(d.adbin, d.adrelid)
        FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
        LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE c.relnamespace = 'public'::regnamespace AND a.attnum > 0 AND NOT a.attisdropped
          AND c.relkind = 'r'
    """,
    "constraints": """
        SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid)
        FROM pg_constraint WHERE connamespace = 'public'::regnamespace
    """,
    "indexes": """
        SELECT indexrelid::regclass::text, pg_get_indexdef(indexrelid) FROM pg_index
        WHERE indrelid IN (SELECT oid FROM pg_class
                           WHERE relnamespace = 'public'::regnamespace)
    """,
    "policies": "SELECT tablename, policyname, roles::text, cmd, qual, with_check "
    "FROM pg_policies WHERE schemaname = 'public'",
    "functions": """
        SELECT p.oid::regprocedure::text, pg_get_functiondef(p.oid), p.proacl::text,
               pg_get_userbyid(p.proowner)
        FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace
          AND NOT EXISTS (SELECT FROM pg_depend e WHERE e.classid = 'pg_proc'::regclass
                          AND e.objid = p.oid AND e.deptype = 'e')
    """,
    "default privileges": "SELECT defaclrole::regrole::text, defaclnamespace, defaclobjtype, "
    "defaclacl::text FROM pg_default_acl",
    "schema": "SELECT nspacl::text FROM pg_namespace WHERE nspname = 'public'",
}


def _leaks(password: str, output: str) -> bool:
    """Whether `output` holds the password as written, or as SQL, Python or URLs escape it.

    Returns only a boolean: a failed assertion prints its operands, and those must not
    include the password.
    """
    forms = (password, password.replace("\\", "\\\\"), quote(password, safe=""))
    return any(form in output for form in forms)


def _version(engine: Engine) -> str | None:
    with engine.connect() as connection:
        return connection.execute(text("SELECT version_num FROM alembic_version")).scalar()


def _migration_lock_is_free(engine: Engine) -> bool:
    with engine.connect() as connection:
        held = connection.execute(
            text(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
                "AND objsubid = 1 AND ((classid::bigint << 32) | objid::bigint) = :id"
            ),
            {"id": LOCK_ID},
        ).scalar()
    return held == 0


def test_upgrade_is_at_head_and_repeatable(alembic_config: Config, owner_engine: Engine) -> None:
    head = ScriptDirectory.from_config(alembic_config).get_current_head()

    command.upgrade(alembic_config, "head")
    command.upgrade(alembic_config, "head")

    assert _version(owner_engine) == head


def test_version_table_belongs_to_owner_role(alembic_config: Config, owner_engine: Engine) -> None:
    command.upgrade(alembic_config, "head")

    with owner_engine.connect() as connection:
        owner = connection.execute(
            text("SELECT tableowner FROM pg_tables WHERE tablename = 'alembic_version'")
        ).scalar()

    assert owner == OWNER


def _catalog(engine: Engine) -> dict[str, set[tuple[object, ...]]]:
    with engine.connect() as connection:
        return {
            name: {tuple(row) for row in connection.execute(text(query))}
            for name, query in CATALOG.items()
        }


def test_revisions_are_the_expected_ones(alembic_config: Config) -> None:
    scripts = ScriptDirectory.from_config(alembic_config)
    assert [r.revision for r in reversed(list(scripts.walk_revisions()))] == REVISIONS


def test_upgrade_downgrade_upgrade(alembic_config: Config, owner_engine: Engine) -> None:
    command.upgrade(alembic_config, "head")
    at_head = _catalog(owner_engine)
    command.downgrade(alembic_config, "base")
    assert _version(owner_engine) is None

    command.upgrade(alembic_config, "head")
    assert _version(owner_engine) == REVISIONS[-1]
    assert _catalog(owner_engine) == at_head


def test_downgrade_to_base_leaves_nothing_behind(
    alembic_config: Config, owner_engine: Engine
) -> None:
    command.downgrade(alembic_config, "base")
    catalog = _catalog(owner_engine)

    # Only Alembic's own version table stays, empty.
    assert {row[0] for row in catalog["relations"]} == {"alembic_version", "alembic_version_pkc"}
    assert catalog["policies"] == set()
    assert catalog["functions"] == set()
    assert catalog["default privileges"] == set()
    assert {row[0] for row in catalog["columns"]} == {"alembic_version"}


def test_each_revision_downgrades_to_the_state_before_it(
    alembic_config: Config, owner_engine: Engine
) -> None:
    # Snapshots on the way up, compared with those on the way down.
    command.downgrade(alembic_config, "base")
    upward = {}
    for revision in REVISIONS:
        command.upgrade(alembic_config, revision)
        upward[revision] = _catalog(owner_engine)
    for previous, revision in reversed(list(itertools.pairwise(REVISIONS))):
        command.downgrade(alembic_config, previous)
        assert _catalog(owner_engine) == upward[previous], f"downgrade of {revision}"
        assert _version(owner_engine) == previous


def test_migrations_refuse_to_run_without_the_roles_of_the_policies(
    alembic_config: Config, owner_engine: Engine, tmp_path: Path
) -> None:
    # A copy of 0002 that requires a role nobody created: the check stops it before any
    # table exists, with a message that names the missing role.
    scripts = tmp_path / "migrations"
    shutil.copytree(BACKEND / "migrations", scripts)
    schema = scripts / "versions" / "0002_schema.py"
    schema.write_text(schema.read_text().replace("'ekp_operator']", "'ekp_missing_role']"))
    alembic_config.set_main_option("script_location", str(scripts))
    command.downgrade(alembic_config, "0001")

    with pytest.raises(sqlalchemy.exc.DBAPIError, match="roles are missing: ekp_missing_role"):
        command.upgrade(alembic_config, "0002")

    assert _version(owner_engine) == "0001"
    with owner_engine.connect() as connection:
        assert connection.execute(text("SELECT to_regclass('tenants')")).scalar() is None


def test_lock_is_released_after_success(alembic_config: Config, owner_engine: Engine) -> None:
    command.upgrade(alembic_config, "head")

    assert _migration_lock_is_free(owner_engine)


def test_failed_migration_is_rolled_back_and_releases_lock(
    alembic_config: Config, owner_engine: Engine, tmp_path: Path
) -> None:
    # A copy of the real scripts with one more revision that fails halfway.
    scripts = tmp_path / "migrations"
    shutil.copytree(BACKEND / "migrations", scripts)
    (scripts / "versions" / "9999_fails.py").write_text(
        "from alembic import op\n"
        "revision = '9999'\n"
        f"down_revision = '{REVISIONS[-1]}'\n"
        "branch_labels = None\n"
        "depends_on = None\n"
        "def upgrade() -> None:\n"
        "    op.execute('CREATE TABLE migration_test_leftover (id int)')\n"
        "    raise RuntimeError('migration failed on purpose')\n"
        "def downgrade() -> None:\n"
        "    pass\n"
    )
    alembic_config.set_main_option("script_location", str(scripts))
    command.upgrade(alembic_config, REVISIONS[-1])

    with pytest.raises(RuntimeError, match="on purpose"):
        command.upgrade(alembic_config, "9999")

    assert _version(owner_engine) == REVISIONS[-1]
    assert _migration_lock_is_free(owner_engine)
    with owner_engine.connect() as connection:
        leftover = connection.execute(text("SELECT to_regclass('migration_test_leftover')"))
        assert leftover.scalar() is None


def _lock_waiters(engine: Engine) -> int:
    with engine.connect() as connection:
        waiting = connection.execute(
            text(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
                "AND objsubid = 1 AND ((classid::bigint << 32) | objid::bigint) = :id"
            ),
            {"id": LOCK_ID},
        ).scalar()
    return int(waiting or 0)


def test_second_run_waits_for_the_first(
    alembic_cli_env: dict[str, str], owner_engine: Engine
) -> None:
    with owner_engine.connect() as holder:
        # Stands in for a migration run that is still in progress.
        holder.execute(text("SELECT pg_advisory_lock(:id)"), {"id": LOCK_ID})
        holder.commit()
        second = subprocess.Popen(
            ["alembic", "upgrade", "head"],  # noqa: S607 - found on PATH in the image
            cwd=BACKEND,
            env=alembic_cli_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            deadline = time.monotonic() + 20
            while _lock_waiters(owner_engine) == 0:
                assert second.poll() is None, "the second run did not wait for the lock"
                assert time.monotonic() < deadline, "the second run never asked for the lock"
                time.sleep(0.2)
        finally:
            holder.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": LOCK_ID})
            holder.commit()

    output, _ = second.communicate(timeout=30)
    assert second.returncode == 0, output
    assert _migration_lock_is_free(owner_engine)


def test_second_run_gives_up_after_the_lock_wait(
    alembic_cli_env: dict[str, str], owner_engine: Engine
) -> None:
    with owner_engine.connect() as holder:
        holder.execute(text("SELECT pg_advisory_lock(:id)"), {"id": LOCK_ID})
        holder.commit()
        try:
            started = time.monotonic()
            result = subprocess.run(
                ["alembic", "upgrade", "head"],  # noqa: S607 - found on PATH in the image
                cwd=BACKEND,
                env={**alembic_cli_env, "MIGRATION_LOCK_WAIT_SECONDS": "1"},
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            elapsed = time.monotonic() - started
            # The first run still holds the lock: the second one did not take it.
            assert _lock_waiters(owner_engine) == 0
        finally:
            holder.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": LOCK_ID})
            holder.commit()

    assert result.returncode != 0
    assert "lock timeout" in result.stderr
    assert elapsed < 15
    assert _version(owner_engine) == REVISIONS[-1]
    leaked = _leaks(os.environ["MIGRATION_DATABASE_PASSWORD"], result.stdout + result.stderr)
    assert not leaked, "the password appears in the migration output"


@pytest.mark.parametrize("role", [OWNER, API, WORKER_ROLE, OPERATOR_ROLE])
def test_roles_are_not_privileged(owner_engine: Engine, role: str) -> None:
    with owner_engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb "
                "FROM pg_roles WHERE rolname = :role"
            ),
            {"role": role},
        ).one()

    assert tuple(row) == (False, False, False, False)


def test_api_role_cannot_create_objects(api_engine: Engine) -> None:
    with (
        pytest.raises(sqlalchemy.exc.ProgrammingError, match="permission denied"),
        api_engine.begin() as connection,
    ):
        connection.execute(text("CREATE TABLE public.not_allowed (id int)"))


def test_migration_output_contains_no_password(alembic_cli_env: dict[str, str]) -> None:
    result = subprocess.run(
        ["alembic", "upgrade", "head"],  # noqa: S607 - found on PATH in the image
        cwd=BACKEND,
        env=alembic_cli_env,
        capture_output=True,
        text=True,
        check=True,
    )

    leaked = _leaks(os.environ["MIGRATION_DATABASE_PASSWORD"], result.stdout + result.stderr)
    assert not leaked, "the password appears in the migration output"


def test_failed_login_output_contains_no_password(alembic_cli_env: dict[str, str]) -> None:
    wrong = "wrong-" + alembic_cli_env["MIGRATION_DATABASE_PASSWORD"]

    result = subprocess.run(
        ["alembic", "upgrade", "head"],  # noqa: S607 - found on PATH in the image
        cwd=BACKEND,
        env={**alembic_cli_env, "MIGRATION_DATABASE_PASSWORD": wrong},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "password authentication failed" in result.stderr
    leaked = _leaks(wrong, result.stdout + result.stderr)
    assert not leaked, "the password appears in the migration output"
