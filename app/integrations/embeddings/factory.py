"""Selection of the embedding provider.

The only place in the application that knows both implementations exist.
Everything else depends on the `EmbeddingClient` protocol.
"""

from app.core.config import LLMProvider, Settings
from app.core.logging import get_logger
from app.integrations.embeddings.base import EmbeddingClient
from app.integrations.embeddings.fake import FakeEmbeddingClient

logger = get_logger(__name__)


def create_embedding_client(settings: Settings) -> EmbeddingClient:
    """Build the embedding client for the configured provider.

    The Azure module is imported lazily so that running with the fake provider
    does not require the vendor SDK to be importable, and so that a
    configuration error in the Azure adapter cannot break local development.
    """
    if settings.llm_provider is LLMProvider.AZURE:
        from app.integrations.embeddings.azure import AzureEmbeddingClient

        client: EmbeddingClient = AzureEmbeddingClient(settings)
    else:
        client = FakeEmbeddingClient(dimensions=settings.embedding_dimensions)

    logger.info(
        "Embedding client created",
        extra={
            "provider": settings.llm_provider.value,
            "model": client.model_name,
            "dimensions": client.dimensions,
        },
    )
    return client
