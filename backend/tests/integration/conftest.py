from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine

from app.config import MigrationSettings, Settings
from app.db import create_api_engine, create_migration_engine

BACKEND = Path(__file__).parent.parent.parent


@pytest.fixture
def alembic_config() -> Iterator[Config]:
    yield Config(BACKEND / "alembic.ini")
    # Other tests and the running API expect the schema at the latest revision. A new
    # Config, because a test may have pointed its own at other scripts.
    command.upgrade(Config(BACKEND / "alembic.ini"), "head")


@pytest.fixture
def owner_engine() -> Iterator[Engine]:
    engine = create_migration_engine(MigrationSettings())
    yield engine
    engine.dispose()


@pytest.fixture
def api_engine() -> Iterator[Engine]:
    engine = create_api_engine(Settings())
    yield engine
    engine.dispose()
