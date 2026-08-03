"""Application entry point.

Resources whose lifetime matches the process lifetime -- the database
connection pool, the Azure HTTP client, the Kinesis client -- are created in
`lifespan` and closed on shutdown. This is the FastAPI-recommended way to handle
startup/shutdown logic: a resource is created once, reused by every request, and
reliably released. Creating such objects at module level is wrong: they would
come into existence at import time, breaking tests and preventing clean
shutdown.

For now lifespan only configures logging, because there is nothing to connect to
yet. The SQLAlchemy engine joins it in step 2.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.routes import health
from app.core.config import Settings, get_settings
from app.core.exceptions import register_exception_handlers
from app.core.logging import get_logger, setup_logging

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Manage application resources: startup before `yield`, shutdown after."""
    settings: Settings = get_settings()
    setup_logging(settings)

    # Startup state is logged explicitly, field by field. Dumping the settings
    # object wholesale would be shorter but would drag secrets along with it.
    logger.info(
        "Application starting",
        extra={
            "environment": settings.environment.value,
            "llm_provider": settings.llm_provider.value,
            "langsmith_enabled": settings.is_langsmith_enabled,
            "otel_enabled": settings.otel_enabled,
        },
    )

    # The database engine and external clients will be wired up here in later steps.
    app.state.settings = settings

    yield

    logger.info("Application stopped")


def create_app() -> FastAPI:
    """Assemble the application.

    A factory rather than a module-level object, so tests can build an
    independent instance with their own settings.
    """
    settings = get_settings()

    app = FastAPI(
        title="Company Policy Assistant",
        description=(
            "RAG service over company policies: upload documents, retrieve "
            "relevant passages, and answer questions with source citations."
        ),
        version="0.1.0",
        lifespan=lifespan,
        # Interactive docs are hidden in production: they expose the full API
        # surface along with request examples.
        docs_url=None if settings.environment == "production" else "/docs",
        redoc_url=None,
    )

    register_exception_handlers(app)
    app.include_router(health.router)

    return app


app = create_app()
