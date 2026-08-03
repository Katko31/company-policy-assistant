"""Extracting text from uploaded files.

Each format produces the same thing -- a list of `TextChunk` -- so the rest of
the pipeline does not branch on file type.

CSV is handled differently from the other two. A row of a policy table is
already a self-contained statement, so splitting it by length would be actively
harmful: one row becomes one chunk, and the cleaning happens with Polars.
"""

import csv
import io
from enum import StrEnum

import polars as pl
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from app.core.exceptions import IngestionError
from app.core.logging import get_logger
from app.services.chunking import (
    DEFAULT_CHUNK_OVERLAP,
    DEFAULT_CHUNK_SIZE,
    TextChunk,
    chunk_text,
    normalise_whitespace,
)

logger = get_logger(__name__)


class SupportedContentType(StrEnum):
    """File types the ingestion pipeline accepts."""

    PDF = "application/pdf"
    TXT = "text/plain"
    CSV = "text/csv"


# Browsers and clients are inconsistent about CSV in particular, so the
# extension is the more reliable signal and the declared type is a fallback.
_EXTENSION_TO_TYPE = {
    ".pdf": SupportedContentType.PDF,
    ".txt": SupportedContentType.TXT,
    ".md": SupportedContentType.TXT,
    ".csv": SupportedContentType.CSV,
}


def detect_content_type(filename: str, declared: str | None) -> SupportedContentType:
    """Determine the file type, preferring the extension over the declared type.

    Raises:
        IngestionError: The type is not supported.
    """
    suffix = filename.lower().rsplit(".", 1)
    extension = f".{suffix[-1]}" if len(suffix) == 2 else ""

    if extension in _EXTENSION_TO_TYPE:
        return _EXTENSION_TO_TYPE[extension]

    if declared:
        normalised = declared.split(";")[0].strip().lower()
        for content_type in SupportedContentType:
            if normalised == content_type.value:
                return content_type
        # Several clients send this for .csv files.
        if normalised in {"application/csv", "application/vnd.ms-excel"}:
            return SupportedContentType.CSV

    raise IngestionError(
        "Unsupported file type. Upload a PDF, TXT or CSV file.",
        detail=f"filename={filename!r} declared={declared!r}",
    )


def extract_chunks(
    content: bytes,
    content_type: SupportedContentType,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_CHUNK_OVERLAP,
) -> list[TextChunk]:
    """Turn raw file bytes into chunks ready for embedding."""
    match content_type:
        case SupportedContentType.PDF:
            return _extract_pdf(content, chunk_size=chunk_size, overlap=overlap)
        case SupportedContentType.TXT:
            return _extract_txt(content, chunk_size=chunk_size, overlap=overlap)
        case SupportedContentType.CSV:
            return _extract_csv(content)


def _decode(content: bytes) -> str:
    """Decode bytes to text, tolerating a non-UTF-8 source.

    Policy documents are often exported from Windows tooling in cp1252. Failing
    the whole upload over one stray byte would be unhelpful, so decoding falls
    back and then replaces anything still undecodable.
    """
    for encoding in ("utf-8", "cp1252"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    return content.decode("utf-8", errors="replace")


def _extract_txt(content: bytes, *, chunk_size: int, overlap: int) -> list[TextChunk]:
    """Extract chunks from a plain text file."""
    text = _decode(content)
    if not text.strip():
        raise IngestionError("The uploaded file contains no text.")
    return chunk_text(text, chunk_size=chunk_size, overlap=overlap)


def _extract_pdf(content: bytes, *, chunk_size: int, overlap: int) -> list[TextChunk]:
    """Extract chunks from a PDF, one page at a time.

    Chunking per page keeps page numbers accurate, which is what makes a
    citation useful: "travel_policy.pdf, page 2" can be checked by a human,
    while a document-level reference cannot.
    """
    try:
        reader = PdfReader(io.BytesIO(content))
    except (PdfReadError, ValueError) as exc:
        raise IngestionError(
            "The PDF file could not be read.",
            detail=f"{type(exc).__name__}: {exc}",
        ) from exc

    if reader.is_encrypted:
        raise IngestionError("Encrypted PDF files are not supported.")

    chunks: list[TextChunk] = []
    for page_number, page in enumerate(reader.pages, start=1):
        try:
            page_text = page.extract_text() or ""
        except Exception as exc:  # pypdf raises assorted errors on damaged pages
            logger.warning(
                "Skipping a page that could not be extracted",
                extra={"page": page_number, "detail": type(exc).__name__},
            )
            continue

        if not page_text.strip():
            # Usually a scanned page: it holds an image, not text. OCR is out of
            # scope, so it is skipped rather than stored as an empty chunk.
            continue

        chunks.extend(
            chunk_text(
                page_text,
                chunk_size=chunk_size,
                overlap=overlap,
                page=page_number,
                start_index=len(chunks),
            )
        )

    if not chunks:
        raise IngestionError(
            "No text could be extracted from the PDF. "
            "It may consist of scanned images, which are not supported."
        )
    return chunks


def _extract_csv(content: bytes) -> list[TextChunk]:
    """Clean a CSV with Polars and turn each row into a chunk.

    Uses the lazy API: `scan_csv` builds a query plan and nothing executes until
    `collect()`, so the cleaning steps are optimised together and applied in one
    pass rather than materialising an intermediate frame per operation.

    One row becomes one chunk. Policy rows are self-contained statements, so
    length-based splitting would only break them apart.
    """
    text = _decode(content)
    if not text.strip():
        raise IngestionError("The uploaded file contains no data.")

    try:
        frame = (
            pl.scan_csv(
                io.StringIO(text),
                has_header=True,
                truncate_ragged_lines=True,
                infer_schema_length=0,  # read everything as text; these are policies
            )
            # Normalise column names before anything else refers to them.
            .rename(lambda name: name.strip().lower().replace(" ", "_"))
            # Drop rows that are entirely empty: trailing blank lines are the
            # usual culprit and would otherwise become empty chunks.
            .filter(~pl.all_horizontal(pl.all().is_null() | (pl.all().str.strip_chars() == "")))
            # Remove duplicate rows, which are common when policy tables are
            # assembled by hand from several sources.
            .unique(keep="first")
            .collect()
        )
    except Exception as exc:
        raise IngestionError(
            "The CSV file could not be parsed.",
            detail=f"{type(exc).__name__}: {exc}",
        ) from exc

    if frame.height == 0:
        raise IngestionError("The CSV file contains no usable rows.")

    chunks: list[TextChunk] = []
    for row in frame.iter_rows(named=True):
        rendered = _render_row(row)
        if rendered:
            chunks.append(TextChunk(rendered, len(chunks), None))

    if not chunks:
        raise IngestionError("The CSV file contains no usable rows.")

    logger.info(
        "CSV processed",
        extra={"rows_kept": len(chunks), "columns": frame.width},
    )
    return chunks


def _render_row(row: dict[str, object]) -> str:
    """Render a CSV row as readable text.

    Column names are kept alongside values because they carry meaning: "category:
    accommodation, limit: 220 EUR" embeds and reads far better than a bare
    "accommodation, 220 EUR", both for retrieval and in a citation.
    """
    parts = [
        f"{column}: {str(value).strip()}"
        for column, value in row.items()
        if value is not None and str(value).strip()
    ]
    return normalise_whitespace(", ".join(parts))


def rows_to_csv_text(rows: list[dict[str, str]]) -> str:
    """Serialise rows back to CSV text. Used by tests and sample data tooling."""
    if not rows:
        return ""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()
