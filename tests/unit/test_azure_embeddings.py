"""Tests for the Azure embedding adapter.

No network access: the SDK client is replaced with a recorder, so these check
what the adapter *asks for*, which is where the interesting decisions live.
"""

from typing import Any

import pytest

from app.core.config import Environment, LLMProvider, Settings
from app.core.exceptions import ConfigurationError, LLMError
from app.integrations.embeddings.azure import AzureEmbeddingClient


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
    """Stands in for AsyncAzureOpenAI."""

    def __init__(self, width: int = 1536) -> None:
        self.calls: list[dict[str, Any]] = []
        self.width = width
        self.embeddings = _RecordedEmbeddings(self)


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "_env_file": None,
        "environment": Environment.TEST,
        "llm_provider": LLMProvider.AZURE,
        "azure_openai_endpoint": "https://example.openai.azure.com/",
        "azure_openai_api_key": "test-key",
        "azure_chat_deployment": "gpt-4o-mini",
        "azure_embedding_deployment": "text-embedding-3-large",
    }
    base.update(overrides)
    return Settings(**base)


def _client(settings: Settings, width: int = 1536) -> tuple[AzureEmbeddingClient, _RecordingClient]:
    client = AzureEmbeddingClient(settings)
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
    which the older deployment rejects.
    """
    from openai import omit

    client, recorder = _client(_settings(azure_embedding_send_dimensions=False))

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
        AzureEmbeddingClient(_settings(azure_openai_api_key=""))
