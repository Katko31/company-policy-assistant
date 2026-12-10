"""OpenAI embeddings.

Implements the same protocol as the fake client, so switching between them is a
configuration change and nothing else. The client is built once and reused: it
holds a connection pool, and creating one per request would defeat pooling and
add a TLS handshake to every call.

Retries use the same classification as the chat client (`integrations.retry`),
because "is this worth retrying" is one decision. That matters most on the chat
path: `embed_query` runs *before* the model, so a transient 429 here would fail
the whole request without a single retry, while the identical 429 from the model
itself would be retried. That asymmetry is exactly the kind of thing nobody
notices until it happens under load.
"""

import asyncio

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    DefaultAsyncHttpxClient,
    PermissionDeniedError,
    RateLimitError,
    omit,
)
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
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
from app.core.tracing import span
from app.integrations.embeddings.base import QueryEmbedding
from app.integrations.openai_common import build_client
from app.integrations.retry import RetryTally, is_retryable

logger = get_logger(__name__)

# The API caps inputs per request; this stays well inside the cap and bounds
# how much work a single failure discards.
_MAX_BATCH_SIZE = 96


class OpenAIEmbeddingClient:
    """Embeddings backed by the OpenAI platform API."""

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: DefaultAsyncHttpxClient | None = None,
    ) -> None:
        api_key = settings.openai_api_key.get_secret_value()
        model = settings.openai_embedding_model

        # Checked at construction, which happens during startup: a missing key
        # should stop the application immediately rather than surface as a
        # confusing failure on the first upload.
        missing = [
            name
            for name, value in (
                ("OPENAI_API_KEY", api_key),
                ("OPENAI_EMBEDDING_MODEL", model),
            )
            if not value
        ]
        if missing:
            raise ConfigurationError(
                "OpenAI embeddings are selected but not configured",
                detail=f"missing settings: {', '.join(missing)}",
            )

        self._model = model
        self._dimensions = settings.embedding_dimensions
        self._send_dimensions = settings.openai_embedding_send_dimensions
        self._max_retries = settings.llm_max_retries
        self._client = build_client(settings, api_key, http_client=http_client)
        # Bounds how many requests are in flight, so a burst of uploads cannot
        # exhaust the provider quota or the local connection pool.
        self._semaphore = asyncio.Semaphore(settings.llm_max_concurrency)

    @property
    def dimensions(self) -> int:
        return self._dimensions

    @property
    def model_name(self) -> str:
        return self._model

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """Embed a batch, splitting it to respect the provider's limits."""
        if not texts:
            return []

        vectors: list[list[float]] = []
        for start in range(0, len(texts), _MAX_BATCH_SIZE):
            batch = texts[start : start + _MAX_BATCH_SIZE]
            batch_vectors, _ = await self._embed_batch(batch)
            vectors.extend(batch_vectors)
        return vectors

    async def embed_query(self, text: str) -> QueryEmbedding:
        """Embed a single query, reporting what the call cost."""
        vectors, tally = await self._embed_batch([text])
        return QueryEmbedding(
            vectors[0], retry_count=tally.retries, rate_limit_count=tally.rate_limited
        )

    async def _embed_batch(self, texts: list[str]) -> tuple[list[list[float]], RetryTally]:
        """Call the API, retrying transient failures, then normalise errors.

        Order matters here and is easy to get backwards: retrying must wrap the
        *raw* SDK exceptions, because `is_retryable` classifies those. Wrapping
        the normalised ones instead would hand it a domain error it does not
        recognise, and every failure would be judged non-retryable -- retries
        configured, present in the code, and silently never firing.
        """
        tally = RetryTally()
        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(self._max_retries + 1),
                wait=wait_exponential_jitter(initial=0.5, max=8.0, jitter=0.5),
                retry=retry_if_exception(is_retryable),
                before_sleep=tally.before_sleep,
                reraise=True,
            ):
                with attempt:
                    number = attempt.retry_state.attempt_number
                    tally.start_attempt(number)
                    with span(
                        "embedding.attempt",
                        {"retry.attempt": number, "embedding.batch_size": len(texts)},
                    ):
                        vectors = await self._embed_once(texts)
        except Exception as exc:
            raise tally.failed(exc, self._normalise(exc)) from exc
        finally:
            tally.report("embeddings")

        return vectors, tally

    async def _embed_once(self, texts: list[str]) -> list[list[float]]:
        """One attempt against the provider, raising raw SDK errors."""
        # Asking for an explicit width lets text-embedding-3-large be used at
        # all: at its native 3072 it exceeds pgvector's 2000-dimension limit for
        # HNSW indexes, so the vectors could be stored but never indexed.
        # Truncated to 1536 it still scores better than 3-small at that width.
        # `omit` is the SDK sentinel for leaving a parameter out entirely, as
        # opposed to sending null -- which ada-002 would reject.
        dimensions = self._dimensions if self._send_dimensions else omit

        async with self._semaphore:
            response = await self._client.embeddings.create(
                model=self._model,
                input=texts,
                dimensions=dimensions,
            )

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

    def _normalise(self, error: Exception) -> LLMError:
        """Translate a vendor failure into a domain exception.

        Domain errors raised by the size check pass through unchanged: they are
        already ours, and re-wrapping would bury the specific message.
        """
        if isinstance(error, LLMError):
            return error

        detail = type(error).__name__

        if isinstance(error, AuthenticationError | PermissionDeniedError):
            # Never surfaced verbatim: vendor text can echo back part of the
            # key or the endpoint.
            return LLMAuthenticationError(
                "Embedding provider rejected the credentials",
                detail=f"{detail}: check the key and the project's model access",
            )
        if isinstance(error, RateLimitError):
            return LLMRateLimitError("Embedding provider is rate limiting requests", detail=detail)
        if isinstance(error, APITimeoutError):
            return LLMTimeoutError("Embedding request timed out", detail=detail)
        if isinstance(error, APIConnectionError | APIStatusError):
            return LLMError(
                "Embedding provider is unavailable",
                detail=f"{detail}: status={getattr(error, 'status_code', 'n/a')}",
            )

        return LLMError("The embedding call failed", detail=detail)
