"""Document endpoints.

Thin by design: validate the HTTP input, hand off to the pipeline, shape the
response. Everything else lives in services and pipelines.
"""

from typing import Annotated

from fastapi import APIRouter, File, Query, UploadFile, status

from app.api.dependencies import (
    DocumentRepositoryDep,
    IngestionPipelineDep,
    SettingsDep,
)
from app.core.exceptions import IngestionError
from app.core.logging import get_logger
from app.schemas.documents import (
    DocumentListResponse,
    DocumentSummary,
    UploadResponse,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/documents", tags=["documents"])

# Uploads are read fully into memory to be chunked, so the limit exists to bound
# memory use, not merely to be tidy. Policy documents are far smaller than this.
MAX_UPLOAD_BYTES = 10 * 1024 * 1024

# Read granularity. Small enough that an oversized upload is rejected after a
# bounded amount of data, large enough to avoid excessive await churn.
_READ_CHUNK_BYTES = 64 * 1024


async def _read_within_limit(file: UploadFile, limit: int) -> bytes:
    """Read an upload, aborting as soon as it exceeds the limit.

    Reading the whole file and then checking its length would enforce nothing:
    a caller could send a gigabyte and exhaust memory before the check ran. The
    declared size is consulted first as a cheap early rejection, but it is
    supplied by the client and cannot be trusted, so the streaming loop is what
    actually enforces the bound.
    """
    limit_mb = limit // (1024 * 1024)

    if file.size is not None and file.size > limit:
        raise IngestionError(
            f"The file is too large. The limit is {limit_mb} MB.",
            detail=f"declared_size={file.size}",
        )

    parts: list[bytes] = []
    total = 0
    while piece := await file.read(_READ_CHUNK_BYTES):
        total += len(piece)
        if total > limit:
            raise IngestionError(
                f"The file is too large. The limit is {limit_mb} MB.",
                detail=f"aborted_after={total}",
            )
        parts.append(piece)

    return b"".join(parts)


@router.post(
    "/upload",
    response_model=UploadResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload a policy document",
    responses={
        400: {"description": "The file is empty, too large, or of an unsupported type"},
    },
)
async def upload_document(
    pipeline: IngestionPipelineDep,
    file: Annotated[UploadFile, File(description="PDF, TXT or CSV policy document")],
) -> UploadResponse:
    """Extract, chunk, embed and index an uploaded document.

    Runs synchronously: with the fake provider it is fast, and a caller that
    gets 201 back knows the document is genuinely searchable. Moving this to a
    background job would need a status endpoint to be useful, which is more
    machinery than this project warrants.
    """
    filename = file.filename or "unnamed"

    content = await _read_within_limit(file, MAX_UPLOAD_BYTES)
    if not content:
        raise IngestionError("The uploaded file is empty.")

    result = await pipeline.ingest(
        content=content,
        filename=filename,
        declared_content_type=file.content_type,
    )

    return UploadResponse(
        document_id=result.document_id,
        filename=result.filename,
        chunk_count=result.chunk_count,
        status=result.status.value,
    )


@router.get(
    "",
    response_model=DocumentListResponse,
    summary="List uploaded documents",
)
async def list_documents(
    repository: DocumentRepositoryDep,
    settings: SettingsDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DocumentListResponse:
    """Return uploaded documents, newest first."""
    documents = await repository.list_documents(limit=limit, offset=offset)
    total = await repository.count_documents()

    return DocumentListResponse(
        total=total,
        documents=[DocumentSummary.model_validate(document) for document in documents],
    )
