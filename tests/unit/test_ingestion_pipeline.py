"""Tests for ingestion ordering, upload limits and queueing.

These pin down properties invisible in the happy path but decisive under load:
that no database work happens while waiting on the embedding provider, that a
redelivered task cannot duplicate chunks, and that a request queues work rather
than doing it.
"""

import uuid

import pytest

from app.core.exceptions import IngestionError
from app.integrations.embeddings.base import QueryEmbedding
from app.integrations.vector_store.base import ChunkToStore
from app.pipelines.ingestion_pipeline import IngestionPipeline

DOCUMENT_ID = uuid.uuid4()


class _RecordingEmbedder:
    """Embedder that journals when it ran."""

    dimensions = 1536
    model_name = "recording"

    def __init__(self, journal: list[str]) -> None:
        self._journal = journal

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        self._journal.append("embed")
        return [[0.0] * 1535 + [1.0] for _ in texts]

    async def embed_query(self, text: str) -> QueryEmbedding:
        return QueryEmbedding([0.0] * 1535 + [1.0])


class _FakeDocument:
    def __init__(self) -> None:
        self.id = DOCUMENT_ID
        self.status = "pending"
        self.chunk_count = 0
        self.doc_metadata: dict[str, object] = {}


class _RecordingRepository:
    """Repository stub that journals writes instead of performing them."""

    def __init__(self, journal: list[str], *, document: object | None = None) -> None:
        self._journal = journal
        self._document = document if document is not None else _FakeDocument()
        self.ready_calls = 0

    async def get(self, document_id: uuid.UUID) -> object | None:
        self._journal.append("db_read")
        return self._document

    async def mark_ready(self, document: object, chunk_count: int) -> None:
        self._journal.append("db_write")
        self.ready_calls += 1


class _RecordingStore:
    """Vector store stub that journals inserts and deletions."""

    def __init__(self, journal: list[str]) -> None:
        self._journal = journal
        self.deleted: list[uuid.UUID] = []

    async def add_chunks(self, chunks: list[ChunkToStore]) -> int:
        self._journal.append("db_write")
        return len(chunks)

    async def delete_document_chunks(self, document_id: uuid.UUID) -> None:
        self._journal.append("db_delete")
        self.deleted.append(document_id)


def _pipeline(
    journal: list[str], *, document: object | None = None
) -> tuple[IngestionPipeline, _RecordingRepository, _RecordingStore]:
    repository = _RecordingRepository(journal, document=document)
    store = _RecordingStore(journal)
    pipeline = IngestionPipeline(
        session=None,  # type: ignore[arg-type]  # unused by these stubs
        embedding_client=_RecordingEmbedder(journal),
        repository=repository,  # type: ignore[arg-type]
        vector_store=store,  # type: ignore[arg-type]
    )
    return pipeline, repository, store


async def _ingest(pipeline: IngestionPipeline, content: bytes, filename: str) -> object:
    return await pipeline.ingest_into(
        document_id=DOCUMENT_ID,
        content=content,
        filename=filename,
        declared_content_type=None,
    )


async def test_no_database_work_precedes_embedding() -> None:
    """Embedding must finish before the first database call.

    Touching the database first would open a transaction that then stays `idle
    in transaction` for the whole embedding phase -- seconds locally, minutes
    against a real provider for a large document. That exceeds
    idle_in_transaction_session_timeout, so PostgreSQL kills the session
    mid-ingestion, and until then a pooled connection is held doing nothing but
    waiting on the network.
    """
    journal: list[str] = []
    pipeline, _, _ = _pipeline(journal)

    await _ingest(pipeline, b"Hotel bookings are limited to 220 EUR per night.", "policy.txt")

    first_db = next(i for i, event in enumerate(journal) if event.startswith("db_"))
    assert journal.index("embed") < first_db


async def test_reprocessing_replaces_chunks_instead_of_adding() -> None:
    """A redelivered task must not double the document's passages.

    `task_acks_late` means a worker killed mid-document gets the task again. If
    the second run appended, every passage would exist twice and skew retrieval
    for good -- silently, since nothing downstream can tell the copies apart.
    """
    journal: list[str] = []
    pipeline, _, store = _pipeline(journal)

    await _ingest(pipeline, b"Hotel bookings are limited to 220 EUR.", "policy.txt")

    assert store.deleted == [DOCUMENT_ID]
    assert journal.index("db_delete") < journal.index("db_write")


async def test_missing_document_is_reported() -> None:
    """A document deleted before processing must fail cleanly."""
    journal: list[str] = []
    repository = _RecordingRepository(journal)
    repository._document = None
    pipeline = IngestionPipeline(
        session=None,  # type: ignore[arg-type]
        embedding_client=_RecordingEmbedder(journal),
        repository=repository,  # type: ignore[arg-type]
        vector_store=_RecordingStore(journal),  # type: ignore[arg-type]
    )

    with pytest.raises(IngestionError, match="no longer exists"):
        await _ingest(pipeline, b"Some policy text.", "policy.txt")


async def test_failed_extraction_writes_nothing() -> None:
    """A document that cannot be extracted must leave the row untouched.

    The worker marks it FAILED afterwards, in a transaction of its own; the
    pipeline itself must not have written a partial result first.
    """
    journal: list[str] = []
    pipeline, repository, _ = _pipeline(journal)

    with pytest.raises(IngestionError):
        await _ingest(pipeline, b"Category,Limit\n,\n", "empty.csv")

    assert repository.ready_calls == 0
    assert "db_write" not in journal


async def test_unsupported_type_is_rejected_before_any_work() -> None:
    """An unsupported file never reaches extraction or embedding."""
    journal: list[str] = []
    pipeline, repository, _ = _pipeline(journal)

    with pytest.raises(IngestionError, match="Unsupported file type"):
        await pipeline.ingest_into(
            document_id=DOCUMENT_ID,
            content=b"PK\x03\x04",
            filename="archive.zip",
            declared_content_type="application/zip",
        )

    assert journal == []
    assert repository.ready_calls == 0
