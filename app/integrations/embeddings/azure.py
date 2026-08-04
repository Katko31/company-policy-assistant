"""Azure OpenAI embeddings.

Implements the same protocol as the fake client, so switching between them is a
configuration change and nothing else. The client is built once and reused: it
holds a connection pool, and creating one per request would defeat pooling and
add a TLS handshake to every call.

Retry policy is deliberately absent here. It arrives in step 4 together with the
chat client, because classifying which failures are worth retrying (429 and
transient network errors) versus which must fail immediately (authentication,
validation) is one decision that both clients should share rather than each
implementing its own version.
"""

import asyncio

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncAzureOpenAI,
    AuthenticationError,
    RateLimitError,
    omit,
)

from app.core.config import Settings
from app.core.exceptions import (
    ConfigurationError,
    LLMAuthenticationError,
    LLMError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from app.core.logging import get_logger

logger = get_logger(__name__)

# Azure rejects oversized batches; this keeps requests within limits and bounds
# how much work a single failure discards.
_MAX_BATCH_SIZE = 96


class AzureEmbeddingClient:
    """Embeddings backed by an Azure OpenAI deployment."""

    def __init__(self, settings: Settings) -> None:
        endpoint = settings.azure_openai_endpoint
        api_key = settings.azure_openai_api_key.get_secret_value()
        deployment = settings.azure_embedding_deployment

        # Checked at construction, which happens during startup: a missing key
        # should stop the application immediately rather than surface as a
        # confusing failure on the first upload.
        missing = [
            name
            for name, value in (
                ("AZURE_OPENAI_ENDPOINT", endpoint),
                ("AZURE_OPENAI_API_KEY", api_key),
                ("AZURE_EMBEDDING_DEPLOYMENT", deployment),
            )
            if not value
        ]
        if missing:
            raise ConfigurationError(
                "Azure embeddings are selected but not configured",
                detail=f"missing settings: {', '.join(missing)}",
            )

        self._deployment = deployment
        self._dimensions = settings.embedding_dimensions
        self._send_dimensions = settings.azure_embedding_send_dimensions
        self._client = AsyncAzureOpenAI(
            azure_endpoint=endpoint,
            api_key=api_key,
            api_version=settings.azure_openai_api_version,
            timeout=settings.llm_request_timeout_seconds,
            max_retries=0,  # retries are owned by the application, see step 4
        )
        # Bounds how many requests are in flight, so a burst of uploads cannot
        # exhaust the provider quota or the local connection pool.
        self._semaphore = asyncio.Semaphore(settings.llm_max_concurrency)

    @property
    def dimensions(self) -> int:
        return self._dimensions

    @property
    def model_name(self) -> str:
        return self._deployment

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """Embed a batch, splitting it to respect the provider's limits."""
        if not texts:
            return []

        vectors: list[list[float]] = []
        for start in range(0, len(texts), _MAX_BATCH_SIZE):
            batch = texts[start : start + _MAX_BATCH_SIZE]
            vectors.extend(await self._embed_batch(batch))
        return vectors

    async def embed_query(self, text: str) -> list[float]:
        """Embed a single query."""
        vectors = await self._embed_batch([text])
        return vectors[0]

    async def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        """Call the API once and normalise any failure into a domain error."""
        # Asking for an explicit width lets text-embedding-3-large be used at
        # all: at its native 3072 it exceeds pgvector's 2000-dimension limit for
        # HNSW indexes, so the vectors could be stored but never indexed.
        # Truncated to 1536 it still scores better than 3-small at that width.
        # `omit` is the SDK sentinel for leaving a parameter out entirely, as
        # opposed to sending null -- which ada-002 would reject.
        dimensions = self._dimensions if self._send_dimensions else omit

        try:
            async with self._semaphore:
                response = await self._client.embeddings.create(
                    model=self._deployment,
                    input=texts,
                    dimensions=dimensions,
                )
        except AuthenticationError as exc:
            # Never retried and never surfaced verbatim: the message can echo
            # back part of the key or the endpoint.
            raise LLMAuthenticationError(
                "Embedding provider rejected the credentials",
                detail=type(exc).__name__,
            ) from exc
        except RateLimitError as exc:
            raise LLMRateLimitError(
                "Embedding provider is rate limiting requests",
                detail=type(exc).__name__,
            ) from exc
        except APITimeoutError as exc:
            raise LLMTimeoutError(
                "Embedding request timed out",
                detail=type(exc).__name__,
            ) from exc
        except (APIConnectionError, APIStatusError) as exc:
            raise LLMError(
                "Embedding provider is unavailable",
                detail=f"{type(exc).__name__}: {getattr(exc, 'status_code', 'n/a')}",
            ) from exc

        # Ordering is not guaranteed by the API contract, so sort by index
        # rather than trusting the response order: silently misaligned vectors
        # would attach every embedding to the wrong chunk.
        ordered = sorted(response.data, key=lambda item: item.index)
        vectors = [item.embedding for item in ordered]

        for vector in vectors:
            if len(vector) != self._dimensions:
                raise LLMError(
                    "Embedding provider returned an unexpected vector size",
                    detail=f"expected {self._dimensions}, got {len(vector)}",
                )
        return vectors
