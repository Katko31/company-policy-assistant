"""Request and response schemas for document endpoints."""

import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from app.db.models import DocumentStatus


class UploadAcceptedResponse(BaseModel):
    """Acknowledgement that an upload was accepted for processing.

    Deliberately carries no chunk count: nothing has been extracted yet. Naming
    the polling URL saves the client from constructing it and makes the
    asynchronous contract obvious from the response alone.
    """

    document_id: uuid.UUID = Field(description="Identifier to poll for progress")
    filename: str
    status: DocumentStatus = Field(description="Always 'pending' at this point")
    status_url: str = Field(description="Where to poll for the outcome")


class DocumentStatusResponse(BaseModel):
    """Where a document is in the ingestion pipeline."""

    document_id: uuid.UUID
    filename: str
    status: DocumentStatus
    chunk_count: int = Field(description="Indexed passages; 0 until processing completes")
    created_at: datetime
    failure_reason: str | None = Field(
        default=None,
        description="Why processing failed. Present only for failed documents.",
    )


class DocumentSummary(BaseModel):
    """A document as listed to the client.

    Carries `failure_reason` like the single-document response, so a list can
    say why a document failed without one more request per failed row.
    """

    id: uuid.UUID
    filename: str
    content_type: str
    status: DocumentStatus
    chunk_count: int
    created_at: datetime
    failure_reason: str | None = Field(
        default=None,
        description="Why processing failed. Present only for failed documents.",
    )


class DocumentListResponse(BaseModel):
    """A page of documents."""

    total: int
    documents: list[DocumentSummary]
