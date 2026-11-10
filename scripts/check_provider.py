"""Verify that the configured LLM provider actually works.

Run before switching the application over, and whenever a model changes:

    make check-provider

Reports what the provider does, never what it is configured with. The API key
is read through Settings and never printed -- the point is to make the
configuration testable without putting the credential anywhere it could be seen,
copied out of a terminal, or captured in a transcript.

The check that matters most is the vector width. text-embedding-3-large
returns 3072 dimensions unless asked for fewer, which pgvector can
store but cannot index, so retrieval would quietly degrade to scanning every
chunk. Catching that here beats discovering it after ingesting a corpus.
"""

import asyncio
import sys

from pydantic import ValidationError

from app.core.config import Settings
from app.core.exceptions import AppError, ConfigurationError
from app.core.startup import verify_embedding_dimensions, verify_embedding_model_width
from app.integrations.embeddings.factory import create_embedding_client
from app.integrations.llm.base import MessageRole, PromptMessage
from app.integrations.llm.factory import create_llm_client

OK = "  OK   "
FAIL = " FAIL  "
INFO = " INFO  "


async def _check_embeddings(settings: Settings) -> bool:
    """Call the embedding model and validate what comes back."""
    try:
        client = create_embedding_client(settings)
    except AppError as exc:
        print(f"[{FAIL}] embedding client: {exc.message}")
        if exc.detail:
            print(f"         {exc.detail}")
        return False

    print(f"[{INFO}] embedding model: {client.model_name}")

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
    """Send one tiny request to the chat model.

    Costs a fraction of a cent, and is the only way to learn that the key works
    *and* that the project has access to this particular model -- the two fail
    with different errors, and only a real call distinguishes them.
    """
    try:
        client = create_llm_client(settings)
    except AppError as exc:
        print(f"[{FAIL}] chat client: {exc.message}")
        if exc.detail:
            print(f"         {exc.detail}")
        return False

    print(f"[{INFO}] chat model: {client.model_name}")

    try:
        response = await client.generate(
            [PromptMessage(role=MessageRole.USER, content="Reply with the single word: ok")],
            max_output_tokens=5,
        )
    except AppError as exc:
        print(f"[{FAIL}] chat call: {exc.message}")
        if exc.detail:
            print(f"         {exc.detail}")
        return False

    # Token counts and latency only; the reply itself is not printed.
    print(
        f"[{OK}] chat call succeeded: {response.input_tokens}+{response.output_tokens} "
        f"tokens in {response.latency_ms} ms"
    )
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
    print(f"configured vector width: {settings.embedding_dimensions}")
    print()

    # Checked before any network call: a width that cannot be stored, or that
    # the model cannot produce, makes the provider check pointless however well
    # it answers.
    try:
        verify_embedding_dimensions(settings)
        verify_embedding_model_width(settings)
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
