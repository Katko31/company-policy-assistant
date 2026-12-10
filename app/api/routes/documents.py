"""Document endpoints.

Thin by design: validate the HTTP input, hand off to the service, shape the
response. Everything else lives in services and pipelines.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, File, Query, UploadFile, status

from app.api.dependencies import (
    DocumentRepositoryDep,
    IngestionServiceDep,
)
from app.api.responses import INVALID_REQUEST, MALFORMED_BODY, error_responses
from app.core.exceptions import IngestionError, NotFoundError
from app.core.logging import get_logger
from app.schemas.documents import (
    DocumentListResponse,
    DocumentStatusResponse,
    DocumentSummary,
    UploadAcceptedResponse,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/documents", tags=["documents"])

# Uploads are read fully into memory before staging, so the limit bounds memory
# use, not merely tidiness. Policy documents are far smaller than this.
MAX_UPLOAD_BYTES = 10 * 1024 * 1024

# Read in pieces so the limit is enforced *while* reading. `await file.read()`
# followed by a length check enforces nothing: by then the payload is already
# in memory, and a client could send a gigabyte against a 10 MB limit.
_READ_CHUNK_BYTES = 64 * 1024


async def _read_within_limit(file: UploadFile, limit: int) -> bytes:
    """Read an upload, aborting as soon as it exceeds the limit."""
    if file.size is not None and file.size > limit:
        # Cheap rejection when the client declares a size. Not sufficient on its
        # own -- the value comes from the client -- so the loop below still
        # enforces the bound.
        raise IngestionError(
            f"The file is too large. The limit is {limit // (1024 * 1024)} MB.",
            detail=f"declared size={file.size}",
        )

    pieces: list[bytes] = []
    total = 0

    while chunk := await file.read(_READ_CHUNK_BYTES):
        total += len(chunk)
        if total > limit:
            raise IngestionError(
                f"The file is too large. The limit is {limit // (1024 * 1024)} MB.",
                detail=f"aborted after {total} bytes",
            )
        pieces.append(chunk)

    return b"".join(pieces)


@router.post(
    "/upload",
    response_model=UploadAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Upload a policy document for processing",
    responses=error_responses(
        {
            400: f"The file is empty, too large, or of an unsupported type. {MALFORMED_BODY}",
            422: INVALID_REQUEST,
            503: "The processing queue is unavailable; nothing was stored",
        }
    ),
)
async def upload_document(
    service: IngestionServiceDep,
    file: Annotated[UploadFile, File(description="PDF, TXT or CSV policy document")],
) -> UploadAcceptedResponse:
    """Accept a document and queue it for indexing.

    Returns `202 Accepted`, not `201`: the document exists but is not yet
    searchable. Extraction and embedding happen in a worker, because embedding a
    large document takes long enough that holding an HTTP connection open for it
    is the wrong shape -- it ties up a request worker, and any proxy timeout in
    between turns a working upload into an error.

    Poll `GET /api/v1/documents/{id}` for the outcome.
    """
    filename = file.filename or "unnamed"

    content = await _read_within_limit(file, MAX_UPLOAD_BYTES)
    if not content:
        raise IngestionError("The uploaded file is empty.")

    document = await service.accept_upload(
        content=content,
        filename=filename,
        declared_content_type=file.content_type,
    )

    return UploadAcceptedResponse(
        document_id=document.id,
        filename=document.filename,
        status=document.status,
        status_url=f"/api/v1/documents/{document.id}",
    )


@router.get(
    "/{document_id}",
    response_model=DocumentStatusResponse,
    summary="Check the processing status of a document",
    responses=error_responses({404: "No such document", 422: INVALID_REQUEST}),
)
async def get_document(
    document_id: uuid.UUID,
    repository: DocumentRepositoryDep,
) -> DocumentStatusResponse:
    """Report where a document is in the ingestion pipeline.

    `failure_reason` is populated only for failed documents, and carries the
    domain-level message -- never a vendor error, which could leak an endpoint
    or part of a key.
    """
    document = await repository.get(document_id)
    if document is None:
        raise NotFoundError("No document with that id.")

    return DocumentStatusResponse(
        document_id=document.id,
        filename=document.filename,
        status=document.status,
        chunk_count=document.chunk_count,
        created_at=document.created_at,
        failure_reason=document.doc_metadata.get("failure_reason"),
    )


@router.get(
    "",
    response_model=DocumentListResponse,
    summary="List uploaded documents",
    responses=error_responses({422: INVALID_REQUEST}),
)
async def list_documents(
    repository: DocumentRepositoryDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DocumentListResponse:
    """Return uploaded documents, newest first."""
    documents = await repository.list_documents(limit=limit, offset=offset)
    total = await repository.count_documents()

    return DocumentListResponse(
        total=total,
        documents=[
            DocumentSummary(
                id=document.id,
                filename=document.filename,
                content_type=document.content_type,
                status=document.status,
                chunk_count=document.chunk_count,
                created_at=document.created_at,
                failure_reason=document.doc_metadata.get("failure_reason"),
            )
            for document in documents
        ],
    )
