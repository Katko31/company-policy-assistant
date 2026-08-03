"""pgvector-backed vector store.

Inserts are batched. A 1536-dimension vector serialises to roughly 20 KB of
text, so a large document can produce several megabytes in a single statement --
enough to approach the 30 s `statement_timeout` configured in step 2, and enough
that one failure discards all the work. Fixed-size batches keep each statement
short, bound how much is lost on failure, and hold memory flat regardless of
document size.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import Document, DocumentChunk
from app.integrations.vector_store.base import ChunkToStore, RetrievedChunk

logger = get_logger(__name__)

# Chosen so a batch stays a few megabytes at 1536 dimensions: large enough that
# per-statement overhead is negligible, small enough to stay well inside the
# statement timeout.
DEFAULT_INSERT_BATCH_SIZE = 100


class PgVectorStore:
    """Vector store on top of PostgreSQL with the pgvector extension."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        batch_size: int = DEFAULT_INSERT_BATCH_SIZE,
    ) -> None:
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        self._session = session
        self._batch_size = batch_size

    async def add_chunks(self, chunks: list[ChunkToStore]) -> int:
        """Persist chunks in batches.

        Flushes after each batch so statements stay bounded, but does not
        commit: the caller owns the transaction, and a document whose chunks
        were only partly written must not become visible.
        """
        if not chunks:
            return 0

        written = 0
        for start in range(0, len(chunks), self._batch_size):
            batch = chunks[start : start + self._batch_size]
            self._session.add_all(
                [
                    DocumentChunk(
                        document_id=chunk.document_id,
                        chunk_index=chunk.chunk_index,
                        text=chunk.text,
                        embedding=chunk.embedding,
                        page=chunk.page,
                        chunk_metadata={},
                    )
                    for chunk in batch
                ]
            )
            await self._session.flush()
            written += len(batch)

        logger.info(
            "Chunks stored",
            extra={"chunk_count": written, "batches": -(-len(chunks) // self._batch_size)},
        )
        return written

    async def search(
        self,
        embedding: list[float],
        *,
        limit: int,
        min_similarity: float = 0.0,
    ) -> list[RetrievedChunk]:
        """Return the most similar chunks, best first.

        Ordering is done by cosine *distance*, which is what the HNSW index is
        built on -- ordering by a computed similarity expression instead would
        prevent the index from being used and silently turn every search into a
        sequential scan. The conversion to similarity happens after retrieval.
        """
        distance = DocumentChunk.embedding.cosine_distance(embedding)

        statement = (
            select(
                DocumentChunk.id,
                DocumentChunk.document_id,
                Document.filename,
                DocumentChunk.chunk_index,
                DocumentChunk.text,
                DocumentChunk.page,
                distance.label("distance"),
            )
            .join(Document, Document.id == DocumentChunk.document_id)
            .order_by(distance)
            .limit(limit)
        )

        rows = (await self._session.execute(statement)).all()

        results = []
        for row in rows:
            similarity = 1.0 - float(row.distance)
            if similarity < min_similarity:
                # Rows come back ordered, so everything after this is worse.
                break
            results.append(
                RetrievedChunk(
                    chunk_id=row.id,
                    document_id=row.document_id,
                    document_filename=row.filename,
                    chunk_index=row.chunk_index,
                    text=row.text,
                    page=row.page,
                    similarity=similarity,
                )
            )

        logger.info(
            "Vector search completed",
            extra={
                "candidates": len(rows),
                "returned": len(results),
                "min_similarity": min_similarity,
            },
        )
        return results

    async def delete_document_chunks(self, document_id: uuid.UUID) -> None:
        """Remove every chunk of a document, used when re-ingesting."""
        chunks = (
            await self._session.execute(
                select(DocumentChunk).where(DocumentChunk.document_id == document_id)
            )
        ).scalars()
        for chunk in chunks:
            await self._session.delete(chunk)
        await self._session.flush()
