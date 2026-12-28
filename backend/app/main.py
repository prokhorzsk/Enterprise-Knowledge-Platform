"""ASGI entry point. Run with: uvicorn --factory app.main:create_app"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from starlette.concurrency import run_in_threadpool

from app.api import health
from app.config import get_settings
from app.db import create_api_engine

# Every router of the API. Tests check the routes of each one.
ROUTERS: tuple[APIRouter, ...] = (health.router,)


def create_app() -> FastAPI:
    # Reading the settings here makes a misconfigured process fail at startup.
    settings = get_settings()
    engine = create_api_engine(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        # Closing connections blocks, so it runs outside the event loop.
        await run_in_threadpool(engine.dispose)

    app = FastAPI(
        title="Enterprise Knowledge Platform",
        docs_url="/docs" if settings.api_docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.api_docs_enabled else None,
        lifespan=lifespan,
    )
    app.state.engine = engine
    # One per process: the health check has one connection of the API's 10 (data-model.md).
    app.state.health_check_lock = asyncio.Lock()
    for router in ROUTERS:
        app.include_router(router)
    return app
