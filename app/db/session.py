"""Database engine and session management.

The engine owns a connection pool and must exist exactly once per process. It is
created in `lifespan` and stored on `app.state`, never at module import time:
an engine built at import would open its pool during test collection, bind to
the event loop that happens to be current, and never be disposed cleanly.

Sessions are per-request and short-lived. `get_session` yields one and commits
or rolls back around the request, so routes never manage transactions by hand.
"""

from collections.abc import AsyncIterator
from typing import Any

import sqlalchemy.ext.asyncio as sa_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)


def build_connect_args(settings: Settings) -> dict[str, Any]:
    """Assemble the driver-level connection arguments.

    Separate from `create_engine` so the timeout policy can be asserted directly
    in tests, without reaching into SQLAlchemy's internals to find out what was
    passed to the driver.
    """
    return {
        "timeout": settings.db_connect_timeout_seconds,
        "command_timeout": settings.db_command_timeout_seconds,
        # Applied by the server to every session opened through this engine.
        "server_settings": {
            "statement_timeout": str(int(settings.db_statement_timeout_seconds * 1000)),
            "idle_in_transaction_session_timeout": str(
                int(settings.db_idle_in_transaction_timeout_seconds * 1000)
            ),
            "application_name": settings.app_name,
        },
    }


def create_engine(settings: Settings) -> AsyncEngine:
    """Build the async engine with explicit bounds at every layer.

    `pool_pre_ping` costs one trivial round trip per checkout and in exchange
    removes the classic failure where a connection killed by the database or a
    firewall is handed to a request and fails it.

    The timeouts matter more than they look. Left at their defaults, asyncpg
    waits 60 s to connect and runs a statement forever, and PostgreSQL enforces
    no limit of its own. One stuck query then holds its connection until
    something external intervenes; enough of them exhaust the pool and the
    service stops answering entirely. Four separate limits are needed because
    they fail in different places:

      - connect timeout   -- the server is unreachable or not accepting;
      - command timeout   -- the client gives up on a slow statement;
      - statement_timeout -- the server stops executing it too, so abandoning a
                             query actually frees the resources it was using;
      - idle in transaction -- a transaction left open holds locks and blocks
                             vacuum even though nothing is running.

    `pool_timeout` bounds the wait for a free connection, so a saturated pool
    fails fast instead of queueing requests indefinitely.
    """
    # Looked up through the module at call time, not imported by name: telemetry
    # patches `sqlalchemy.ext.asyncio.create_async_engine` after this module is
    # loaded, and a name bound at import would keep the untraced original
    # (app/core/telemetry.py).
    return sa_asyncio.create_async_engine(
        settings.database_url,
        pool_pre_ping=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout_seconds,
        # Recycle connections periodically: long-lived ones accumulate
        # server-side state and are the first to be dropped by intermediaries.
        pool_recycle=1800,
        connect_args=build_connect_args(settings),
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
