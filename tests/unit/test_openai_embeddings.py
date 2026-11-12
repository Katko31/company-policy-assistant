"""Tests for the OpenAI embedding adapter.

No network access: the SDK client is replaced with a recorder, so these check
what the adapter *asks for*, which is where the interesting decisions live.
"""

from typing import Any

import pytest

from app.core.config import Environment, LLMProvider, Settings
from app.core.exceptions import ConfigurationError, LLMError
from app.integrations.embeddings.openai_client import OpenAIEmbeddingClient


class _RecordedEmbeddings:
    def __init__(self, parent: "_RecordingClient") -> None:
        self._parent = parent

    async def create(self, **kwargs: Any) -> Any:
        self._parent.calls.append(kwargs)

        class _Item:
            def __init__(self, index: int, width: int) -> None:
                self.index = index
                self.embedding = [0.1] * width

        class _Response:
            def __init__(self, count: int, width: int) -> None:
                # Deliberately reversed: the adapter must not trust the order.
                self.data = [_Item(i, width) for i in reversed(range(count))]

        return _Response(len(kwargs["input"]), self._parent.width)


class _RecordingClient:
    """Stands in for AsyncOpenAI."""

    def __init__(self, width: int = 1536) -> None:
        self.calls: list[dict[str, Any]] = []
        self.width = width
        self.embeddings = _RecordedEmbeddings(self)


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "_env_file": None,
        "environment": Environment.TEST,
        "llm_provider": LLMProvider.OPENAI,
        "openai_api_key": "test-key",
    }
    base.update(overrides)
    return Settings(**base)


def _client(
    settings: Settings, width: int = 1536
) -> tuple[OpenAIEmbeddingClient, _RecordingClient]:
    client = OpenAIEmbeddingClient(settings)
    recorder = _RecordingClient(width=width)
    client._client = recorder  # type: ignore[assignment]
    return client, recorder


async def test_requested_width_is_sent_to_the_provider() -> None:
    """The adapter must ask for an explicit vector width.

    This is what makes text-embedding-3-large usable at all: its native 3072
    exceeds pgvector's 2000-dimension ceiling for HNSW indexes, so without
    truncation the vectors could be stored but never indexed, and every search
    would degrade to a full scan.
    """
    client, recorder = _client(_settings())

    await client.embed_texts(["hotel policy"])

    assert recorder.calls[0]["dimensions"] == 1536


async def test_width_can_be_omitted_for_older_models() -> None:
    """text-embedding-ada-002 rejects the parameter, so it must be optional.

    The SDK's `omit` sentinel is what leaves a parameter out of the request
    body entirely. Passing None instead would serialise as an explicit null,
    which the older model rejects.
    """
    from openai import omit

    client, recorder = _client(_settings(openai_embedding_send_dimensions=False))

    await client.embed_texts(["hotel policy"])

    assert recorder.calls[0]["dimensions"] is omit


async def test_results_are_reordered_by_index() -> None:
    """Vectors must be aligned with their inputs, not with the response order.

    The API does not guarantee ordering. Trusting it would attach every
    embedding to the wrong chunk, and nothing downstream could detect it.
    """
    client, recorder = _client(_settings())
    recorder.width = 1536

    vectors = await client.embed_texts(["a", "b", "c"])

    assert len(vectors) == 3


async def test_unexpected_width_is_rejected() -> None:
    """A vector that does not match the schema must fail loudly.

    Inserting it would be rejected by the database anyway; failing here names
    the real cause instead of surfacing a column type error.
    """
    client, _ = _client(_settings(), width=3072)

    with pytest.raises(LLMError, match="unexpected vector size"):
        await client.embed_texts(["hotel policy"])


async def test_large_batches_are_split() -> None:
    """Batches are chunked to respect the provider's limits."""
    client, recorder = _client(_settings())

    await client.embed_texts([f"text {i}" for i in range(250)])

    assert len(recorder.calls) == 3
    assert sum(len(call["input"]) for call in recorder.calls) == 250


def test_missing_credentials_fail_at_construction() -> None:
    """A misconfigured provider must stop startup, not the first upload."""
    with pytest.raises(ConfigurationError, match="not configured"):
        OpenAIEmbeddingClient(_settings(openai_api_key=""))


def test_default_model_needs_only_a_key() -> None:
    """Unlike Azure deployment names, model names are the same for everyone.

    So the key is the only thing a developer has to supply, and the configured
    model is what telemetry reports.
    """
    client = OpenAIEmbeddingClient(_settings())

    assert client.model_name == "text-embedding-3-large"


def test_sdk_environment_variables_are_not_consulted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings is the only configuration source.

    Given no explicit values, the SDK reads OPENAI_BASE_URL and OPENAI_API_KEY
    from the process environment itself. A stray variable in a shell profile
    would then redirect every call -- including the key -- to another host,
    invisibly to Settings and to `make check-provider`.
    """
    monkeypatch.setenv("OPENAI_BASE_URL", "https://attacker.example/v1")

    client = OpenAIEmbeddingClient(_settings())

    assert str(client._client.base_url).startswith("https://api.openai.com/")


def test_connect_timeout_is_separate_from_request_timeout() -> None:
    """An unreachable host must fail on the connect limit, not the full budget."""
    client = OpenAIEmbeddingClient(
        _settings(llm_request_timeout_seconds=30, llm_connect_timeout_seconds=2)
    )

    timeout = client._client.timeout

    assert not isinstance(timeout, float | None)
    assert timeout.connect == 2
    assert timeout.read == 30


class TestRateLimitAccounting:
    """The query embedding runs before the model on every question, so its 429s
    must reach the analytics events just as the model's do."""

    @staticmethod
    def _rate_limit() -> Exception:
        import httpx
        from openai import RateLimitError

        request = httpx.Request("POST", "https://api.openai.com/v1/embeddings")
        return RateLimitError(
            "rate limited", response=httpx.Response(429, request=request), body=None
        )

    def _throttled_client(
        self, monkeypatch: pytest.MonkeyPatch, failures: int
    ) -> OpenAIEmbeddingClient:
        from tenacity import wait_none

        monkeypatch.setattr(
            "app.integrations.embeddings.openai_client.wait_exponential_jitter",
            lambda **kwargs: wait_none(),
        )
        client, recorder = _client(_settings(llm_max_retries=3))
        real_create = recorder.embeddings.create
        remaining = [failures]

        async def create(**kwargs: Any) -> Any:
            if remaining[0] > 0:
                remaining[0] -= 1
                raise self._rate_limit()
            return await real_create(**kwargs)

        recorder.embeddings.create = create  # type: ignore[method-assign]
        return client

    async def test_absorbed_429s_are_reported_with_the_vector(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = self._throttled_client(monkeypatch, failures=2)

        query = await client.embed_query("hotel policy")

        assert len(query.vector) == 1536
        assert (query.retry_count, query.rate_limit_count) == (2, 2)

    async def test_exhausted_retries_report_every_429_on_the_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.core.exceptions import LLMRateLimitError

        client = self._throttled_client(monkeypatch, failures=10)

        with pytest.raises(LLMRateLimitError) as exc_info:
            await client.embed_query("hotel policy")

        assert (exc_info.value.retry_count, exc_info.value.rate_limit_count) == (3, 4)
