"""Test doubles for event publishing, and an event factory."""

import uuid
from datetime import UTC, datetime
from typing import Any

from app.integrations.streaming.base import PublisherStats
from app.schemas.events import BaseEvent, EventType, RagRequestEvent, RequestStatus


class RecordingPublisher:
    """An EventPublisher that keeps what it is given."""

    def __init__(self) -> None:
        self.events: list[BaseEvent] = []
        self._stats = PublisherStats()

    @property
    def stats(self) -> PublisherStats:
        return self._stats

    def publish(self, event: BaseEvent) -> None:
        self._stats.accepted += 1
        self.events.append(event)

    async def ping(self) -> bool:
        return True


class ExplodingPublisher(RecordingPublisher):
    """Breaks the never-raise contract, to prove callers survive it anyway."""

    def publish(self, event: BaseEvent) -> None:
        raise RuntimeError("publisher is broken")


def make_event(**overrides: Any) -> RagRequestEvent:
    """A valid completed event; override any field."""
    fields: dict[str, Any] = {
        "event_type": EventType.COMPLETED,
        "status": RequestStatus.SUCCESS,
        "request_id": uuid.uuid4(),
        "conversation_id": uuid.uuid4(),
        "provider": "fake",
        "model": "fake-model",
        "latency_ms": 120,
        "input_tokens": 300,
        "output_tokens": 40,
        "retrieved_chunks": 3,
        "sufficient_context": True,
        "timestamp": datetime(2026, 11, 12, 10, 0, tzinfo=UTC),
    }
    fields.update(overrides)
    return RagRequestEvent(**fields)
