"""End-to-end ingestion against a real database.

Covers the path a unit test cannot: upload over HTTP, extraction, embedding,
storage in pgvector, and retrieval of what was stored. Skipped when no database
is reachable; see tests/conftest.py.
"""

from collections.abc import AsyncIterator, Iterator

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from app.api.dependencies import get_embedding_client
from app.core.config import Settings
from app.db.session import check_database, create_engine, create_session_factory
from app.integrations.embeddings.fake import FakeEmbeddingClient
from app.integrations.vector_store.pgvector_store import PgVectorStore
from app.main import create_app
from tests.conftest import skip_or_fail_without_database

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

    Never the configured provider: with LLM_PROVIDER=azure the suite would call
    the real service on every run, which the specification forbids and which
    bills the developer for running tests. The fake embedder is deterministic
    and offline, so retrieval assertions stay reproducible -- and the database,
    which is what these tests exist to exercise, is still the real one.
    """
    return FakeEmbeddingClient(dimensions=Settings().embedding_dimensions)


@pytest.fixture
def client(request: pytest.FixtureRequest) -> Iterator[TestClient]:
    """An application client, skipping when the database is unavailable."""
    import asyncio

    settings = Settings()
    engine = create_engine(settings)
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
    response = client.post(
        "/api/v1/documents/upload",
        files={"file": (name, content, mime)},
    )
    assert response.status_code == 201, response.text
    body: dict[str, object] = response.json()
    return body


def test_text_document_is_ingested(client: TestClient) -> None:
    """A text upload produces chunks and reports itself ready."""
    body = _upload(client, "travel_policy.txt", TRAVEL_POLICY, "text/plain")

    assert body["status"] == "ready"
    assert isinstance(body["chunk_count"], int)
    assert body["chunk_count"] >= 1
    assert body["filename"] == "travel_policy.txt"


def test_csv_rows_are_deduplicated_during_ingestion(client: TestClient) -> None:
    """The duplicate row in the fixture must not become a second chunk.

    Four data rows go in, one of which repeats, so three chunks come out.
    """
    body = _upload(client, "policies.csv", POLICIES_CSV, "text/csv")

    assert body["chunk_count"] == 3


async def test_ingested_content_is_retrievable(client: TestClient, store: PgVectorStore) -> None:
    """What was ingested can be found again by meaning, not just stored.

    This is the assertion that matters: storing rows is pointless if a question
    about hotels does not rank the hotel rule above the meal rule.
    """
    _upload(client, "retrieval_check.txt", TRAVEL_POLICY, "text/plain")

    embedder = _test_embedder()
    query = await embedder.embed_query("Can I book a 240 EUR hotel in Paris?")

    hits = await store.search(query, limit=3, min_similarity=0.0)

    assert hits, "vector search returned nothing"
    assert any("220 EUR" in hit.text for hit in hits[:2])
    # Ordered best first.
    assert hits == sorted(hits, key=lambda hit: hit.similarity, reverse=True)


async def test_search_respects_the_similarity_threshold(
    client: TestClient, store: PgVectorStore
) -> None:
    """A threshold of 1.0 admits nothing, since nothing is a perfect match."""
    _upload(client, "threshold_check.txt", TRAVEL_POLICY, "text/plain")

    embedder = _test_embedder()
    query = await embedder.embed_query("completely unrelated quantum astrophysics")

    assert await store.search(query, limit=5, min_similarity=1.0) == []


def test_unsupported_file_type_is_rejected(client: TestClient) -> None:
    """A rejected upload returns 400 with a usable message."""
    response = client.post(
        "/api/v1/documents/upload",
        files={"file": ("archive.zip", b"PK\x03\x04", "application/zip")},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "ingestion_error"


def test_empty_file_is_rejected(client: TestClient) -> None:
    """An empty upload never reaches the pipeline."""
    response = client.post(
        "/api/v1/documents/upload",
        files={"file": ("empty.txt", b"", "text/plain")},
    )

    assert response.status_code == 400


def test_uploaded_documents_are_listed(client: TestClient) -> None:
    """An ingested document appears in the listing."""
    _upload(client, "listed_policy.txt", TRAVEL_POLICY, "text/plain")

    response = client.get("/api/v1/documents")

    assert response.status_code == 200
    body = response.json()
    assert body["total"] >= 1
    assert any(doc["filename"] == "listed_policy.txt" for doc in body["documents"])
