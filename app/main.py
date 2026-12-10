"""Application entry point.

Resources whose lifetime matches the process lifetime -- the database
connection pool, the OpenAI HTTP client, the Kinesis client -- are created in
`lifespan` and closed on shutdown. This is the FastAPI-recommended way to handle
startup/shutdown logic: a resource is created once, reused by every request, and
reliably released. Creating such objects at module level is wrong: they would
come into existence at import time, breaking tests and preventing clean
shutdown.
"""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict

from fastapi import FastAPI

from app.api.frontend import mount_frontend
from app.api.responses import error_responses
from app.api.routes import analytics, chat, documents, health
from app.core.config import Settings, get_settings
from app.core.exceptions import register_exception_handlers
from app.core.logging import get_logger, setup_logging
from app.core.metrics import observe_counters, prime_api_series
from app.core.startup import run_startup_checks
from app.core.telemetry import instrument_app, setup_telemetry
from app.db.session import create_engine, create_session_factory, dispose_engine
from app.integrations.embeddings.factory import create_embedding_client
from app.integrations.llm.factory import create_llm_client
from app.integrations.streaming.factory import create_event_publisher
from app.integrations.tasks.celery_queue import CeleryTaskQueue
from app.worker import celery_app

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
            # Stated at startup because `none` discards every event: an
            # analytics pipeline that is off must say so, not look idle.
            "event_publisher": settings.event_publisher.value,
        },
    )

    # Contradictions between individually-valid settings are caught here, before
    # any traffic is accepted: the alternative is a 500 on the first request
    # that happens to exercise them.
    run_startup_checks(settings)

    # Installed before anything that makes network calls, so the engine and
    # the OpenAI HTTP client below are built already instrumented.
    telemetry = setup_telemetry(settings)

    # Creating the engine does not connect: the pool fills lazily on first use.
    # Startup therefore does not fail when the database is briefly unavailable,
    # and /health reports the real state instead.
    engine = create_engine(settings)
    app.state.settings = settings
    app.state.db_engine = engine
    app.state.db_session_factory = create_session_factory(engine)

    # Built once: the OpenAI implementation holds a connection pool, and a
    # missing credential surfaces here at startup rather than on first upload.
    app.state.embedding_client = create_embedding_client(settings)
    app.state.llm_client = create_llm_client(settings)
    # Holds a connection pool to the broker, so it is built once rather than
    # per request. Queueing a task does not require Redis to be reachable at
    # startup; a failure surfaces when the first upload is queued.
    app.state.task_queue = CeleryTaskQueue(celery_app)

    async with AsyncExitStack() as stack:
        # Registered first, so it runs last: spans from flushing the event
        # publisher are still exported. A flush, not a shutdown: the providers
        # are global for the life of the process and cannot be replaced, so a
        # second lifespan in the same process must find them still running.
        # They are shut down at process exit (`setup_telemetry`).
        stack.callback(telemetry.flush, settings.otel_export_timeout_seconds)
        if telemetry.enabled:
            prime_api_series()
        # Opens the Kinesis client and starts the background sender; the stack
        # flushes buffered events and closes the client on shutdown, before
        # the database pool goes away.
        publisher = await create_event_publisher(settings, stack)
        app.state.event_publisher = publisher
        if telemetry.enabled:
            # The publisher's own totals, read at each collection. With the
            # `none` publisher every event shows up as dropped -- which is
            # exactly what that setting does.
            observe_counters(
                "events.publisher",
                lambda: asdict(publisher.stats),
                labels={"publisher": settings.event_publisher.value},
            )
        yield

    await dispose_engine(engine)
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
        # Any route can fail unexpectedly; the handler answers in the shared shape.
        responses=error_responses({500: "Unexpected server error"}),
        lifespan=lifespan,
        # Interactive docs are hidden in production: they expose the full API
        # surface along with request examples.
        docs_url=None if settings.environment == "production" else "/docs",
        redoc_url=None,
    )

    register_exception_handlers(app)
    if settings.otel_enabled:
        # The one piece of telemetry wired here rather than in `lifespan`:
        # middleware cannot be added once the application has started.
        instrument_app(app)
    app.include_router(health.router)
    app.include_router(documents.router)
    app.include_router(chat.router)
    app.include_router(analytics.router)
    # Last: an API route must always win over a static file of the same path.
    mount_frontend(app)

    return app


app = create_app()
