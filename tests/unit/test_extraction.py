"""Tests for file type detection and text extraction."""

import pytest

from app.core.exceptions import IngestionError
from app.services.extraction import (
    SupportedContentType,
    detect_content_type,
    extract_chunks,
)


class TestContentTypeDetection:
    """The extension is trusted over the declared type.

    Clients are inconsistent about CSV in particular: browsers variously send
    application/vnd.ms-excel, application/csv or nothing at all.
    """

    def test_extension_wins_over_declared_type(self) -> None:
        detected = detect_content_type("policies.csv", "application/vnd.ms-excel")

        assert detected is SupportedContentType.CSV

    @pytest.mark.parametrize(
        ("filename", "expected"),
        [
            ("travel_policy.txt", SupportedContentType.TXT),
            ("notes.md", SupportedContentType.TXT),
            ("handbook.PDF", SupportedContentType.PDF),
            ("rules.csv", SupportedContentType.CSV),
        ],
    )
    def test_supported_extensions(self, filename: str, expected: SupportedContentType) -> None:
        assert detect_content_type(filename, None) is expected

    def test_declared_type_used_when_extension_is_missing(self) -> None:
        assert detect_content_type("policy", "text/plain") is SupportedContentType.TXT

    def test_unsupported_type_is_rejected(self) -> None:
        with pytest.raises(IngestionError, match="Unsupported file type"):
            detect_content_type("archive.zip", "application/zip")


class TestTextExtraction:
    def test_plain_text_is_chunked(self) -> None:
        content = b"Hotel bookings are limited to 220 EUR per night."

        chunks = extract_chunks(content, SupportedContentType.TXT)

        assert len(chunks) == 1
        assert "220 EUR" in chunks[0].text

    def test_non_utf8_text_is_decoded(self) -> None:
        """Windows-exported documents are often cp1252, not UTF-8.

        Rejecting the upload over one stray byte would be unhelpful when the
        text is otherwise perfectly readable.
        """
        content = "Café allowance is 40 EUR".encode("cp1252")

        chunks = extract_chunks(content, SupportedContentType.TXT)

        assert "allowance" in chunks[0].text

    def test_empty_text_file_is_rejected(self) -> None:
        with pytest.raises(IngestionError, match="no text"):
            extract_chunks(b"   \n  ", SupportedContentType.TXT)


class TestCsvExtraction:
    """CSV cleaning runs through the Polars lazy API."""

    def test_each_row_becomes_one_chunk_with_column_names(self) -> None:
        """Column names are kept because they carry the meaning.

        "category: accommodation, limit: 220 EUR" both embeds and reads far
        better than a bare "accommodation, 220 EUR".
        """
        content = b"Category,Limit\naccommodation,220 EUR per night\n"

        chunks = extract_chunks(content, SupportedContentType.CSV)

        assert len(chunks) == 1
        assert "category: accommodation" in chunks[0].text
        assert "limit: 220 EUR per night" in chunks[0].text

    def test_duplicate_rows_are_removed(self) -> None:
        """Hand-assembled policy tables often repeat rows."""
        content = b"Category,Limit\nmeals,40 EUR\nmeals,40 EUR\naccommodation,220 EUR\n"

        chunks = extract_chunks(content, SupportedContentType.CSV)

        assert len(chunks) == 2

    def test_blank_rows_are_removed(self) -> None:
        """Trailing blank lines would otherwise become empty chunks."""
        content = b"Category,Limit\nmeals,40 EUR\n,\n\n"

        chunks = extract_chunks(content, SupportedContentType.CSV)

        assert len(chunks) == 1

    def test_column_names_are_normalised(self) -> None:
        """Header casing and spacing must not leak into the indexed text."""
        content = b"  Category Name ,Daily Limit\nmeals,40 EUR\n"

        chunks = extract_chunks(content, SupportedContentType.CSV)

        assert "category_name:" in chunks[0].text
        assert "daily_limit:" in chunks[0].text

    def test_empty_columns_are_skipped_in_output(self) -> None:
        """A missing value should not render as a dangling "notes: "."""
        content = b"Category,Notes\nmeals,\n"

        chunks = extract_chunks(content, SupportedContentType.CSV)

        assert "notes" not in chunks[0].text
        assert "category: meals" in chunks[0].text

    def test_csv_without_usable_rows_is_rejected(self) -> None:
        with pytest.raises(IngestionError, match=r"no usable rows|no data"):
            extract_chunks(b"Category,Limit\n,\n", SupportedContentType.CSV)


class TestPdfExtraction:
    def test_corrupt_pdf_is_rejected_with_a_safe_message(self) -> None:
        """The client gets a clear message, not a parser traceback."""
        with pytest.raises(IngestionError) as exc_info:
            extract_chunks(b"not a pdf at all", SupportedContentType.PDF)

        assert "PDF" in exc_info.value.message
