"""Application settings, read from environment variables."""

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Validation errors would otherwise print the password to the startup log.
    model_config = SettingsConfigDict(hide_input_in_errors=True)

    postgres_host: str = "localhost"
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_db: str = Field(min_length=1)
    postgres_user: str = Field(min_length=1)
    postgres_password: SecretStr = Field(min_length=1)

    # The interactive documentation is public, so it must be enabled explicitly.
    api_docs_enabled: bool = False


@lru_cache
def get_settings() -> Settings:
    return Settings()
