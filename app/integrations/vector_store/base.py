"""Vector store interface.

Keeps retrieval independent of pgvector. The current implementation is
PostgreSQL, but nothing above this protocol knows that.
"""

import uuid
from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class ChunkToStore:
    """A chunk ready to be persisted."""

    document_id: uuid.UUID
    chunk_index: int
    text: str
    embedding: list[float]
    page: int | None = None


@dataclass(frozen=True, slots=True)
class RetrievedChunk:
    """A chunk returned by similarity search."""

    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_filename: str
    chunk_index: int
    text: str
    page: int | None
    similarity: float
    """Cosine similarity in [-1, 1], where 1 means identical direction.

    Negative values are real: a passage pointing away from the query scores
    below zero. A `min_similarity` of 0.0 is therefore a filter, not "no
    filter" -- pass negative infinity to get every candidate.

    Exposed as similarity rather than distance because the configured threshold
    is expressed that way: "at least this similar" is the question the guardrail
    actually asks, and converting at every call site invites getting the
    direction of the comparison backwards.
    """


@runtime_checkable
class VectorStore(Protocol):
    """Stores chunk embeddings and searches them by similarity."""

    async def add_chunks(self, chunks: list[ChunkToStore]) -> int:
        """Persist chunks and return how many were written."""
        ...

    async def search(
        self,
        embedding: list[float],
        *,
        limit: int,
        min_similarity: float = 0.0,
    ) -> list[RetrievedChunk]:
        """Return the most similar chunks, best first."""
        ...
