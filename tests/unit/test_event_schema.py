"""The event schema shared by the producer and the consumer."""

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.schemas.events import EVENT_PARQUET_SCHEMA, RagRequestEvent
from tests.fixtures.events import make_event


def test_round_trips_through_json() -> None:
    event = make_event()

    assert RagRequestEvent.model_validate_json(event.model_dump_json()) == event


def test_each_event_gets_its_own_id() -> None:
    """Deduplication depends on it: two requests must never share an id."""
    assert make_event().event_id != make_event().event_id


def test_naive_timestamp_is_rejected() -> None:
    """Read as local time in one process and UTC in another, it would land in
    a different day's partition near midnight."""
    with pytest.raises(ValidationError, match="timezone"):
        make_event(timestamp=datetime(2026, 11, 12, 23, 30))


def test_timestamp_is_normalised_to_utc() -> None:
    plus_two = timezone(timedelta(hours=2))
    event = make_event(timestamp=datetime(2026, 11, 13, 1, 30, tzinfo=plus_two))

    assert event.timestamp.utcoffset() == timedelta(0)
    assert event.timestamp.date().isoformat() == "2026-11-12"


def test_partition_key_is_the_conversation_when_known() -> None:
    conversation = uuid.uuid4()

    assert make_event(conversation_id=conversation).partition_key() == str(conversation)


def test_partition_key_falls_back_to_the_request() -> None:
    request = uuid.uuid4()
    event = make_event(conversation_id=None, request_id=request)

    assert event.partition_key() == str(request)


def test_unknown_fields_from_a_newer_producer_are_ignored() -> None:
    """Rejecting them would make every deployment order an outage."""
    payload = json.loads(make_event().model_dump_json())
    payload["field_added_later"] = 42

    assert RagRequestEvent.model_validate(payload).latency_ms == 120


def test_negative_metrics_are_rejected() -> None:
    with pytest.raises(ValidationError):
        make_event(latency_ms=-1)


def test_event_carries_no_conversation_text() -> None:
    """The analytics store must never hold questions, answers or passages."""
    fields = set(RagRequestEvent.model_fields)

    assert not fields & {"question", "answer", "text", "prompt", "passages", "content"}


def test_parquet_schema_covers_every_field() -> None:
    """The writer stores and the analytics service reads these columns. A field
    added to the event and not here would be silently dropped from the dataset."""
    assert set(EVENT_PARQUET_SCHEMA) == set(RagRequestEvent.model_fields)
