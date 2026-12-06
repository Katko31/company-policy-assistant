"""FastAPI dependencies.

Every injection point lives here: routes request their dependencies from this
module and know nothing about how the objects are built. The same indirection
lets tests swap real clients for stubs through `app.dependency_overrides`.

Resources created in `lifespan` are reached through `request.app.state`, which
keeps them tied to the application instance instead of to module-level globals.
"""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.db.session import get_session_from_factory
from app.integrations.embeddings.base import EmbeddingClient
from app.integrations.llm.base import LLMClient
from app.integrations.streaming.base import EventPublisher
from app.integrations.vector_store.pgvector_store import PgVectorStore
from app.pipelines.rag_pipeline import RagPipeline
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.document_repository import DocumentRepository
from app.services.analytics_service import AnalyticsService
from app.services.ingestion_service import IngestionService
from app.services.rag_service import RagService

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


def get_embedding_client(request: Request) -> EmbeddingClient:
    """Return the embedding client created during startup.

    Built once in `lifespan`: the OpenAI implementation holds a connection pool,
    and rebuilding it per request would add a TLS handshake to every call.
    """
    client: EmbeddingClient = request.app.state.embedding_client
    return client


EmbeddingClientDep = Annotated[EmbeddingClient, Depends(get_embedding_client)]
"""Embedding provider, selected by configuration."""


def get_vector_store(session: DbSessionDep) -> PgVectorStore:
    """Build a vector store bound to the request's session.

    Unlike the embedding client this is per-request, because it carries the
    session and therefore the transaction.
    """
    return PgVectorStore(session)


VectorStoreDep = Annotated[PgVectorStore, Depends(get_vector_store)]
"""Vector store scoped to the current request."""


def get_ingestion_service(
    request: Request,
    session: DbSessionDep,
    settings: SettingsDep,
) -> IngestionService:
    """Assemble the upload-accepting service for this request.

    Note what it does *not* get: no embedding client and no vector store. The
    request only stages the file and queues the work; the pipeline that needs
    those runs in the worker.
    """
    return IngestionService(
        session=session,
        repository=DocumentRepository(session),
        task_queue=request.app.state.task_queue,
        settings=settings,
    )


IngestionServiceDep = Annotated[IngestionService, Depends(get_ingestion_service)]
"""Accepts uploads and queues them; does no processing itself."""


def get_llm_client(request: Request) -> LLMClient:
    """Return the chat client created during startup."""
    client: LLMClient = request.app.state.llm_client
    return client


LLMClientDep = Annotated[LLMClient, Depends(get_llm_client)]
"""Chat provider, selected by configuration."""


def get_event_publisher(request: Request) -> EventPublisher:
    """Return the event publisher created during startup.

    One per process: it owns the buffer and the background sender, and a
    per-request instance would have neither.
    """
    publisher: EventPublisher = request.app.state.event_publisher
    return publisher


EventPublisherDep = Annotated[EventPublisher, Depends(get_event_publisher)]
"""Analytics event publisher, selected by configuration."""


def get_rag_service(
    settings: SettingsDep,
    session: DbSessionDep,
    embedding_client: EmbeddingClientDep,
    llm_client: LLMClientDep,
    vector_store: VectorStoreDep,
    publisher: EventPublisherDep,
) -> RagService:
    """Assemble the RAG service for this request."""
    pipeline = RagPipeline(
        settings=settings,
        embedding_client=embedding_client,
        llm_client=llm_client,
        vector_store=vector_store,
        # Passed so the pipeline can close the read transaction before calling
        # the model; it performs no writes itself.
        session=session,
    )
    return RagService(
        pipeline=pipeline,
        conversations=ConversationRepository(session),
        publisher=publisher,
        provider=settings.llm_provider.value,
    )


RagServiceDep = Annotated[RagService, Depends(get_rag_service)]
"""RAG service wired to the request's session and the configured providers."""


def get_document_repository(session: DbSessionDep) -> DocumentRepository:
    """Build the document repository for this request."""
    return DocumentRepository(session)


DocumentRepositoryDep = Annotated[DocumentRepository, Depends(get_document_repository)]
"""Document repository scoped to the current request."""


def get_analytics_service(settings: SettingsDep) -> AnalyticsService:
    """Build the analytics service over the consumer's Parquet dataset.

    Per request and cheap: it holds a path, not a connection. Tests point it at
    a temporary directory through `dependency_overrides`.
    """
    return AnalyticsService(Path(settings.events_data_path))


AnalyticsServiceDep = Annotated[AnalyticsService, Depends(get_analytics_service)]
"""Aggregates stored chat events."""
