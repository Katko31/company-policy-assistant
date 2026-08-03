"""Database engine and session management.

The engine owns a connection pool and must exist exactly once per process. It is
created in `lifespan` and stored on `app.state`, never at module import time:
an engine built at import would open its pool during test collection, bind to
the event loop that happens to be current, and never be disposed cleanly.

Sessions are per-request and short-lived. `get_session` yields one and commits
or rolls back around the request, so routes never manage transactions by hand.
"""

from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)


def create_engine(settings: Settings) -> AsyncEngine:
    """Build the async engine.

    `pool_pre_ping` costs one trivial round trip per checkout and in exchange
    removes the classic failure where a connection killed by the database or a
    firewall is handed to a request and fails it.
    """
    return create_async_engine(
        settings.database_url,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=5,
        # SQL echo would print query parameters, which for this application
        # include document text. Diagnostics belong in telemetry instead.
        echo=False,
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Build the session factory bound to the engine."""
    return async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        # Attributes stay usable after commit; without this, reading a field of
        # a returned object triggers a lazy refresh outside the session.
        expire_on_commit=False,
        autoflush=False,
    )


async def dispose_engine(engine: AsyncEngine) -> None:
    """Close every pooled connection on shutdown."""
    await engine.dispose()
    logger.info("Database engine disposed")


async def check_database(engine: AsyncEngine) -> bool:
    """Return whether the database answers a trivial query.

    Used by /health. Any exception means unhealthy: the caller wants a verdict,
    not an error to handle.
    """
    from sqlalchemy import text

    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    except Exception as exc:
        # The exception text may carry the host and user, so it goes to the log
        # and never into the HTTP response.
        logger.warning("Database health check failed", extra={"detail": str(exc)})
        return False
    return True


async def get_session_from_factory(
    factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """Yield a session, committing on success and rolling back on failure."""
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
