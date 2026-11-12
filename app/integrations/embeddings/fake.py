"""Deterministic local embeddings, used when no OpenAI credentials are available.

The point of this class is that it is *not* a stub returning noise. Random
vectors would let the pipeline run while making retrieval meaningless: a
question about hotels would rank a paragraph about hotels no higher than one
about parking, so nothing downstream could be judged.

Instead it applies the hashing trick, the classic pre-neural text
vectorisation:

  1. lowercase and split the text into word tokens;
  2. hash each token to a coordinate of the vector;
  3. accumulate a sub-linear term weight at that coordinate;
  4. normalise the result to unit length.

Two texts sharing vocabulary therefore land close together under cosine
similarity, and two unrelated texts do not. Retrieval is genuinely exercised --
lexically rather than semantically, so synonyms are missed, but ranking is real
and the whole ingestion and search path can be developed and tested offline.

Hashing is done with BLAKE2b rather than the built-in `hash`, whose string
seeding is randomised per process: the same text must embed identically across
restarts, or stored vectors would stop matching new queries after a redeploy.
"""

import hashlib
import math
import re
from collections import Counter

from app.core.logging import get_logger
from app.integrations.embeddings.base import QueryEmbedding

logger = get_logger(__name__)

_TOKEN_PATTERN = re.compile(r"[a-z0-9]+")

# Each token is written to several coordinates. A single one makes collisions
# between unrelated words distort similarity badly; a handful spreads the signal
# so one collision no longer dominates.
_HASHES_PER_TOKEN = 3


class FakeEmbeddingClient:
    """Deterministic embeddings computed locally, with no network access."""

    def __init__(self, dimensions: int = 1536) -> None:
        if dimensions <= 0:
            raise ValueError("dimensions must be positive")
        self._dimensions = dimensions

    @property
    def dimensions(self) -> int:
        return self._dimensions

    @property
    def model_name(self) -> str:
        return "fake-hashing-embedder"

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """Embed a batch of texts."""
        return [self._embed(text) for text in texts]

    async def embed_query(self, text: str) -> QueryEmbedding:
        """Embed a query, using exactly the same representation as documents.

        Queries and documents must share a vector space; embedding them
        differently is a classic way to silently destroy retrieval quality.
        """
        return QueryEmbedding(self._embed(text))

    def _embed(self, text: str) -> list[float]:
        """Map text to a unit-length vector."""
        tokens = _TOKEN_PATTERN.findall(text.lower())
        vector = [0.0] * self._dimensions

        if not tokens:
            # An all-zero vector has no direction, so cosine distance against it
            # is undefined and pgvector would return NaN. One fixed non-zero
            # coordinate keeps empty input harmless: it simply matches nothing
            # in particular.
            vector[0] = 1.0
            return vector

        counts = Counter(tokens)
        for token, count in counts.items():
            # Sub-linear weighting, as in TF-IDF: a word repeated twenty times
            # matters more than one used once, but not twenty times more.
            weight = 1.0 + math.log(count)
            for offset in range(_HASHES_PER_TOKEN):
                index, sign = self._hash_token(token, offset)
                vector[index] += sign * weight

        return self._normalise(vector)

    def _hash_token(self, token: str, offset: int) -> tuple[int, float]:
        """Map a token to a coordinate and a sign.

        The sign is the signed-hashing refinement: without it, collisions can
        only ever inflate similarity, whereas random signs let unrelated
        collisions cancel out instead of accumulating.
        """
        digest = hashlib.blake2b(f"{offset}:{token}".encode(), digest_size=8).digest()
        value = int.from_bytes(digest, "big")
        index = value % self._dimensions
        sign = 1.0 if (value >> 63) & 1 else -1.0
        return index, sign

    def _normalise(self, vector: list[float]) -> list[float]:
        """Scale to unit length so cosine distance depends only on direction.

        Without this, a long document would appear more similar to everything
        simply by having larger coordinates.
        """
        norm = math.sqrt(sum(component * component for component in vector))
        if norm == 0.0:
            # Possible in principle if signed contributions cancel exactly.
            vector[0] = 1.0
            return vector
        return [component / norm for component in vector]
