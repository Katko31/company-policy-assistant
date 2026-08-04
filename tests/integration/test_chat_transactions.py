"""Transaction behaviour of the chat path.

An integration test because the property only exists against a real database:
what matters is that no connection sits `idle in transaction` while the model is
being called. A unit test with stubs cannot observe that, which is exactly why
the defect survived the first round of tests -- the fake model answers instantly,
so the window it would have held the transaction open was zero.
"""

import asyncio
import json

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.core.config import Settings
from app.db.session import check_database, create_engine, create_session_factory
from app.integrations.embeddings.fake import FakeEmbeddingClient
from app.integrations.llm.base import LLMResponse, PromptMessage
from app.integrations.vector_store.pgvector_store import PgVectorStore
from app.pipelines.rag_pipeline import RagPipeline
from tests.conftest import skip_or_fail_without_database

pytestmark = pytest.mark.integration

_MODEL_DELAY_SECONDS = 2.0


class _SlowLLM:
    """Stands in for a real model: slow enough to observe the connection state."""

    model_name = "slow-test-model"

    async def generate(
        self,
        messages: list[PromptMessage],
        *,
        temperature: float = 0.0,
        max_output_tokens: int | None = None,
        json_mode: bool = False,
    ) -> LLMResponse:
        await asyncio.sleep(_MODEL_DELAY_SECONDS)
        return LLMResponse(
            text=json.dumps(
                {
                    "answer": "Hotel bookings are limited to 220 EUR per night.",
                    "sources": ["chunk-1"],
                    "sufficient_context": True,
                }
            ),
            model=self.model_name,
        )


@pytest_asyncio.fixture
async def indexed_chunk(request: pytest.FixtureRequest) -> None:
    """Put one searchable chunk in the database."""
    settings = Settings()
    engine = create_engine(settings)

    if not await check_database(engine):
        await engine.dispose()
        skip_or_fail_without_database(
            request.config, "PostgreSQL is not available; run 'make up && make migrate'"
        )

    embedder = FakeEmbeddingClient(dimensions=settings.embedding_dimensions)
    vector = await embedder.embed_texts(["Hotel bookings are limited to 220 EUR per night."])

    async with engine.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO documents (id, filename, content_type, status, "
                "chunk_count, doc_metadata) VALUES "
                "(gen_random_uuid(), 'tx_policy.txt', 'text/plain', 'ready', 1, '{}')"
            )
        )
        await connection.execute(
            text(
                "INSERT INTO document_chunks (id, document_id, chunk_index, text, "
                "embedding, chunk_metadata) SELECT gen_random_uuid(), id, 0, "
                "'Hotel bookings are limited to 220 EUR per night.', "
                "CAST(:embedding AS vector), '{}' FROM documents "
                "WHERE filename = 'tx_policy.txt'"
            ),
            {"embedding": str(vector[0])},
        )
    await engine.dispose()


async def test_no_transaction_is_held_across_the_model_call(indexed_chunk: None) -> None:
    """The read transaction must close before the model is called.

    Left open, it sits idle for the whole generation -- seconds, or tens of
    seconds under retries. That exceeds idle_in_transaction_session_timeout, so
    PostgreSQL kills the session mid-request, and until then one of fifteen
    pooled connections is held while the database does nothing.
    """
    settings = Settings()
    engine = create_engine(settings)
    monitor = create_engine(settings)
    factory = create_session_factory(engine)

    observed: list[int] = []

    async def watch() -> None:
        # Sampled while the model call is definitely in flight.
        await asyncio.sleep(_MODEL_DELAY_SECONDS / 2)
        async with monitor.connect() as connection:
            rows = (
                await connection.execute(
                    text(
                        "SELECT count(*) AS held FROM pg_stat_activity "
                        "WHERE application_name = :app "
                        "AND state LIKE 'idle in transaction%'"
                    ),
                    {"app": settings.app_name},
                )
            ).one()
        observed.append(int(rows.held))

    async with factory() as session:
        pipeline = RagPipeline(
            settings=settings,
            embedding_client=FakeEmbeddingClient(dimensions=settings.embedding_dimensions),
            llm_client=_SlowLLM(),  # type: ignore[arg-type]
            vector_store=PgVectorStore(session),
            session=session,
        )
        await asyncio.gather(pipeline.answer("What is the hotel limit?"), watch())
        await session.rollback()

    await engine.dispose()
    await monitor.dispose()

    assert observed == [0], (
        f"{observed[0]} connection(s) were idle in transaction during the model call; "
        "the read transaction must be committed before any network work"
    )
