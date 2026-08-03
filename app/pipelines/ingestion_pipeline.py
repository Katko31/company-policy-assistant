"""Document ingestion pipeline.

Orchestrates the path from uploaded bytes to searchable chunks:

    detect type -> extract text -> chunk -> embed -> store

Embedding is the slow, remote and rate-limited step, so texts are sent in
batches rather than one call per chunk. The batch size is bounded for the same
reason inserts are: it caps how much work a single failure discards and keeps
memory flat for large documents.

The whole thing runs in the caller's transaction. Either a document and all its
chunks become visible, or neither does -- a half-ingested document would answer
questions from part of a policy while silently omitting the rest, which is worse
than not having ingested it at all.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError, IngestionError
from app.core.logging import get_logger
from app.db.models import DocumentStatus
from app.integrations.embeddings.base import EmbeddingClient
from app.integrations.vector_store.base import ChunkToStore
from app.integrations.vector_store.pgvector_store import PgVectorStore
from app.repositories.document_repository import DocumentRepository
from app.services.extraction import detect_content_type, extract_chunks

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

    async def ingest(
        self,
        *,
        content: bytes,
        filename: str,
        declared_content_type: str | None,
    ) -> IngestionResult:
        """Ingest one uploaded file."""
        content_type = detect_content_type(filename, declared_content_type)

        document = await self._repository.create(
            filename=filename,
            content_type=content_type.value,
            metadata={
                "size_bytes": len(content),
                "embedding_model": self._embeddings.model_name,
            },
        )

        try:
            chunks = extract_chunks(content, content_type)
            logger.info(
                "Document extracted",
                extra={
                    "document_id": str(document.id),
                    "content_type": content_type.value,
                    "chunk_count": len(chunks),
                },
            )

            embeddings = await self._embed_in_batches([chunk.text for chunk in chunks])

            stored = await self._vector_store.add_chunks(
                [
                    ChunkToStore(
                        document_id=document.id,
                        chunk_index=chunk.index,
                        text=chunk.text,
                        embedding=embedding,
                        page=chunk.page,
                    )
                    for chunk, embedding in zip(chunks, embeddings, strict=True)
                ]
            )

            await self._repository.mark_ready(document, stored)

        except AppError as exc:
            # Domain errors already carry a safe message, so the reason can be
            # recorded as-is and re-raised for the caller to translate to HTTP.
            await self._repository.mark_failed(document, exc.message)
            logger.warning(
                "Ingestion failed",
                extra={"document_id": str(document.id), "detail": exc.detail},
            )
            raise
        except Exception as exc:
            await self._repository.mark_failed(document, "unexpected ingestion error")
            logger.exception(
                "Unexpected ingestion failure",
                extra={"document_id": str(document.id)},
                exc_info=exc,
            )
            raise IngestionError("The document could not be processed.") from exc

        logger.info(
            "Document ingested",
            extra={
                "document_id": str(document.id),
                "document_filename": filename,
                "chunk_count": stored,
            },
        )
        return IngestionResult(
            document_id=document.id,
            filename=filename,
            chunk_count=stored,
            status=DocumentStatus.READY,
        )

    async def _embed_in_batches(self, texts: list[str]) -> list[list[float]]:
        """Embed texts in bounded batches, preserving order."""
        if not texts:
            raise IngestionError("The document produced no text to index.")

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
