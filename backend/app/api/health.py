"""Health check: the only endpoint that will not require authentication (FR-1)."""

import asyncio
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel

from app.config import Settings, get_settings
from app.db import is_database_reachable
from app.dependencies import get_health_check_lock

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    status: Literal["ok", "unavailable"]


@router.get(
    "/health",
    responses={
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "model": HealthResponse,
            "description": "The database is not reachable within 3 seconds",
        }
    },
)
async def health(
    response: Response,
    settings: Annotated[Settings, Depends(get_settings)],
    lock: Annotated[asyncio.Lock, Depends(get_health_check_lock)],
) -> HealthResponse:
    # Asynchronous on purpose: the check uses its own non-blocking connection and does not
    # touch the synchronous engine, so it cannot block the event loop.
    if await is_database_reachable(settings, lock):
        return HealthResponse(status="ok")
    response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return HealthResponse(status="unavailable")
