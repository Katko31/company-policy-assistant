"""End-to-end ingestion against a real database.

Covers what a unit test cannot: upload over HTTP, staging, the worker's task
body, storage in pgvector, and retrieval of what was stored.

The Celery app is replaced with a recorder, so no broker is needed and no test
waits on a worker. Where the work itself matters, the task function is called
directly -- it is the same code the worker runs, just without the dispatch.
"""

import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from app.api.dependencies import get_embedding_client
from app.core.config import Settings
from app.core.exceptions import IngestionError
from app.db.models import DocumentStatus
from app.db.session import check_database, create_engine, create_session_factory
from app.integrations.embeddings.fake import FakeEmbeddingClient
from app.integrations.vector_store.pgvector_store import PgVectorStore
from app.main import create_app
from app.worker import _ingest
from tests.conftest import RecordedMetrics, skip_or_fail_without_database
from tests.integration.conftest import BrokenQueue, RecordingQueue

pytestmark = pytest.mark.integration

TRAVEL_POLICY = b"""Acme Travel Policy

Hotel bookings in Paris are limited to 220 EUR per night. Bookings above this
limit require written manager approval obtained before the stay.

Flights must be booked in economy class for journeys under six hours.

Meal expenses are reimbursed up to 40 EUR per day in Europe.
"""

POLICIES_CSV = b"""Category,Rule,Limit
accommodation,Hotel booking in Paris,220 EUR per night
meals,Daily meal allowance,40 EUR per day
meals,Daily meal allowance,40 EUR per day
flights,Economy class for short journeys,No extra cost
"""


def _test_embedder() -> FakeEmbeddingClient:
    """The embedder these tests use, regardless of how .env is configured.

    Never the configured provider: with LLM_PROVIDER=openai the suite would call
    the real service on every run, which the specification forbids and which
    bills the developer for running tests.
    """
    return FakeEmbeddingClient(dimensions=Settings().embedding_dimensions)


@pytest.fixture
def client(request: pytest.FixtureRequest) -> Iterator[TestClient]:
    """An application client with a recording Celery and the fake embedder."""
    import asyncio

    engine = create_engine(Settings())
    reachable = asyncio.run(check_database(engine))
    asyncio.run(engine.dispose())

    if not reachable:
        skip_or_fail_without_database(
            request.config,
            "PostgreSQL is not available; run 'make up && make migrate'",
        )

    app = create_app()
    app.dependency_overrides[get_embedding_client] = _test_embedder
    with TestClient(app) as test_client:
        test_client.app.state.task_queue = RecordingQueue()  # type: ignore[attr-defined]
        yield test_client


@pytest_asyncio.fixture
async def store() -> AsyncIterator[PgVectorStore]:
    """A vector store for verifying what ingestion actually wrote."""
    engine = create_engine(Settings())
    factory = create_session_factory(engine)
    async with factory() as session:
        yield PgVectorStore(session)
    await engine.dispose()


def _upload(client: TestClient, name: str, content: bytes, mime: str) -> dict[str, object]:
    """Upload a file and assert it was accepted for processing."""
    response = client.post(
        "/api/v1/documents/upload",
        files={"file": (name, content, mime)},
    )
    assert response.status_code == 202, response.text
    body: dict[str, object] = response.json()
    return body


def _staged_files() -> list[Path]:
    """List staged uploads. Synchronous: filesystem work is blocking."""
    directory = Path(Settings().upload_storage_path)
    return sorted(directory.glob("*.upload")) if directory.exists() else []


def _read_staged(path: Path) -> bytes:
    """Read a staged upload. Synchronous, like the worker's own file access."""
    return path.read_bytes()


def _restore_staged(path: Path, content: bytes) -> None:
    """Put a staged upload back, to reproduce a redelivered task."""
    path.write_bytes(content)


async def _run_queued_task(client: TestClient) -> None:
    """Run the task the upload queued, as the worker would."""
    recorder: RecordingQueue = client.app.state.task_queue  # type: ignore[attr-defined]
    assert recorder.queued, "no task was queued"
    name, args = recorder.queued[-1]
    assert name == "ingest_document"
    await _ingest(uuid.UUID(str(args[0])), Path(str(args[1])), _test_embedder())


def test_upload_is_accepted_and_queued(client: TestClient) -> None:
    """The request returns immediately with something to poll.

    202 rather than 201: the document exists but is not yet searchable.
    """
    body = _upload(client, "travel_policy.txt", TRAVEL_POLICY, "text/plain")

    assert body["status"] == DocumentStatus.PENDING.value
    assert body["status_url"] == f"/api/v1/documents/{body['document_id']}"

    recorder: RecordingQueue = client.app.state.task_queue  # type: ignore[attr-defined]
    assert [name for name, _ in recorder.queued] == ["ingest_document"]


def test_unsupported_type_is_rejected_before_queueing(client: TestClient) -> None:
    """An unsupported file fails fast instead of becoming a queued failure.

    The check is instant and needs no worker, so the client gets a 400 rather
    than a 202 followed by a failure it has to poll for.
    """
    response = client.post(
        "/api/v1/documents/upload",
        files={"file": ("archive.zip", b"PK\x03\x04", "application/zip")},
    )

    assert response.status_code == 400
    recorder: RecordingQueue = client.app.state.task_queue  # type: ignore[attr-defined]
    assert recorder.queued == []


def test_empty_file_is_rejected(client: TestClient) -> None:
    """An empty upload never reaches the queue."""
    response = client.post(
        "/api/v1/documents/upload",
        files={"file": ("empty.txt", b"", "text/plain")},
    )

    assert response.status_code == 400


async def test_processing_makes_the_document_ready(client: TestClient) -> None:
    """After the worker runs, the document reports itself indexed."""
    body = _upload(client, "travel_policy.txt", TRAVEL_POLICY, "text/plain")
    document_id = body["document_id"]

    pending = client.get(f"/api/v1/documents/{document_id}").json()
    assert pending["status"] == DocumentStatus.PENDING.value
    assert pending["chunk_count"] == 0

    await _run_queued_task(client)

    done = client.get(f"/api/v1/documents/{document_id}").json()
    assert done["status"] == DocumentStatus.READY.value
    assert done["chunk_count"] >= 1
    assert done["failure_reason"] is None


async def test_failure_is_recorded_and_survives(client: TestClient) -> None:
    """A failed document keeps a FAILED row explaining why.

    This is what the worker made possible. While ingestion ran inside the
    request, the failure was written in the transaction that then rolled back,
    so the row never existed -- the status was a fiction. The worker commits it
    separately, so it is still there afterwards.
    """
    body = _upload(client, "broken.csv", b"Category,Limit\n,\n", "text/csv")
    document_id = body["document_id"]

    with pytest.raises(Exception, match="no usable rows"):
        await _run_queued_task(client)

    failed = client.get(f"/api/v1/documents/{document_id}").json()
    assert failed["status"] == DocumentStatus.FAILED.value
    assert failed["failure_reason"]
    assert "usable rows" in failed["failure_reason"]

    listed = client.get("/api/v1/documents").json()["documents"]
    assert [row["failure_reason"] for row in listed if row["id"] == document_id] == [
        failed["failure_reason"]
    ]


async def test_csv_rows_are_deduplicated(client: TestClient) -> None:
    """Four data rows with one repeat produce three chunks."""
    body = _upload(client, "policies.csv", POLICIES_CSV, "text/csv")

    await _run_queued_task(client)

    status = client.get(f"/api/v1/documents/{body['document_id']}").json()
    assert status["chunk_count"] == 3


async def test_ingested_content_is_retrievable(client: TestClient, store: PgVectorStore) -> None:
    """What was ingested can be found again by meaning, not merely stored."""
    _upload(client, "retrieval_check.txt", TRAVEL_POLICY, "text/plain")
    await _run_queued_task(client)

    embedder = _test_embedder()
    query = (await embedder.embed_query("Can I book a 240 EUR hotel in Paris?")).vector

    hits = await store.search(query, limit=3, min_similarity=0.0)

    assert hits, "vector search returned nothing"
    assert any("220 EUR" in hit.text for hit in hits[:2])


async def test_reprocessing_does_not_duplicate_chunks(
    client: TestClient, store: PgVectorStore
) -> None:
    """Running the task twice leaves the same number of chunks.

    `task_acks_late` redelivers a task whose worker died, so this is normal
    operation rather than an edge case. Appending instead of replacing would
    double every passage and quietly skew retrieval for good.

    The staged file is restored between runs because a successful task deletes
    it. A real redelivery happens when the first attempt did *not* finish, so
    the file is still there -- restoring it reproduces that state rather than
    working around the cleanup.
    """
    body = _upload(client, "idempotency.txt", TRAVEL_POLICY, "text/plain")

    recorder: RecordingQueue = client.app.state.task_queue  # type: ignore[attr-defined]
    _, args = recorder.queued[-1]
    staged = Path(str(args[1]))
    content = _read_staged(staged)

    await _run_queued_task(client)
    first = client.get(f"/api/v1/documents/{body['document_id']}").json()["chunk_count"]

    _restore_staged(staged, content)
    await _run_queued_task(client)
    second = client.get(f"/api/v1/documents/{body['document_id']}").json()["chunk_count"]

    assert first == second

    # Counted directly as well: chunk_count is written by the same code path,
    # so agreeing with itself would not prove the rows were replaced.
    embedder = _test_embedder()
    query = (await embedder.embed_query("hotel bookings in Paris")).vector
    hits = await store.search(query, limit=50, min_similarity=0.0)
    assert len(hits) == first


def test_unknown_document_returns_404(client: TestClient) -> None:
    """Polling a document that does not exist is an error, not an empty status."""
    response = client.get(f"/api/v1/documents/{uuid.uuid4()}")

    assert response.status_code == 404


def test_uploaded_documents_are_listed(client: TestClient) -> None:
    """An accepted document appears in the listing straight away."""
    _upload(client, "listed_policy.txt", TRAVEL_POLICY, "text/plain")

    response = client.get("/api/v1/documents")

    assert response.status_code == 200
    body = response.json()
    assert any(doc["filename"] == "listed_policy.txt" for doc in body["documents"])


async def test_failed_enqueue_leaves_nothing_behind(client: TestClient) -> None:
    """When the broker refuses the task, the upload is undone entirely.

    Without this the client would get a 500 while a PENDING document and its
    staged file remained for ever, with no worker that would ever look at them.
    The reaper would eventually notice, but only after the stuck threshold and
    only if it is running -- failing cleanly here is faster and honest.
    """
    client.app.state.task_queue = BrokenQueue()  # type: ignore[attr-defined]

    response = client.post(
        "/api/v1/documents/upload",
        files={"file": ("doomed.txt", TRAVEL_POLICY, "text/plain")},
    )

    # 503, not 400: an unreachable broker is not the client's fault, and
    # retrying the identical request is the right response.
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "queue_unavailable"

    # Neither the row nor the file survives.
    listing = client.get("/api/v1/documents").json()
    assert not any(doc["filename"] == "doomed.txt" for doc in listing["documents"])

    assert _staged_files() == []


async def test_ingestion_outcomes_are_counted(
    client: TestClient, recorded_metrics: RecordedMetrics, tmp_path: Path
) -> None:
    """Each task run is counted once, by how it ended."""
    _upload(client, "travel_policy.txt", TRAVEL_POLICY, "text/plain")
    await _run_queued_task(client)

    assert recorded_metrics.value("ingestion.tasks", outcome="ready") == 1
    chunks = recorded_metrics.histogram("ingestion.chunks")
    assert chunks.count == 1
    assert chunks.sum > 0

    # A document deleted before its task ran: nothing to do, but not silent.
    staged = tmp_path / "orphan.upload"
    staged.write_bytes(b"Some policy text.")
    await _ingest(uuid.uuid4(), staged, _test_embedder())
    assert recorded_metrics.value("ingestion.tasks", outcome="missing") == 1

    # The staged file is gone: a permanent failure.
    with pytest.raises(IngestionError):
        await _ingest(uuid.uuid4(), tmp_path / "absent.upload", _test_embedder())
    assert recorded_metrics.value("ingestion.tasks", outcome="failed") == 1
