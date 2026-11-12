"""Embedding provider interface.

Business logic depends on this protocol and never on a vendor SDK, which is what
lets the fake and the OpenAI implementation be swapped by changing one setting.

A Protocol rather than an abstract base class: implementations do not inherit
from anything, so an adapter cannot accidentally acquire behaviour from a base
class, and structural typing checks the contract at type-check time.
"""

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class QueryEmbedding:
    """A query vector together with what it cost to obtain.

    The counterpart of `LLMResponse` for the chat model. The query embedding
    runs first on every question, so a provider throttling it is exactly as
    visible to the user as one throttling the model -- and must be just as
    visible in the analytics events. A bare vector had nowhere to carry that.
    """

    vector: list[float]
    retry_count: int = 0
    rate_limit_count: int = 0


@runtime_checkable
class EmbeddingClient(Protocol):
    """Turns text into vectors suitable for similarity search."""

    @property
    def dimensions(self) -> int:
        """Width of the vectors produced.

        Exposed because the database column has a fixed width: a provider whose
        output does not match the schema must be caught at startup rather than
        on the first insert.
        """
        ...

    @property
    def model_name(self) -> str:
        """Identifier of the underlying model, for telemetry and diagnostics."""
        ...

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """Embed a batch of texts.

        Returns one vector per input, in the same order. Batching is part of the
        interface because both providers are far more efficient per text when
        called with many at once.
        """
        ...

    async def embed_query(self, text: str) -> QueryEmbedding:
        """Embed a single search query, reporting retries and 429s.

        Separate from `embed_texts` because some providers distinguish between
        indexing and query embeddings; keeping the distinction in the interface
        means adopting such a provider later does not change any caller.
        """
        ...
