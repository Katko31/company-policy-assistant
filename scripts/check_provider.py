"""Verify that the configured LLM provider actually works.

Run before switching the application over, and whenever a deployment changes:

    make check-provider

Reports what the provider does, never what it is configured with. The API key
is read through Settings and never printed -- the point is to make the
configuration testable without putting the credential anywhere it could be seen,
copied out of a terminal, or captured in a transcript.

The check that matters most is the vector width. A deployment of
text-embedding-3-large returns 3072 dimensions by default, which pgvector can
store but cannot index, so retrieval would quietly degrade to scanning every
chunk. Catching that here beats discovering it after ingesting a corpus.
"""

import asyncio
import sys

from pydantic import ValidationError

from app.core.config import LLMProvider, Settings
from app.core.exceptions import AppError, ConfigurationError
from app.core.startup import verify_embedding_dimensions
from app.integrations.embeddings.factory import create_embedding_client

OK = "  OK   "
FAIL = " FAIL  "
INFO = " INFO  "


def _redacted_endpoint(endpoint: str) -> str:
    """Show which resource is targeted without echoing the whole URL."""
    if not endpoint:
        return "(not set)"
    host = endpoint.split("//", 1)[-1].split("/", 1)[0]
    return host


async def _check_embeddings(settings: Settings) -> bool:
    """Call the embedding deployment and validate what comes back."""
    try:
        client = create_embedding_client(settings)
    except AppError as exc:
        print(f"[{FAIL}] embedding client: {exc.message}")
        if exc.detail:
            print(f"         {exc.detail}")
        return False

    print(f"[{INFO}] embedding deployment: {client.model_name}")

    try:
        vectors = await client.embed_texts(["hotel bookings are limited to 220 EUR"])
    except AppError as exc:
        print(f"[{FAIL}] embedding call: {exc.message}")
        if exc.detail:
            print(f"         {exc.detail}")
        return False

    width = len(vectors[0])
    if width != settings.embedding_dimensions:
        print(f"[{FAIL}] embedding width: got {width}, expected {settings.embedding_dimensions}")
        return False

    print(f"[{OK}] embedding call succeeded, vector width {width}")
    return True


async def _check_chat(settings: Settings) -> bool:
    """Confirm the chat deployment answers.

    Skipped until step 4 introduces the chat client; for now the deployment name
    is only reported, so a missing value is visible before it is needed.
    """
    if settings.llm_provider is not LLMProvider.AZURE:
        return True

    if not settings.azure_chat_deployment:
        print(f"[{FAIL}] chat deployment: AZURE_CHAT_DEPLOYMENT is not set")
        return False

    print(f"[{INFO}] chat deployment: {settings.azure_chat_deployment} (used from step 4)")
    return True


async def main() -> int:
    try:
        settings = Settings()
    except ValidationError as exc:
        # A diagnostic tool must not answer a configuration question with a
        # stack trace: the whole reason to run it is to find out what is wrong.
        print(f"[{FAIL}] configuration is invalid:\n")
        for error in exc.errors():
            field = ".".join(str(part) for part in error["loc"])
            message = error["msg"].removeprefix("Value error, ")
            print(f"  {field}: {message}\n")
        return 1

    print(f"provider: {settings.llm_provider.value}")
    if settings.llm_provider is LLMProvider.AZURE:
        print(f"resource: {_redacted_endpoint(settings.azure_openai_endpoint)}")
        print(f"api version: {settings.azure_openai_api_version}")
    print(f"configured vector width: {settings.embedding_dimensions}")
    print()

    # Checked before any network call: a width that cannot be stored makes the
    # provider check pointless, however well it answers.
    try:
        verify_embedding_dimensions(settings)
    except ConfigurationError as exc:
        print(f"[{FAIL}] {exc.message}")
        print(f"         {exc.detail}")
        return 1

    results = [await _check_chat(settings), await _check_embeddings(settings)]

    print()
    if all(results):
        print("All checks passed.")
        return 0

    print("Some checks failed. The application will not work with this configuration.")
    return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
