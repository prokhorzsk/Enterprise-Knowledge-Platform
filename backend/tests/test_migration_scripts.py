"""Checks of the migration scripts that need no database."""

import ast
import itertools
import re
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

BACKEND = Path(__file__).parent.parent


@pytest.fixture
def scripts() -> ScriptDirectory:
    return ScriptDirectory.from_config(Config(BACKEND / "alembic.ini"))


def test_there_is_one_head(scripts: ScriptDirectory) -> None:
    assert len(scripts.get_heads()) == 1


def test_history_is_linear_and_starts_with_baseline(scripts: ScriptDirectory) -> None:
    revisions = list(reversed(list(scripts.walk_revisions())))

    assert revisions[0].revision == "0001"
    assert revisions[0].down_revision is None
    for previous, current in itertools.pairwise(revisions):
        assert current.down_revision == previous.revision


def test_revisions_are_numbered_like_their_files(scripts: ScriptDirectory) -> None:
    for revision in scripts.walk_revisions():
        assert re.fullmatch(r"\d{4}", revision.revision)
        assert Path(revision.path).name.startswith(f"{revision.revision}_")


def test_every_revision_can_be_downgraded(scripts: ScriptDirectory) -> None:
    for revision in scripts.walk_revisions():
        functions = {
            node.name
            for node in ast.parse(Path(revision.path).read_text()).body
            if isinstance(node, ast.FunctionDef)
        }
        assert {"upgrade", "downgrade"} <= functions, revision.path


def test_configuration_contains_no_database_address() -> None:
    assert "sqlalchemy.url" not in (BACKEND / "alembic.ini").read_text()


def test_migrations_read_only_migration_credentials() -> None:
    env = (BACKEND / "migrations" / "env.py").read_text()

    assert "MigrationSettings()" in env
    assert "get_settings" not in env
    assert "Settings()" not in env.replace("MigrationSettings()", "")
