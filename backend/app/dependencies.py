"""Request dependencies shared by endpoints."""

import asyncio

from fastapi import Request
from sqlalchemy import Engine


def get_engine(request: Request) -> Engine:
    """Return the application's connection pool.

    Endpoints that use it must be declared with `def`, not `async def`, because database
    calls block. A test checks this for every route.
    """
    engine = request.app.state.engine
    if not isinstance(engine, Engine):
        raise RuntimeError("The application has no database engine")
    return engine


def get_health_check_lock(request: Request) -> asyncio.Lock:
    """Return the lock that lets one health check at a time connect in this process."""
    lock = request.app.state.health_check_lock
    if not isinstance(lock, asyncio.Lock):
        raise RuntimeError("The application has no health check lock")
    return lock
