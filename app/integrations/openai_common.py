"""Client construction shared by the OpenAI chat and embedding adapters.

Kept apart from both adapters so neither imports the other: each factory loads
its adapter lazily, and an embeddings import that dragged in the chat module
would quietly undo that isolation.
"""

from openai import AsyncOpenAI, DefaultAsyncHttpxClient, Timeout

from app.core.config import Settings

OPENAI_BASE_URL = "https://api.openai.com/v1"


def build_timeout(settings: Settings) -> Timeout:
    """Separate limits for connecting and for the whole request.

    A single number applies to every phase alike, so an unreachable host would
    be waited on for the full request budget -- 30 s to learn what a 5 s connect
    timeout reports at once. `llm_connect_timeout_seconds` existed in Settings
    for a long time without being read by anything; this is where it lands.

    `openai.Timeout` is httpx's class re-exported by the SDK. Importing it from
    there rather than from httpx keeps the code on a declared dependency:
    httpx itself arrives only transitively.
    """
    return Timeout(
        settings.llm_request_timeout_seconds,
        connect=settings.llm_connect_timeout_seconds,
    )


def build_client(
    settings: Settings,
    api_key: str,
    *,
    http_client: DefaultAsyncHttpxClient | None = None,
) -> AsyncOpenAI:
    """The SDK client both adapters use.

    The key and endpoint are passed explicitly. Left as None, the SDK falls back
    to OPENAI_API_KEY / OPENAI_BASE_URL from the process environment -- a second
    configuration source that bypasses Settings, so a stray variable in a shell
    profile could redirect every call, key included.

    `max_retries=0` is deliberate: retries are owned by the adapters, and the
    SDK's own would nest inside them, multiplying attempts while hiding the real
    count from telemetry.

    `http_client` exists for tests: a client on an `httpx.MockTransport` runs
    the real SDK -- request building, response parsing, status-to-exception
    mapping -- with no network. Production passes nothing and gets the SDK's
    own pooled client.
    """
    return AsyncOpenAI(
        api_key=api_key,
        base_url=OPENAI_BASE_URL,
        timeout=build_timeout(settings),
        max_retries=0,
        http_client=http_client,
    )
