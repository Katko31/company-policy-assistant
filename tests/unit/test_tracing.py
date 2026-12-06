"""Tests for manual spans: their shape, and that they never carry text.

Spans are captured with the in-memory `spans` fixture (tests/conftest.py),
which never touches the global tracer provider.
"""

import uuid
from typing import Any

import pytest
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from app.core.exceptions import GuardrailViolation, LLMRateLimitError
from app.core.tracing import span
from app.services.rag_service import RagService
from tests.fixtures.events import RecordingPublisher
from tests.unit.test_openai_llm import TestRateLimitAccounting
from tests.unit.test_rag_pipeline import _chunk, _pipeline
from tests.unit.test_rag_service_events import _StubConversations, _ThrottledLLM

# Unique strings that must never appear anywhere in telemetry: one in the
# question, one in the retrieved passage (and so in the prompt and the answer).
QUESTION_MARKER = "zqxQUESTIONmarker7"
PASSAGE_MARKER = "zqxPASSAGEmarker7"
QUESTION = f"What is the hotel limit in Paris? {QUESTION_MARKER}"
POLICY = f"Hotel bookings in Paris are limited to 220 EUR per night. {PASSAGE_MARKER}"


def _by_name(exporter: InMemorySpanExporter) -> dict[str, ReadableSpan]:
    return {s.name: s for s in exporter.get_finished_spans()}


def _everything_recorded(exporter: InMemorySpanExporter) -> str:
    """Every string a span exports: names, attributes, events, status."""
    parts: list[str] = []
    for s in exporter.get_finished_spans():
        parts.append(s.name)
        parts.extend(f"{k}={v}" for k, v in (s.attributes or {}).items())
        for event in s.events:
            parts.append(event.name)
            parts.extend(f"{k}={v}" for k, v in (event.attributes or {}).items())
        parts.append(s.status.description or "")
    return "\n".join(parts)


def _service(llm: object | None = None, conversations: object | None = None) -> RagService:
    return RagService(
        pipeline=_pipeline([_chunk(POLICY, 0.8)], llm=llm),
        conversations=conversations or _StubConversations(),  # type: ignore[arg-type]
        publisher=RecordingPublisher(),
        provider="fake",
    )


class TestSpanHelper:
    def test_failure_is_recorded_by_code_not_message(self, spans: InMemorySpanExporter) -> None:
        """The default would attach `str(exc)` and a traceback as an event."""
        with pytest.raises(LLMRateLimitError), span("call"):
            raise LLMRateLimitError(f"vendor said: {QUESTION_MARKER}")

        (recorded,) = spans.get_finished_spans()
        assert recorded.attributes is not None
        assert recorded.attributes["error.type"] == "llm_rate_limit"
        assert recorded.status.status_code is StatusCode.ERROR
        assert recorded.events == ()
        assert QUESTION_MARKER not in _everything_recorded(spans)

    def test_unknown_exceptions_are_recorded_by_class_name(
        self, spans: InMemorySpanExporter
    ) -> None:
        with pytest.raises(RuntimeError), span("call"):
            raise RuntimeError(f"connection to host failed {QUESTION_MARKER}")

        (recorded,) = spans.get_finished_spans()
        assert recorded.attributes is not None
        assert recorded.attributes["error.type"] == "RuntimeError"
        assert QUESTION_MARKER not in _everything_recorded(spans)

    def test_rejection_is_not_an_error(self, spans: InMemorySpanExporter) -> None:
        """Trace error rates must mirror success_rate, which excludes rejections."""
        with pytest.raises(GuardrailViolation), span("call"):
            raise GuardrailViolation("rejected")

        (recorded,) = spans.get_finished_spans()
        assert recorded.attributes is not None
        assert recorded.attributes["error.type"] == "guardrail_violation"
        assert recorded.status.status_code is StatusCode.UNSET


class TestChatSpans:
    async def test_successful_request_has_every_step_under_one_root(
        self, spans: InMemorySpanExporter
    ) -> None:
        await _service().ask(QUESTION)

        by_name = _by_name(spans)
        steps = [
            "guardrails.input",
            "embedding.query",
            "retrieval.search",
            "guardrails.context",
            "prompt.build",
            "llm.generate",
            "guardrails.output",
            "conversation.store",
        ]
        assert set(by_name) == {"rag.request", *steps}
        root = by_name["rag.request"]
        assert root.parent is None
        for name in steps:
            parent = by_name[name].parent
            assert parent is not None
            assert parent.span_id == root.context.span_id, name

        # Children finish in the order they ran: read, model, write.
        finished = [s.name for s in spans.get_finished_spans()]
        assert finished.index("retrieval.search") < finished.index("llm.generate")
        assert finished.index("llm.generate") < finished.index("conversation.store")

        assert root.attributes is not None
        assert root.attributes["rag.status"] == "success"
        assert root.attributes["rag.retrieved_chunks"] == 1
        assert root.attributes["rag.conversation_stored"] is True
        llm = by_name["llm.generate"].attributes
        assert llm is not None
        assert llm["gen_ai.usage.input_tokens"] >= 0

    async def test_empty_retrieval_never_reaches_the_model(
        self, spans: InMemorySpanExporter
    ) -> None:
        service = RagService(
            pipeline=_pipeline([_chunk(POLICY, 0.1)]),
            conversations=_StubConversations(),  # type: ignore[arg-type]
            publisher=RecordingPublisher(),
            provider="fake",
        )

        await service.ask(QUESTION)

        by_name = _by_name(spans)
        assert "llm.generate" not in by_name
        assert "prompt.build" not in by_name
        context = by_name["guardrails.context"].attributes
        assert context is not None
        assert context["retrieval.rejected_by_threshold"] == 1

    async def test_rejected_question_is_tagged_not_failed(
        self, spans: InMemorySpanExporter
    ) -> None:
        with pytest.raises(GuardrailViolation):
            await _service().ask("")

        root = _by_name(spans)["rag.request"]
        assert root.attributes is not None
        assert root.attributes["rag.status"] == "rejected"
        assert root.status.status_code is StatusCode.UNSET

    async def test_model_failure_marks_the_request_failed(
        self, spans: InMemorySpanExporter
    ) -> None:
        with pytest.raises(LLMRateLimitError):
            await _service(llm=_ThrottledLLM()).ask(QUESTION)

        by_name = _by_name(spans)
        root = by_name["rag.request"]
        assert root.attributes is not None
        assert root.attributes["rag.status"] == "error"
        assert root.attributes["error.type"] == "llm_rate_limit"
        assert root.status.status_code is StatusCode.ERROR
        assert by_name["llm.generate"].status.status_code is StatusCode.ERROR

    async def test_storage_failure_is_findable_but_not_an_error(
        self, spans: InMemorySpanExporter
    ) -> None:
        """The user got the answer, so the request did not fail; the history did."""

        class Broken:
            async def store_exchange(self, conversation_id: uuid.UUID, **kwargs: Any) -> None:
                raise RuntimeError(f"insert failed for {QUESTION_MARKER}")

        await _service(conversations=Broken()).ask(QUESTION)

        by_name = _by_name(spans)
        root = by_name["rag.request"]
        assert root.attributes is not None
        assert root.attributes["rag.conversation_stored"] is False
        assert root.attributes["error.type"] == "conversation_storage_error"
        assert root.status.status_code is StatusCode.UNSET
        assert by_name["conversation.store"].status.status_code is StatusCode.ERROR
        assert QUESTION_MARKER not in _everything_recorded(spans)

    async def test_no_text_reaches_any_span(self, spans: InMemorySpanExporter) -> None:
        """Neither the question nor a passage, the prompt or the answer."""
        result = await _service().ask(QUESTION)
        assert PASSAGE_MARKER in result.answer or result.passages  # the text exists

        recorded = _everything_recorded(spans)
        assert QUESTION_MARKER not in recorded
        assert PASSAGE_MARKER not in recorded
        assert "Hotel bookings" not in recorded


class TestProviderAttempts:
    async def test_each_retry_is_its_own_span(
        self, spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        helper = TestRateLimitAccounting
        client = helper._client(
            monkeypatch, [helper._rate_limit(), helper._rate_limit(), helper._completion()]
        )

        await client.generate([])

        attempts = [s for s in spans.get_finished_spans() if s.name == "llm.attempt"]
        assert [s.attributes["retry.attempt"] for s in attempts if s.attributes] == [1, 2, 3]
        assert [s.status.status_code for s in attempts] == [
            StatusCode.ERROR,
            StatusCode.ERROR,
            StatusCode.UNSET,
        ]
        assert attempts[0].attributes is not None
        assert attempts[0].attributes["error.type"] == "RateLimitError"
