"""Selection of the chat provider.

The only place that knows both implementations exist.
"""

from app.core.config import LLMProvider, Settings
from app.core.logging import get_logger
from app.integrations.llm.base import LLMClient
from app.integrations.llm.fake import FakeLLMClient

logger = get_logger(__name__)


def create_llm_client(settings: Settings) -> LLMClient:
    """Build the chat client for the configured provider.

    The OpenAI module is imported lazily so local development never needs the
    vendor SDK to import cleanly.
    """
    if settings.llm_provider is LLMProvider.OPENAI:
        from app.integrations.llm.openai_client import OpenAILLMClient

        client: LLMClient = OpenAILLMClient(settings)
    else:
        client = FakeLLMClient()

    logger.info(
        "LLM client created",
        extra={"provider": settings.llm_provider.value, "llm_model": client.model_name},
    )
    return client
