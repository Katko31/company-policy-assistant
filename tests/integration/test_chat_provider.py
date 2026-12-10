"""Full chat through the real OpenAI adapters, with the provider's HTTP mocked.

`test_chat.py` swaps whole clients for the fakes, so the adapters -- request
building in the SDK, response parsing, retry classification, 429 counting, error
normalisation -- never run inside a real request there. Here they do: both
adapters are the production classes, given an `httpx.MockTransport` in place of
the network. Everything else is real too: route, guardrails, PostgreSQL and
pgvector, transaction handling, the event the service publishes.

The mocked provider answers like the fake client (same hashing embeddings, same
extractive answer), so retrieval and citations behave as they do offline. What
changes is the transport: it can return 429s, 5xx and 401s with vendor-shaped
bodies, which a fake client cannot.

No request can leave the machine: a MockTransport has no network, and every
request it sees is recorded and checked.
"""

import array
import asyncio
import base64
import json
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import DefaultAsyncHttpxClient
from sqlalchemy import text
from tenacity import wait_none

from app.api.dependencies import get_embedding_client, get_event_publisher, get_llm_client
from app.core.config import LLMProvider, Settings
from app.core.exceptions import LLMAuthenticationError, LLMError, LLMRateLimitError
from app.db.session import check_database, create_engine
from app.integrations.embeddings.fake import FakeEmbeddingClient
from app.integrations.embeddings.openai_client import OpenAIEmbeddingClient
from app.integrations.llm.base import MessageRole, PromptMessage
from app.integrations.llm.fake import FakeLLMClient
from app.integrations.llm.openai_client import OpenAILLMClient
from app.main import create_app
from app.schemas.events import EventType, RagRequestEvent, RequestStatus
from app.worker import _ingest
from tests.conftest import skip_or_fail_without_database
from tests.fixtures.events import RecordingPublisher
from tests.integration.conftest import RecordingQueue

pytestmark = pytest.mark.integration

CHAT_MODEL = "gpt-4o-mini"
EMBEDDING_MODEL = "text-embedding-3-large"
# A key that cannot be real, so a request that somehow left the machine would
# be refused, and so the real key from .env is never placed in a request.
TEST_KEY = "sk-test-not-a-real-key"
# Vendor error text that must never reach a client.
VENDOR_SECRET = "org-SECRET123"
# Distinct from anything the fake model would report, so the test can tell that
# the numbers came from the mocked provider's `usage` block.
PROMPT_TOKENS = 1234
COMPLETION_TOKENS = 56

TRAVEL_POLICY = b"""Acme Travel Policy

Hotel bookings in Paris are limited to 220 EUR per night. Bookings above this
limit require written manager approval obtained before the stay.

Meal expenses are reimbursed up to 40 EUR per day in Europe.
"""


@dataclass
class MockProvider:
    """The OpenAI API as far as the adapters can tell.

    `chat_failures` and `embedding_failures` are status codes returned, one per
    request and in order, before requests start succeeding.
    """

    dimensions: int
    chat_failures: list[int] = field(default_factory=list)
    embedding_failures: list[int] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._embedder = FakeEmbeddingClient(dimensions=self.dimensions)
        self._model = FakeLLMClient(model_name=CHAT_MODEL)

    def calls(self, path: str) -> int:
        return sum(1 for request in self.requests if request.url.path.endswith(path))

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content)

        if request.url.path.endswith("/embeddings"):
            if self.embedding_failures:
                return _error(self.embedding_failures.pop(0))
            return await self._embeddings(body)
        if request.url.path.endswith("/chat/completions"):
            if self.chat_failures:
                return _error(self.chat_failures.pop(0))
            return await self._chat(body)
        return httpx.Response(404, json={"error": {"message": "unknown path"}})

    async def _embeddings(self, body: dict[str, object]) -> httpx.Response:
        inputs = body["input"]
        assert isinstance(inputs, list)
        vectors = await self._embedder.embed_texts([str(item) for item in inputs])

        # The SDK asks for base64 unless told otherwise, and decodes float32.
        as_base64 = body.get("encoding_format") == "base64"
        data = [
            {
                "object": "embedding",
                "index": index,
                "embedding": (
                    base64.b64encode(array.array("f", vector).tobytes()).decode()
                    if as_base64
                    else vector
                ),
            }
            for index, vector in enumerate(vectors)
        ]
        return httpx.Response(
            200,
            json={
                "object": "list",
                "data": data,
                "model": body["model"],
                "usage": {"prompt_tokens": len(inputs), "total_tokens": len(inputs)},
            },
        )

    async def _chat(self, body: dict[str, object]) -> httpx.Response:
        raw = body["messages"]
        assert isinstance(raw, list)
        messages = [
            PromptMessage(role=MessageRole(item["role"]), content=item["content"]) for item in raw
        ]
        reply = await self._model.generate(messages, json_mode=True)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 0,
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": reply.text},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": PROMPT_TOKENS,
                    "completion_tokens": COMPLETION_TOKENS,
                    "total_tokens": PROMPT_TOKENS + COMPLETION_TOKENS,
                },
            },
        )


def _error(status: int) -> httpx.Response:
    """A vendor-shaped error, carrying text that must never be passed on."""
    return httpx.Response(
        status,
        json={
            "error": {
                "message": f"Request failed for organization {VENDOR_SECRET}",
                "type": "test_error",
                "code": None,
            }
        },
    )


def _adapter_settings() -> Settings:
    """Settings for the adapters: OpenAI selected, with a key that cannot work.

    One retry, so a persistent failure is retried once and then reported.
    """
    return Settings(
        llm_provider=LLMProvider.OPENAI,
        openai_api_key=TEST_KEY,
        openai_chat_model=CHAT_MODEL,
        openai_embedding_model=EMBEDDING_MODEL,
        llm_max_retries=1,
    )


@dataclass
class Harness:
    client: TestClient
    provider: MockProvider
    publisher: RecordingPublisher
    ingest: Callable[[], Awaitable[None]]

    def ask(self, question: str) -> httpx.Response:
        return self.client.post("/api/v1/chat", json={"question": question})

    def events(self) -> list[RagRequestEvent]:
        return [e for e in self.publisher.events if isinstance(e, RagRequestEvent)]


@pytest.fixture
def harness(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    engine = create_engine(Settings())
    reachable = asyncio.run(check_database(engine))
    asyncio.run(engine.dispose())
    if not reachable:
        skip_or_fail_without_database(
            request.config, "PostgreSQL is not available; run 'make up && make migrate'"
        )

    # Backoff is real policy but dead time here; the attempt count is what the
    # tests check.
    for module in ("llm", "embeddings"):
        monkeypatch.setattr(
            f"app.integrations.{module}.openai_client.wait_exponential_jitter",
            lambda **kwargs: wait_none(),
        )

    settings = _adapter_settings()
    provider = MockProvider(dimensions=settings.embedding_dimensions)

    def http_client() -> DefaultAsyncHttpxClient:
        return DefaultAsyncHttpxClient(transport=httpx.MockTransport(provider.handle))

    embedder = OpenAIEmbeddingClient(settings, http_client=http_client())
    llm = OpenAILLMClient(settings, http_client=http_client())
    publisher = RecordingPublisher()

    app = create_app()
    app.dependency_overrides[get_embedding_client] = lambda: embedder
    app.dependency_overrides[get_llm_client] = lambda: llm
    app.dependency_overrides[get_event_publisher] = lambda: publisher

    with TestClient(app) as client:
        client.app.state.task_queue = RecordingQueue()  # type: ignore[attr-defined]

        async def ingest() -> None:
            """Upload the policy and run the queued task, embedding through the mock.

            Uses a separate adapter instance: the app's one belongs to the
            TestClient's event loop, and this runs on the test's.
            """
            response = client.post(
                "/api/v1/documents/upload",
                files={"file": ("provider_policy.txt", TRAVEL_POLICY, "text/plain")},
            )
            assert response.status_code == 202, response.text
            recorder: RecordingQueue = client.app.state.task_queue  # type: ignore[attr-defined]
            _, args = recorder.queued[-1]
            await _ingest(
                uuid.UUID(str(args[0])),
                Path(str(args[1])),
                OpenAIEmbeddingClient(settings, http_client=http_client()),
            )

        yield Harness(client, provider, publisher, ingest)


async def _conversation_count() -> int:
    engine = create_engine(Settings())
    try:
        async with engine.connect() as connection:
            result = await connection.execute(text("SELECT count(*) FROM conversations"))
            return int(result.scalar_one())
    finally:
        await engine.dispose()


async def test_answer_comes_through_the_real_adapters(harness: Harness) -> None:
    await harness.ingest()

    response = harness.ask("What is the hotel limit in Paris?")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["sufficient_context"] is True
    assert "220" in body["answer"]
    assert body["sources"][0]["document"] == "provider_policy.txt"

    # The requests were real SDK requests, with our key and models only.
    assert harness.provider.calls("/chat/completions") == 1
    for sent in harness.provider.requests:
        assert sent.url.host == "api.openai.com"
        assert sent.headers["authorization"] == f"Bearer {TEST_KEY}"
    chat_request = json.loads(
        next(
            r for r in harness.provider.requests if r.url.path.endswith("/chat/completions")
        ).content
    )
    assert chat_request["model"] == CHAT_MODEL
    assert chat_request["response_format"] == {"type": "json_object"}

    # Token counts are the provider's, parsed from `usage` by the adapter.
    [event] = harness.events()
    assert event.status is RequestStatus.SUCCESS
    assert event.model == CHAT_MODEL
    assert (event.input_tokens, event.output_tokens) == (PROMPT_TOKENS, COMPLETION_TOKENS)
    assert (event.retry_count, event.rate_limit_count) == (0, 0)
    assert str(event.request_id) == body["request_id"]


async def test_a_throttled_model_call_is_retried_and_counted(harness: Harness) -> None:
    await harness.ingest()
    harness.provider.chat_failures = [429]

    response = harness.ask("What is the hotel limit in Paris?")

    assert response.status_code == 200, response.text
    assert harness.provider.calls("/chat/completions") == 2
    [event] = harness.events()
    assert event.status is RequestStatus.SUCCESS
    assert (event.retry_count, event.rate_limit_count) == (1, 1)


async def test_a_throttled_query_embedding_is_counted_on_the_event(harness: Harness) -> None:
    """The 429 happens before the model is called and must not be lost."""
    await harness.ingest()
    harness.provider.embedding_failures = [429]

    response = harness.ask("What is the hotel limit in Paris?")

    assert response.status_code == 200, response.text
    [event] = harness.events()
    assert (event.retry_count, event.rate_limit_count) == (1, 1)


@pytest.mark.parametrize(
    ("status", "expected", "attempts"),
    [
        # Transient: retried once (llm_max_retries=1), then reported.
        (503, LLMError, 2),
        (429, LLMRateLimitError, 2),
        # Credentials: never retried.
        (401, LLMAuthenticationError, 1),
    ],
)
async def test_a_failed_model_call_writes_nothing_and_reports_one_event(
    harness: Harness, status: int, expected: type[LLMError], attempts: int
) -> None:
    await harness.ingest()
    harness.provider.chat_failures = [status] * attempts

    response = harness.ask("What is the hotel limit in Paris?")

    body = response.json()
    assert response.status_code == expected.status_code
    assert body["error"]["code"] == expected.error_code
    # Neither the vendor's text nor its exception class reaches the client.
    assert VENDOR_SECRET not in response.text
    assert "Error" not in body["error"]["message"]

    assert harness.provider.calls("/chat/completions") == attempts
    assert await _conversation_count() == 0

    [event] = harness.events()
    assert event.event_type is EventType.FAILED
    assert event.status is RequestStatus.ERROR
    assert event.error_code == expected.error_code
    assert event.retry_count == attempts - 1
    assert event.rate_limit_count == (attempts if status == 429 else 0)
