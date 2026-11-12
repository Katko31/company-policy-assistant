"""Tests for the fake embedding client.

These assert the property the whole offline development story rests on: that
these vectors carry real signal. A stub returning noise would satisfy the type
checker and every structural test while making retrieval meaningless, so the
tests here compare actual similarities rather than shapes.
"""

import math

import pytest

from app.integrations.embeddings.fake import FakeEmbeddingClient

HOTEL_POLICY = "Hotel bookings in Paris are limited to 220 EUR per night"
FLIGHT_POLICY = "Flights must be booked in economy class for short journeys"
MEAL_POLICY = "Meal expenses are reimbursed up to 40 EUR per day"


def cosine(left: list[float], right: list[float]) -> float:
    """Cosine similarity; inputs are unit vectors, so this is a dot product."""
    return sum(a * b for a, b in zip(left, right, strict=True))


@pytest.fixture
def client() -> FakeEmbeddingClient:
    return FakeEmbeddingClient(dimensions=1536)


async def test_related_text_scores_higher_than_unrelated(
    client: FakeEmbeddingClient,
) -> None:
    """A question must be closer to its own topic than to another one.

    This is the property that makes the fake provider usable for developing
    retrieval: without it the pipeline would run but rank arbitrarily.
    """
    question = (await client.embed_query("Can I book a 240 EUR hotel in Paris?")).vector
    hotel, flight, meal = await client.embed_texts([HOTEL_POLICY, FLIGHT_POLICY, MEAL_POLICY])

    assert cosine(question, hotel) > cosine(question, flight)
    assert cosine(question, hotel) > cosine(question, meal)


async def test_embeddings_are_deterministic(client: FakeEmbeddingClient) -> None:
    """The same text must embed identically, including across processes.

    Python's built-in `hash` is seeded per process, so using it would make
    stored vectors stop matching new queries after a restart -- retrieval would
    degrade silently and only after a redeploy.
    """
    first = (await client.embed_query(HOTEL_POLICY)).vector
    second = (await client.embed_query(HOTEL_POLICY)).vector

    assert first == second


async def test_vectors_are_unit_length(client: FakeEmbeddingClient) -> None:
    """Normalisation keeps cosine distance dependent only on direction.

    Otherwise a long document would look similar to everything simply by
    having larger coordinates.
    """
    vectors = await client.embed_texts([HOTEL_POLICY, FLIGHT_POLICY, "short"])

    for vector in vectors:
        assert math.isclose(sum(x * x for x in vector) ** 0.5, 1.0, rel_tol=1e-9)


async def test_dimensions_are_respected(client: FakeEmbeddingClient) -> None:
    """Output width must match the database column."""
    vectors = await client.embed_texts([HOTEL_POLICY])

    assert len(vectors[0]) == 1536
    assert client.dimensions == 1536


async def test_empty_text_yields_a_usable_vector(client: FakeEmbeddingClient) -> None:
    """Empty input must not produce an all-zero vector.

    A zero vector has no direction, so cosine distance against it is undefined
    and pgvector returns NaN, which would corrupt ordering for every query.
    """
    vector = (await client.embed_query("")).vector

    assert any(component != 0.0 for component in vector)
    assert math.isclose(sum(x * x for x in vector) ** 0.5, 1.0, rel_tol=1e-9)


async def test_batch_preserves_order(client: FakeEmbeddingClient) -> None:
    """Vectors come back aligned with their inputs.

    Misalignment would attach every embedding to the wrong chunk, and nothing
    downstream could detect it.
    """
    texts = [HOTEL_POLICY, FLIGHT_POLICY, MEAL_POLICY]

    batch = await client.embed_texts(texts)

    for text, vector in zip(texts, batch, strict=True):
        assert vector == (await client.embed_query(text)).vector


async def test_queries_and_documents_share_one_space(
    client: FakeEmbeddingClient,
) -> None:
    """Identical text embeds identically whichever method is used.

    Embedding queries and documents differently is a classic way to destroy
    retrieval quality without any visible error.
    """
    as_query = (await client.embed_query(HOTEL_POLICY)).vector
    as_document = (await client.embed_texts([HOTEL_POLICY]))[0]

    assert as_query == as_document


def test_invalid_dimensions_are_rejected() -> None:
    """A non-positive width is a configuration error, caught at construction."""
    with pytest.raises(ValueError, match="dimensions must be positive"):
        FakeEmbeddingClient(dimensions=0)
