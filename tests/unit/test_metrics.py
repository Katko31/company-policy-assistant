"""Tests for application metrics.

The point of most of these is agreement: a chat metric must say what the
request's analytics event says, so Grafana and `/analytics/summary` can never
disagree about what a number means. Metrics are captured with the in-memory
`recorded_metrics` fixture (tests/conftest.py).
"""

import uuid
from dataclasses import asdict
from types import SimpleNamespace
from typing import Any

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from app.core.exceptions import GuardrailViolation, LLMRateLimitError
from app.core.metrics import observe_counters
from app.integrations.streaming.base import PublisherStats
from app.schemas.events import RagRequestEvent
from app.services.rag_service import RagService
from tests.conftest import RecordedMetrics
from tests.fixtures.events import RecordingPublisher
from tests.unit.test_openai_llm import TestRateLimitAccounting
from tests.unit.test_rag_pipeline import _chunk, _pipeline
from tests.unit.test_rag_service_events import _StubConversations, _ThrottledLLM

POLICY = "Hotel bookings in Paris are limited to 220 EUR per night."
QUESTION = "What is the hotel limit in Paris?"

# Every label value a chat metric may carry. Anything else -- an id, a file
# name, a fragment of text -- would be an unbounded series and a leak.
ALLOWED_LABELS = {
    "status": {"success", "rejected", "error"},
    "type": {"input", "output"},
    "client": {"llm", "embeddings"},
}


def _service(
    *,
    similarity: float = 0.8,
    llm: object | None = None,
    conversations: object | None = None,
    publisher: RecordingPublisher | None = None,
) -> RagService:
    return RagService(
        pipeline=_pipeline([_chunk(POLICY, similarity)], llm=llm),
        conversations=conversations or _StubConversations(),  # type: ignore[arg-type]
        publisher=publisher or RecordingPublisher(),
        provider="fake",
    )


class _BrokenHistory:
    async def store_exchange(self, conversation_id: uuid.UUID, **kwargs: Any) -> None:
        raise RuntimeError("insert failed")


class TestChatMetrics:
    async def test_success(self, recorded_metrics: RecordedMetrics) -> None:
        await _service().ask(QUESTION)

        assert recorded_metrics.value("chat.requests", status="success", error_code="none") == 1
        assert recorded_metrics.histogram("chat.retrieved_chunks").sum == 1
        assert recorded_metrics.histogram("chat.llm.duration").count == 1
        assert (
            recorded_metrics.value("llm.tokens", model="fake-extractive-model", type="input")
            is not None
        )
        assert recorded_metrics.value("chat.conversation_storage_failures") is None

    async def test_metric_latency_is_the_event_latency(
        self, recorded_metrics: RecordedMetrics, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Measured once and used for both, so the two can never differ."""
        clock = iter([10.0, 12.5])
        monkeypatch.setattr(
            "app.services.rag_service.time", SimpleNamespace(perf_counter=lambda: next(clock))
        )
        publisher = RecordingPublisher()

        await _service(publisher=publisher).ask(QUESTION)

        (event,) = publisher.events
        assert isinstance(event, RagRequestEvent)
        histogram = recorded_metrics.histogram("chat.duration", status="success")
        assert histogram.sum == event.latency_ms / 1000 == 2.5

    async def test_empty_retrieval_has_no_model_latency(
        self, recorded_metrics: RecordedMetrics
    ) -> None:
        """Same rule as the event's llm_latency: only requests that reached the model."""
        await _service(similarity=0.1).ask(QUESTION)

        assert recorded_metrics.value("chat.requests", status="success", error_code="none") == 1
        assert recorded_metrics.histogram("chat.retrieved_chunks").sum == 0
        assert recorded_metrics.histogram("chat.llm.duration") is None
        assert recorded_metrics.points("llm.tokens") == []

    async def test_rejection(self, recorded_metrics: RecordedMetrics) -> None:
        with pytest.raises(GuardrailViolation):
            await _service().ask("")

        labels = {"status": "rejected", "error_code": "guardrail_violation"}
        assert recorded_metrics.value("chat.requests", **labels) == 1
        assert recorded_metrics.histogram("chat.duration", status="rejected").count == 1
        assert recorded_metrics.histogram("chat.retrieved_chunks") is None

    async def test_model_failure(self, recorded_metrics: RecordedMetrics) -> None:
        with pytest.raises(LLMRateLimitError):
            await _service(llm=_ThrottledLLM()).ask(QUESTION)

        assert (
            recorded_metrics.value("chat.requests", status="error", error_code="llm_rate_limit")
            == 1
        )
        assert recorded_metrics.histogram("chat.llm.duration") is None

    async def test_storage_failure_is_counted_although_the_request_succeeded(
        self, recorded_metrics: RecordedMetrics
    ) -> None:
        """The reason this metric exists: success_rate cannot see it."""
        await _service(conversations=_BrokenHistory()).ask(QUESTION)

        assert recorded_metrics.value("chat.conversation_storage_failures") == 1
        labels = {"status": "success", "error_code": "conversation_storage_error"}
        assert recorded_metrics.value("chat.requests", **labels) == 1

    async def test_labels_are_bounded(self, recorded_metrics: RecordedMetrics) -> None:
        for service in (_service(), _service(conversations=_BrokenHistory())):
            await service.ask(QUESTION)
        with pytest.raises(GuardrailViolation):
            await _service().ask("")

        for name in ("chat.requests", "chat.duration", "llm.tokens"):
            for point in recorded_metrics.points(name):
                for key, value in point.attributes.items():
                    assert key in {*ALLOWED_LABELS, "error_code", "model"}, key
                    if key in ALLOWED_LABELS:
                        assert value in ALLOWED_LABELS[key], (key, value)
                    assert QUESTION not in str(value)


class TestProviderMetrics:
    async def test_absorbed_retries_and_429s_are_counted(
        self, recorded_metrics: RecordedMetrics, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        helper = TestRateLimitAccounting
        client = helper._client(
            monkeypatch, [helper._rate_limit(), helper._rate_limit(), helper._completion()]
        )

        await client.generate([])

        assert recorded_metrics.value("provider.retries", client="llm") == 2
        assert recorded_metrics.value("provider.rate_limited", client="llm") == 2

    async def test_the_final_429_is_counted_too(
        self, recorded_metrics: RecordedMetrics, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        helper = TestRateLimitAccounting
        client = helper._client(monkeypatch, [helper._rate_limit() for _ in range(4)])

        with pytest.raises(LLMRateLimitError):
            await client.generate([])

        assert recorded_metrics.value("provider.retries", client="llm") == 3
        assert recorded_metrics.value("provider.rate_limited", client="llm") == 4

    async def test_a_clean_call_creates_no_series(
        self, recorded_metrics: RecordedMetrics, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        helper = TestRateLimitAccounting
        client = helper._client(monkeypatch, [helper._completion()])

        await client.generate([])

        assert recorded_metrics.points("provider.retries") == []


class TestObservedCounters:
    def test_totals_are_read_at_collection(self) -> None:
        """Read, not counted again: the metric follows the component's own totals."""
        reader = InMemoryMetricReader()
        meter = MeterProvider(metric_readers=[reader]).get_meter("test")
        stats = PublisherStats()
        observe_counters(
            "events.publisher",
            lambda: asdict(stats),
            labels={"publisher": "kinesis"},
            meter=meter,
        )

        stats.accepted, stats.published, stats.dropped = 5, 3, 1
        recorded = RecordedMetrics(reader, MeterProvider())

        assert recorded.value("events.publisher.accepted", publisher="kinesis") == 5
        assert recorded.value("events.publisher.published", publisher="kinesis") == 3
        assert recorded.value("events.publisher.dropped", publisher="kinesis") == 1
        assert recorded.value("events.publisher.failed_attempts", publisher="kinesis") == 0

        stats.accepted = 8
        assert recorded.value("events.publisher.accepted", publisher="kinesis") == 8

    def test_consumer_stats_fields_all_become_counters(self) -> None:
        from consumer.kinesis_consumer import ConsumerStats

        reader = InMemoryMetricReader()
        meter = MeterProvider(metric_readers=[reader]).get_meter("test")
        stats = ConsumerStats(records_read=4, events_written=3, write_errors=1)
        observe_counters("events.consumer", lambda: asdict(stats), meter=meter)

        recorded = RecordedMetrics(reader, MeterProvider())
        for field, value in asdict(stats).items():
            assert recorded.value(f"events.consumer.{field}") == value, field


# --- Series created at zero ------------------------------------------------
#
# Prometheus' increase() cannot see a counter's first increment when the series
# is born at 1. Without these zeros, one storage failure or the first error of a
# kind reads as 0 on the dashboard.


def test_api_series_start_at_zero(recorded_metrics: RecordedMetrics) -> None:
    from app.core.metrics import prime_api_series

    prime_api_series()

    assert recorded_metrics.value("chat.conversation_storage_failures") == 0
    assert recorded_metrics.value("chat.requests", status="success", error_code="none") == 0
    assert recorded_metrics.value("chat.requests", status="error", error_code="llm_rate_limit") == 0
    for client in ("llm", "embeddings"):
        assert recorded_metrics.value("provider.retries", client=client) == 0
        assert recorded_metrics.value("provider.rate_limited", client=client) == 0


def test_chat_outcomes_mirror_how_the_service_classifies_errors() -> None:
    from app.core.exceptions import AppError
    from app.core.metrics import chat_outcomes

    outcomes = set(chat_outcomes())

    assert ("rejected", GuardrailViolation.error_code) in outcomes
    assert ("error", GuardrailViolation.error_code) not in outcomes
    assert ("error", LLMRateLimitError.error_code) in outcomes
    # What RagService records for an exception that is not an AppError.
    assert ("error", AppError.error_code) in outcomes
    assert ("success", "conversation_storage_error") in outcomes
    statuses = {status for status, _ in outcomes}
    assert statuses == ALLOWED_LABELS["status"]


def test_worker_series_cover_every_recorded_outcome(recorded_metrics: RecordedMetrics) -> None:
    """Every outcome the worker records must have been created at zero."""
    import re
    from pathlib import Path

    from app.core.metrics import INGESTION_OUTCOMES, prime_worker_series

    source = (Path(__file__).resolve().parents[2] / "app/worker.py").read_text()
    calls = re.findall(r"record_ingestion\(([^)]*)\)", source)
    recorded = {value for call in calls for value in re.findall(r'"([a-z]+)"', call)}
    assert recorded, "no record_ingestion calls found; the pattern is broken"
    assert recorded <= set(INGESTION_OUTCOMES)

    prime_worker_series()

    for outcome in INGESTION_OUTCOMES:
        assert recorded_metrics.value("ingestion.tasks", outcome=outcome) == 0
    assert recorded_metrics.value("recovery.documents", action="requeued") == 0
    assert recorded_metrics.value("recovery.files_removed") == 0


def test_a_new_publisher_replaces_the_old_source_and_stays_monotonic() -> None:
    """A second lifespan registers a new publisher under the same names.

    The SDK keeps the first callback and ignores the second, so the counters
    froze at the first publisher's totals. The new publisher counts from zero;
    its totals are added to the old one's final ones, so the counter keeps
    rising instead of dropping (which Prometheus would read as a reset).
    """
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("app")
    first, second = PublisherStats(), PublisherStats()
    first.published = 3
    observe_counters("events.publisher", lambda: asdict(first), labels={"p": "k"}, meter=meter)

    second.published = 9
    observe_counters("events.publisher", lambda: asdict(second), labels={"p": "k"}, meter=meter)

    recorded = RecordedMetrics(reader, MeterProvider())
    assert recorded.value("events.publisher.published", p="k") == 12
    second.published = 10
    assert recorded.value("events.publisher.published", p="k") == 13


def test_returning_to_a_publisher_kind_continues_its_series() -> None:
    """kinesis -> none -> kinesis is one kinesis series: 3, then 3 + 7."""
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("app")
    recorded = RecordedMetrics(reader, MeterProvider())
    seen = []
    for kind, accepted in (("kinesis", 3), ("none", 1), ("kinesis", 7)):
        stats = PublisherStats()
        stats.accepted = accepted
        observe_counters(
            "events.publisher", lambda s=stats: asdict(s), labels={"p": kind}, meter=meter
        )
        seen.append(recorded.value("events.publisher.accepted", p=kind))

    assert seen == [3, 1, 10]


def test_another_publisher_kind_starts_its_own_series() -> None:
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("app")
    first, second = PublisherStats(), PublisherStats()
    first.dropped, second.dropped = 4, 1
    observe_counters("events.publisher", lambda: asdict(first), labels={"p": "none"}, meter=meter)
    observe_counters(
        "events.publisher", lambda: asdict(second), labels={"p": "kinesis"}, meter=meter
    )

    recorded = RecordedMetrics(reader, MeterProvider())
    assert recorded.value("events.publisher.dropped", p="kinesis") == 1
