"""Data access for documents.

Keeps query construction out of the services, so the ingestion pipeline reads as
a sequence of steps rather than a mix of orchestration and SQL.
"""

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Document, DocumentChunk, DocumentStatus


class DocumentRepository:
    """Reads and writes document records."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_pending(
        self,
        *,
        filename: str,
        content_type: str,
        metadata: dict[str, Any] | None = None,
    ) -> Document:
        """Insert a document that has been accepted but not yet processed.

        Creating the row before the work is what lets the API answer `202` with
        an id the client can poll. It only became safe with the worker: the row
        is committed by the request, and every later state change happens in the
        worker's own transaction. When ingestion ran inside the request, a
        failure rolled the row back along with everything else, so the status it
        carried was a fiction.
        """
        document = Document(
            filename=filename,
            content_type=content_type,
            status=DocumentStatus.PENDING,
            chunk_count=0,
            doc_metadata=metadata or {},
        )
        self._session.add(document)
        await self._session.flush()
        return document

    async def mark_processing(self, document: Document) -> None:
        """Record that a worker has claimed the document."""
        document.status = DocumentStatus.PROCESSING
        await self._session.flush()

    async def mark_ready(self, document: Document, chunk_count: int) -> None:
        """Record successful ingestion."""
        document.status = DocumentStatus.READY
        document.chunk_count = chunk_count
        await self._session.flush()

    async def mark_failed(self, document: Document, reason: str) -> None:
        """Record a failure and why it happened.

        The reason is the safe, domain-level message -- never a vendor error,
        which can carry an endpoint or part of a key, and which is read back by
        clients through the status endpoint.
        """
        document.status = DocumentStatus.FAILED
        document.doc_metadata = {**document.doc_metadata, "failure_reason": reason}
        await self._session.flush()

    async def get(self, document_id: uuid.UUID) -> Document | None:
        """Fetch a document by id."""
        return await self._session.get(Document, document_id)

    async def list_documents(self, *, limit: int = 50, offset: int = 0) -> list[Document]:
        """List documents, newest first."""
        result = await self._session.execute(
            select(Document).order_by(Document.created_at.desc()).limit(limit).offset(offset)
        )
        return list(result.scalars())

    async def count_documents(self) -> int:
        """Total number of documents."""
        result = await self._session.execute(select(func.count()).select_from(Document))
        return int(result.scalar_one())

    async def count_chunks(self) -> int:
        """Total number of stored chunks."""
        result = await self._session.execute(select(func.count()).select_from(DocumentChunk))
        return int(result.scalar_one())
