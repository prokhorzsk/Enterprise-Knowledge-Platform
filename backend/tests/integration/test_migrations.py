"""Migrations and database roles, against PostgreSQL 17."""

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

pytestmark = pytest.mark.integration

BACKEND = Path(__file__).parent.parent.parent

LOCK_ID = 7_391_006_201  # MIGRATION_LOCK_ID in migrations/env.py
OWNER = os.environ.get("MIGRATION_DATABASE_USER", "ekp_owner")
API = os.environ.get("API_DATABASE_USER", "ekp_api")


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


def test_upgrade_downgrade_upgrade(alembic_config: Config, owner_engine: Engine) -> None:
    command.upgrade(alembic_config, "head")
    command.downgrade(alembic_config, "base")
    assert _version(owner_engine) is None

    command.upgrade(alembic_config, "head")
    assert _version(owner_engine) == "0001"


def test_lock_is_released_after_success(alembic_config: Config, owner_engine: Engine) -> None:
    command.upgrade(alembic_config, "head")

    assert _migration_lock_is_free(owner_engine)


def test_failed_migration_is_rolled_back_and_releases_lock(
    alembic_config: Config, owner_engine: Engine, tmp_path: Path
) -> None:
    # A copy of the real scripts with one more revision that fails halfway.
    scripts = tmp_path / "migrations"
    shutil.copytree(BACKEND / "migrations", scripts)
    (scripts / "versions" / "0002_fails.py").write_text(
        "from alembic import op\n"
        "revision = '0002'\n"
        "down_revision = '0001'\n"
        "branch_labels = None\n"
        "depends_on = None\n"
        "def upgrade() -> None:\n"
        "    op.execute('CREATE TABLE migration_test_leftover (id int)')\n"
        "    raise RuntimeError('migration failed on purpose')\n"
        "def downgrade() -> None:\n"
        "    pass\n"
    )
    alembic_config.set_main_option("script_location", str(scripts))
    command.upgrade(alembic_config, "0001")

    with pytest.raises(RuntimeError, match="on purpose"):
        command.upgrade(alembic_config, "0002")

    assert _version(owner_engine) == "0001"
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
    assert _version(owner_engine) == "0001"
    leaked = _leaks(os.environ["MIGRATION_DATABASE_PASSWORD"], result.stdout + result.stderr)
    assert not leaked, "the password appears in the migration output"


@pytest.mark.parametrize("role", [OWNER, API])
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
