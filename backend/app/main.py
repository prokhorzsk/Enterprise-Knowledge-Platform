"""ASGI entry point. Run with: uvicorn --factory app.main:create_app"""

from fastapi import FastAPI

from app.api import health
from app.config import get_settings


def create_app() -> FastAPI:
    # Reading the settings here makes a misconfigured process fail at startup.
    settings = get_settings()
    app = FastAPI(
        title="Enterprise Knowledge Platform",
        docs_url="/docs" if settings.api_docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.api_docs_enabled else None,
    )
    app.include_router(health.router)
    return app
