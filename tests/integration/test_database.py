"""Integration tests against a real PostgreSQL with pgvector.

Skipped automatically when no database is reachable, so `make test` stays green
on a machine with nothing running. Start one with `make up && make migrate`.

These cover what unit tests cannot: that the extension is installed, that the
vector type round-trips through the driver, and that similarity search actually
orders results the way retrieval will depend on.
"""

import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import Document, DocumentChunk, DocumentStatus
from app.db.session import check_database, create_engine, create_session_factory
from tests.conftest import skip_or_fail_without_database

pytestmark = pytest.mark.integration


def _settings() -> Settings:
    """Settings for the local test database, read the same way the app reads them.

    Deliberately NOT `_env_file=None`: these tests must talk to the database the
    developer actually runs, which is configured in .env. Pinning a hardcoded
    password here made every test skip silently as soon as .env used a different
    one -- the worst outcome, since a skipped test looks like a passing one.
    """
    return Settings()


@pytest_asyncio.fixture
async def session(request: pytest.FixtureRequest) -> AsyncIterator[AsyncSession]:
    """Yield a session, skipping the test when the database is unreachable.

    With --require-db the skip becomes a failure instead, so a run that was
    meant to exercise the database cannot silently pass without doing so.
    """
    engine = create_engine(_settings())

    if not await check_database(engine):
        await engine.dispose()
        skip_or_fail_without_database(
            request.config,
            "PostgreSQL is not available; run 'make up && make migrate'",
        )

    factory = create_session_factory(engine)
    async with factory() as db_session:
        yield db_session
        # Roll back so tests leave no rows behind and can run in any order.
        await db_session.rollback()

    await engine.dispose()


def _unit_vector(index: int, dimensions: int = 1536) -> list[float]:
    """Build a vector pointing along a single axis."""
    vector = [0.0] * dimensions
    vector[index] = 1.0
    return vector


async def test_vector_extension_is_installed(session: AsyncSession) -> None:
    """The migration must have created the pgvector extension."""
    result = await session.execute(
        text("SELECT extname FROM pg_extension WHERE extname = 'vector'")
    )
    assert result.scalar_one_or_none() == "vector"


async def test_hnsw_index_exists_with_cosine_ops(session: AsyncSession) -> None:
    """The index must exist and use cosine distance.

    An index built for a different metric is silently ignored by the planner,
    so retrieval would still return correct results -- just by scanning every
    row. This assertion is what keeps that regression visible.
    """
    result = await session.execute(
        text(
            "SELECT indexdef FROM pg_indexes "
            "WHERE tablename = 'document_chunks' "
            "AND indexname = 'ix_document_chunks_embedding_hnsw'"
        )
    )
    indexdef = result.scalar_one_or_none()

    assert indexdef is not None, "HNSW index is missing; has the migration been applied?"
    assert "hnsw" in indexdef
    assert "vector_cosine_ops" in indexdef


async def test_chunk_roundtrips_through_the_driver(session: AsyncSession) -> None:
    """An embedding written through the ORM comes back unchanged."""
    document = Document(
        filename="travel_policy.txt",
        content_type="text/plain",
        status=DocumentStatus.READY,
        chunk_count=1,
        doc_metadata={"source": "test"},
    )
    chunk = DocumentChunk(
        document=document,
        chunk_index=0,
        text="hotel limit is 220 EUR per night",
        embedding=_unit_vector(0),
        chunk_metadata={},
    )
    session.add(document)
    await session.flush()

    stored = await session.get(DocumentChunk, chunk.id)

    assert stored is not None
    assert len(stored.embedding) == 1536
    assert stored.embedding[0] == pytest.approx(1.0)
    assert stored.page is None


async def test_similarity_search_ranks_the_closest_chunk_first(
    session: AsyncSession,
) -> None:
    """Cosine distance must order chunks by relevance.

    This is the operation the whole RAG pipeline is built on: if the ordering
    were wrong, retrieval would return plausible-looking but irrelevant context.
    """
    document = Document(
        filename="policies.txt",
        content_type="text/plain",
        status=DocumentStatus.READY,
        chunk_count=3,
        doc_metadata={},
    )
    texts = [
        "hotel limit is 220 EUR per night",
        "flights must be booked in economy",
        "meals are reimbursed up to 40 EUR",
    ]
    for index, chunk_text in enumerate(texts):
        session.add(
            DocumentChunk(
                document=document,
                chunk_index=index,
                text=chunk_text,
                embedding=_unit_vector(index),
                chunk_metadata={},
            )
        )
    session.add(document)
    await session.flush()

    # A query leaning heavily towards the first axis.
    query = _unit_vector(0)
    query[1] = 0.1

    result = await session.execute(
        select(DocumentChunk)
        .where(DocumentChunk.document_id == document.id)
        .order_by(DocumentChunk.embedding.cosine_distance(query))
        .limit(3)
    )
    ranked = list(result.scalars())

    assert [chunk.chunk_index for chunk in ranked] == [0, 1, 2]
    assert ranked[0].text == "hotel limit is 220 EUR per night"


async def test_deleting_a_document_removes_its_chunks(session: AsyncSession) -> None:
    """The database-level cascade must fire, not just the ORM one."""
    document = Document(
        filename="expiring.txt",
        content_type="text/plain",
        status=DocumentStatus.READY,
        chunk_count=1,
        doc_metadata={},
    )
    session.add(document)
    session.add(
        DocumentChunk(
            document=document,
            chunk_index=0,
            text="to be removed",
            embedding=_unit_vector(5),
            chunk_metadata={},
        )
    )
    await session.flush()
    document_id: uuid.UUID = document.id

    # Delete with plain SQL so the ORM cascade is bypassed and the FK is what
    # has to do the work.
    await session.execute(text("DELETE FROM documents WHERE id = :id"), {"id": document_id})

    remaining = await session.execute(
        select(func.count())
        .select_from(DocumentChunk)
        .where(DocumentChunk.document_id == document_id)
    )
    assert remaining.scalar_one() == 0
