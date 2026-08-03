"""Tests for ingestion ordering and upload limits.

These pin down properties that are invisible in the happy path but matter under
load: that no database work happens while waiting on the embedding provider, and
that a failed upload writes nothing.
"""

import pytest

from app.core.exceptions import IngestionError
from app.integrations.vector_store.base import ChunkToStore
from app.pipelines.ingestion_pipeline import IngestionPipeline


class _RecordingEmbedder:
    """Embedder that records what the database was doing while it ran."""

    dimensions = 1536
    model_name = "recording"

    def __init__(self, journal: list[str]) -> None:
        self._journal = journal

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        self._journal.append("embed")
        return [[0.0] * 1535 + [1.0] for _ in texts]

    async def embed_query(self, text: str) -> list[float]:
        return [0.0] * 1535 + [1.0]


class _RecordingRepository:
    """Repository stub that journals writes instead of performing them."""

    def __init__(self, journal: list[str]) -> None:
        self._journal = journal
        self.created = 0

    async def create_ready(self, **kwargs: object) -> object:
        self._journal.append("db_write")
        self.created += 1

        class _Document:
            id = __import__("uuid").uuid4()

        return _Document()


class _RecordingStore:
    """Vector store stub that journals inserts."""

    def __init__(self, journal: list[str]) -> None:
        self._journal = journal

    async def add_chunks(self, chunks: list[ChunkToStore]) -> int:
        self._journal.append("db_write")
        return len(chunks)


def _pipeline(journal: list[str]) -> tuple[IngestionPipeline, _RecordingRepository]:
    repository = _RecordingRepository(journal)
    pipeline = IngestionPipeline(
        session=None,  # type: ignore[arg-type]  # unused by these stubs
        embedding_client=_RecordingEmbedder(journal),
        repository=repository,  # type: ignore[arg-type]
        vector_store=_RecordingStore(journal),  # type: ignore[arg-type]
    )
    return pipeline, repository


async def test_no_database_work_precedes_embedding() -> None:
    """Embedding must finish before the first write.

    Writing first would open a transaction that then stays `idle in
    transaction` for the whole embedding phase -- seconds locally, minutes
    against Azure for a large document. That exceeds
    idle_in_transaction_session_timeout, so PostgreSQL kills the session
    mid-ingestion, and until then a pooled connection is held doing nothing but
    waiting on the network.
    """
    journal: list[str] = []
    pipeline, _ = _pipeline(journal)

    await pipeline.ingest(
        content=b"Hotel bookings are limited to 220 EUR per night.",
        filename="policy.txt",
        declared_content_type="text/plain",
    )

    assert journal.index("embed") < journal.index("db_write")


async def test_failed_extraction_writes_nothing() -> None:
    """A document that cannot be extracted must leave no row behind.

    An earlier version created a pending row first and marked it FAILED on
    error. That never worked: the request transaction is rolled back whole when
    the error propagates, so the failure record vanished with it. Writing
    nothing at all is the honest behaviour, and this test states it.
    """
    journal: list[str] = []
    pipeline, repository = _pipeline(journal)

    with pytest.raises(IngestionError):
        await pipeline.ingest(
            content=b"Category,Limit\n,\n",
            filename="empty.csv",
            declared_content_type="text/csv",
        )

    assert repository.created == 0
    assert "db_write" not in journal


async def test_unsupported_type_is_rejected_before_any_work() -> None:
    """An unsupported file never reaches extraction or embedding."""
    journal: list[str] = []
    pipeline, repository = _pipeline(journal)

    with pytest.raises(IngestionError, match="Unsupported file type"):
        await pipeline.ingest(
            content=b"PK\x03\x04",
            filename="archive.zip",
            declared_content_type="application/zip",
        )

    assert journal == []
    assert repository.created == 0
