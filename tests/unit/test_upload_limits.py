"""Tests for the upload size limit.

The limit exists to bound memory, so it has to be enforced *while* reading. A
check performed after reading enforces nothing: by then the data is already in
memory and the damage is done.
"""

import io

import pytest
from fastapi import UploadFile

from app.api.routes.documents import _read_within_limit
from app.core.exceptions import IngestionError


class _CountingFile(io.BytesIO):
    """Tracks how much was actually read off the wire."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.bytes_read = 0

    def read(self, size: int = -1, /) -> bytes:
        piece = super().read(size)
        self.bytes_read += len(piece)
        return piece


async def test_content_within_the_limit_is_returned_intact() -> None:
    """A normal upload passes through unchanged."""
    payload = b"Hotel bookings are limited to 220 EUR per night."
    upload = UploadFile(filename="policy.txt", file=io.BytesIO(payload))

    assert await _read_within_limit(upload, limit=1024) == payload


async def test_oversized_upload_is_aborted_partway() -> None:
    """Reading stops as soon as the limit is passed.

    The assertion that matters is not just that an error is raised, but that
    the whole payload was never pulled into memory: a caller could otherwise
    send far more than the limit and exhaust memory before being rejected.
    """
    limit = 128 * 1024
    payload = b"x" * (limit * 8)
    source = _CountingFile(payload)
    upload = UploadFile(filename="huge.txt", file=source)

    with pytest.raises(IngestionError, match="too large"):
        await _read_within_limit(upload, limit=limit)

    assert source.bytes_read < len(payload)


async def test_declared_size_rejects_early() -> None:
    """A declared size over the limit is refused without reading anything.

    Cheap first check. It is not sufficient on its own, because the size comes
    from the client, which is why the streaming bound still applies.
    """
    source = _CountingFile(b"x" * 4096)
    upload = UploadFile(
        filename="huge.txt",
        file=source,
        size=50 * 1024 * 1024,
    )

    with pytest.raises(IngestionError, match="too large"):
        await _read_within_limit(upload, limit=1024)

    assert source.bytes_read == 0


async def test_empty_upload_returns_empty_bytes() -> None:
    """An empty file is not an error here; the route reports it."""
    upload = UploadFile(filename="empty.txt", file=io.BytesIO(b""))

    assert await _read_within_limit(upload, limit=1024) == b""
