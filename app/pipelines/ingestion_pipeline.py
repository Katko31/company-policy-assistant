"""Document ingestion pipeline.

Orchestrates the path from uploaded bytes to searchable chunks:

    detect type -> extract text -> chunk -> embed -> store

**Order matters here, not just correctness of each step.** Everything before
storage happens with no database work at all, and only then does a short
transaction write the document and its chunks.

The reason is that embedding is slow and remote. Creating the document row first
would flush, opening a transaction, and the connection would then sit `idle in
transaction` for the entire embedding phase -- seconds with the fake provider,
potentially minutes with a real provider for a large document. That trips the
`idle_in_transaction_session_timeout` configured in step 2, so PostgreSQL kills
the session mid-ingestion, and until it does the connection is held out of a
pool of fifteen while doing nothing but waiting on the network.

A consequence worth stating plainly: a failed upload leaves no row behind. The
alternative -- recording the failure -- requires a second, independently
committed transaction, because the request's transaction is rolled back whole
when the error propagates. That machinery is not worth it here: the client gets
a precise error and the failure is logged with the reason. A `FAILED` row that
silently never appeared, as an earlier version of this file produced, is far
worse than no row at all.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError, IngestionError
from app.core.logging import get_logger
from app.core.tracing import span
from app.db.models import DocumentStatus
from app.integrations.embeddings.base import EmbeddingClient
from app.integrations.vector_store.base import ChunkToStore
from app.integrations.vector_store.pgvector_store import PgVectorStore
from app.repositories.document_repository import DocumentRepository
from app.services.chunking import TextChunk
from app.services.extraction import SupportedContentType, detect_content_type, extract_chunks

logger = get_logger(__name__)

# How many texts go to the embedding provider in one call.
DEFAULT_EMBED_BATCH_SIZE = 64


@dataclass(frozen=True, slots=True)
class IngestionResult:
    """Outcome of ingesting one document."""

    document_id: uuid.UUID
    filename: str
    chunk_count: int
    status: DocumentStatus


class IngestionPipeline:
    """Turns an uploaded file into stored, searchable chunks."""

    def __init__(
        self,
        *,
        session: AsyncSession,
        embedding_client: EmbeddingClient,
        repository: DocumentRepository,
        vector_store: PgVectorStore,
        embed_batch_size: int = DEFAULT_EMBED_BATCH_SIZE,
    ) -> None:
        self._session = session
        self._embeddings = embedding_client
        self._repository = repository
        self._vector_store = vector_store
        self._embed_batch_size = embed_batch_size

    async def ingest_into(
        self,
        *,
        document_id: uuid.UUID,
        content: bytes,
        filename: str,
        declared_content_type: str | None,
    ) -> IngestionResult:
        """Process an accepted upload into an existing document row.

        The row is created by the API when it accepts the upload; this fills it
        in. Splitting it that way is what lets the API answer immediately with
        an id the client can poll.

        Idempotent by design. `task_acks_late` means a worker killed mid-document
        gets the task redelivered, so this must be safe to run twice: existing
        chunks are removed before new ones are written, otherwise a redelivery
        would double every passage and skew every future search.

        Raises:
            IngestionError: The file cannot be processed.
        """
        # --- Phase 1: no database work ------------------------------------
        # Spans carry sizes and types only: never the file name, which is
        # user-supplied text.
        with span("ingestion.extract", {"ingestion.bytes": len(content)}) as current:
            content_type = detect_content_type(filename, declared_content_type)
            current.set_attribute("ingestion.content_type", content_type.value)
            chunks = self._extract(content, content_type, filename)
            current.set_attribute("ingestion.chunks", len(chunks))

        logger.info(
            "Document extracted",
            extra={
                "document_filename": filename,
                "content_type": content_type.value,
                "chunk_count": len(chunks),
            },
        )

        # The slow, remote step. Still outside any transaction.
        with span("ingestion.embed", {"ingestion.chunks": len(chunks)}):
            embeddings = await self._embed_in_batches([chunk.text for chunk in chunks])

        # --- Phase 2: short transaction -----------------------------------
        with span("ingestion.store") as current:
            stored = await self._store(document_id, chunks, embeddings)
            current.set_attribute("ingestion.chunks_stored", stored)

        logger.info(
            "Document ingested",
            extra={
                "document_id": str(document_id),
                "document_filename": filename,
                "chunk_count": stored,
            },
        )
        return IngestionResult(
            document_id=document_id,
            filename=filename,
            chunk_count=stored,
            status=DocumentStatus.READY,
        )

    @staticmethod
    def _extract(
        content: bytes, content_type: SupportedContentType, filename: str
    ) -> list[TextChunk]:
        """Extract and chunk the text, normalising unexpected failures."""
        try:
            chunks = extract_chunks(content, content_type)
        except AppError:
            raise
        except Exception as exc:
            logger.exception(
                "Unexpected extraction failure",
                extra={"document_filename": filename},
                exc_info=exc,
            )
            raise IngestionError("The document could not be processed.") from exc

        if not chunks:
            raise IngestionError("The document produced no text to index.")
        return chunks

    async def _store(
        self, document_id: uuid.UUID, chunks: list[TextChunk], embeddings: list[list[float]]
    ) -> int:
        """Replace the document's chunks and mark it ready; returns the count stored."""
        document = await self._repository.get(document_id)
        if document is None:
            raise IngestionError(
                "The document record no longer exists.",
                detail=f"document_id={document_id}",
            )

        # Makes a redelivered task overwrite rather than accumulate.
        await self._vector_store.delete_document_chunks(document_id)

        stored = await self._vector_store.add_chunks(
            [
                ChunkToStore(
                    document_id=document_id,
                    chunk_index=chunk.index,
                    text=chunk.text,
                    embedding=embedding,
                    page=chunk.page,
                )
                for chunk, embedding in zip(chunks, embeddings, strict=True)
            ]
        )

        document.doc_metadata = {
            **document.doc_metadata,
            "embedding_model": self._embeddings.model_name,
        }
        await self._repository.mark_ready(document, stored)
        return stored

    async def _embed_in_batches(self, texts: list[str]) -> list[list[float]]:
        """Embed texts in bounded batches, preserving order."""
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self._embed_batch_size):
            batch = texts[start : start + self._embed_batch_size]
            vectors.extend(await self._embeddings.embed_texts(batch))

        if len(vectors) != len(texts):
            # Would otherwise attach embeddings to the wrong chunks.
            raise IngestionError(
                "The embedding provider returned an unexpected number of vectors.",
                detail=f"expected {len(texts)}, got {len(vectors)}",
            )
        return vectors
