"""Request and response schemas for document endpoints."""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class UploadResponse(BaseModel):
    """Result of a document upload."""

    document_id: uuid.UUID = Field(description="Identifier of the stored document")
    filename: str
    chunk_count: int = Field(description="Number of indexed chunks")
    status: str = Field(description="Ingestion status: ready or failed")


class DocumentSummary(BaseModel):
    """A document as listed to the client."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    filename: str
    content_type: str
    status: str
    chunk_count: int
    created_at: datetime


class DocumentListResponse(BaseModel):
    """A page of documents."""

    total: int
    documents: list[DocumentSummary]
