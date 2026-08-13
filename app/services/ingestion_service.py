"""Accepting uploads and handing them to a worker.

The request does the minimum that must happen synchronously: check the file type
is supported, stage the bytes, create the row, queue the task. Everything slow --
extraction, embedding, indexing -- belongs to the worker.

Order matters in the failure cases, and there are two worth naming:

  - The type check runs *before* anything is written. Rejecting an unsupported
    file is instant and needs no worker, so the client gets a 400 rather than a
    202 followed by a failure it has to poll for.
  - The row is committed *before* the task is queued. Queue-first would let a
    worker start on a document that does not exist yet, which either crashes the
    task or forces it to wait for a row that may never arrive.
"""

import uuid
from pathlib import Path

from celery import Celery
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import IngestionError
from app.core.logging import get_logger
from app.db.models import Document
from app.repositories.document_repository import DocumentRepository
from app.services.extraction import detect_content_type

logger = get_logger(__name__)


class IngestionService:
    """Accepts an upload and schedules its processing."""

    def __init__(
        self,
        *,
        session: AsyncSession,
        repository: DocumentRepository,
        celery_app: Celery,
        settings: Settings,
    ) -> None:
        self._session = session
        self._repository = repository
        self._celery = celery_app
        self._settings = settings

    async def accept_upload(
        self,
        *,
        content: bytes,
        filename: str,
        declared_content_type: str | None,
    ) -> Document:
        """Stage an upload and queue it for processing.

        Returns:
            The document row, in the PENDING state, whose id the client polls.

        Raises:
            IngestionError: The file type is unsupported or staging failed.
        """
        # Cheap and synchronous: no point accepting a .zip only to fail later.
        content_type = detect_content_type(filename, declared_content_type)

        document = await self._repository.create_pending(
            filename=filename,
            content_type=content_type.value,
            metadata={"size_bytes": len(content)},
        )

        stored_path = self._stage(document.id, content)

        # Committed before queueing: a worker must never find the row missing.
        await self._session.commit()

        self._celery.send_task(
            "ingest_document",
            args=[str(document.id), str(stored_path)],
        )

        logger.info(
            "Upload accepted and queued",
            extra={
                "document_id": str(document.id),
                "document_filename": filename,
                "size_bytes": len(content),
            },
        )
        return document

    def _stage(self, document_id: uuid.UUID, content: bytes) -> Path:
        """Write the upload where the worker can read it.

        Named by document id rather than by the original filename: two people
        uploading `policy.pdf` must not overwrite each other, and a filename
        from a client is untrusted input that could contain path separators.
        """
        directory = Path(self._settings.upload_storage_path)
        directory.mkdir(parents=True, exist_ok=True)

        stored_path = directory / f"{document_id}.upload"
        try:
            stored_path.write_bytes(content)
        except OSError as exc:
            raise IngestionError(
                "The upload could not be staged for processing.",
                detail=f"{type(exc).__name__}",
            ) from exc

        return stored_path
