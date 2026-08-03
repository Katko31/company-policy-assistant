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

    async def create_ready(
        self,
        *,
        filename: str,
        content_type: str,
        chunk_count: int,
        metadata: dict[str, Any] | None = None,
    ) -> Document:
        """Insert a document that has already been extracted and embedded.

        The row is written at the end rather than at the start, so the
        transaction stays short and does not span the slow embedding phase.

        This is deliberately the only way to create a document. An earlier
        version inserted a pending row first and updated it to `FAILED` on
        error, which never worked: the request's transaction is rolled back
        whole when the error propagates, taking the failure record with it.
        Recording failures would require a separately committed transaction,
        which this project does not need -- the client gets a precise error and
        the pipeline logs the reason.
        """
        document = Document(
            filename=filename,
            content_type=content_type,
            status=DocumentStatus.READY,
            chunk_count=chunk_count,
            doc_metadata=metadata or {},
        )
        self._session.add(document)
        await self._session.flush()
        return document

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
