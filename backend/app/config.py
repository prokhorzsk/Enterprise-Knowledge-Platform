"""Application settings, read from environment variables.

The API and the migrations use different PostgreSQL roles, so each reads only its own
credentials. Neither reads POSTGRES_USER or POSTGRES_PASSWORD: those belong to the
superuser of the database image and are used only for the initial database setup.
"""

from functools import lru_cache
from typing import Final, Literal, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# The API's share of PostgreSQL connections, set in docs/data-model.md. The health check
# uses one connection of its own, outside the pool, so the pool gets the rest.
MAX_API_CONNECTIONS = 10
HEALTH_CHECK_CONNECTIONS = 1
MAX_POOL_CONNECTIONS = MAX_API_CONNECTIONS - HEALTH_CHECK_CONNECTIONS

# PostgreSQL roles, fixed by docs/data-model.md. The migrations grant privileges and write
# policies for exactly these names, so the settings accept no other (db/init/10-roles.sh
# refuses other names too).
OWNER_ROLE: Final = "ekp_owner"
API_ROLE: Final = "ekp_api"
WORKER_ROLE: Final = "ekp_worker"
OPERATOR_ROLE: Final = "ekp_operator"


class DatabaseLocation(BaseSettings):
    # Validation errors would otherwise print the password to the startup log.
    model_config = SettingsConfigDict(hide_input_in_errors=True)

    postgres_host: str = "localhost"
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_db: str = Field(min_length=1)


class Settings(DatabaseLocation):
    """Settings of the API process."""

    api_database_user: Literal["ekp_api"] = API_ROLE
    api_database_password: SecretStr = Field(min_length=1)

    database_pool_size: int = Field(default=5, ge=1)
    database_max_overflow: int = Field(default=4, ge=0)
    # Seconds to wait for a free pooled connection, and for a new connection to open.
    database_pool_timeout: float = Field(default=3, gt=0)
    database_connect_timeout: int = Field(default=3, ge=2)  # libpq ignores values below 2

    # The interactive documentation is public, so it must be enabled explicitly.
    api_docs_enabled: bool = False

    @model_validator(mode="after")
    def check_connection_limit(self) -> Self:
        if self.database_pool_size + self.database_max_overflow > MAX_POOL_CONNECTIONS:
            raise ValueError(
                "DATABASE_POOL_SIZE + DATABASE_MAX_OVERFLOW must not exceed "
                f"{MAX_POOL_CONNECTIONS} connections: the API may use {MAX_API_CONNECTIONS}, "
                f"and the health check needs {HEALTH_CHECK_CONNECTIONS}"
            )
        return self


class MigrationSettings(DatabaseLocation):
    """Settings of the migration job, which runs as the owner of the schema."""

    migration_database_user: Literal["ekp_owner"] = OWNER_ROLE
    migration_database_password: SecretStr = Field(min_length=1)
    database_connect_timeout: int = Field(default=10, ge=2)
    # How long a migration run waits for another one to finish before it gives up.
    migration_lock_wait_seconds: int = Field(default=60, ge=1, le=3600)


@lru_cache
def get_settings() -> Settings:
    return Settings()
