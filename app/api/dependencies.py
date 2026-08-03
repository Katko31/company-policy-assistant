"""FastAPI dependencies.

Every injection point lives here: routes request their dependencies from this
module and know nothing about how the objects are built. The same indirection
lets tests swap real clients for stubs through `app.dependency_overrides`.

Resources created in `lifespan` are reached through `request.app.state`, which
keeps them tied to the application instance instead of to module-level globals.
"""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.db.session import get_session_from_factory

SettingsDep = Annotated[Settings, Depends(get_settings)]
"""Application settings."""


def get_db_engine(request: Request) -> AsyncEngine:
    """Return the engine created during startup."""
    engine: AsyncEngine = request.app.state.db_engine
    return engine


DbEngineDep = Annotated[AsyncEngine, Depends(get_db_engine)]
"""Database engine, for health checks and administrative queries."""


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Yield a request-scoped database session."""
    factory: async_sessionmaker[AsyncSession] = request.app.state.db_session_factory
    async for session in get_session_from_factory(factory):
        yield session


DbSessionDep = Annotated[AsyncSession, Depends(get_db_session)]
"""Request-scoped database session; commits on success, rolls back on error."""
