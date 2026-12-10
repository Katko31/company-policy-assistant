"""The whole event path against a real Kinesis (LocalStack).

producer -> stream -> consumer -> Parquet, using the same classes the API and
the consumer process use. The fakes in the unit tests can only check what the
fakes were told the API does; this checks what LocalStack actually does with
our requests -- record encoding, partition keys, iterator types, sequence
numbers.

Each test gets its own throwaway stream (`kinesis_stream`), deleted afterwards.
"""

from pathlib import Path
from typing import TYPE_CHECKING

import polars as pl
import pytest

from app.integrations.streaming.kinesis_producer import KinesisEventPublisher
from tests.fixtures.events import make_event
from tests.fixtures.kinesis import consume, stored_events

if TYPE_CHECKING:
    from types_aiobotocore_kinesis import KinesisClient

pytestmark = pytest.mark.localstack


def _publisher(client: "KinesisClient", name: str) -> KinesisEventPublisher:
    return KinesisEventPublisher(
        client,
        stream_name=name,
        max_buffer=100,
        batch_size=50,
        flush_interval_seconds=0.1,
        max_attempts=3,
        shutdown_timeout_seconds=5,
    )


async def test_published_events_arrive_in_parquet(
    kinesis_stream: tuple["KinesisClient", str], tmp_path: Path
) -> None:
    client, name = kinesis_stream
    publisher = _publisher(client, name)
    publisher.start()
    events = [make_event() for _ in range(3)]

    for event in events:
        publisher.publish(event)
    await publisher.close()
    assert publisher.stats.published == 3

    consumer = await consume(client, name, tmp_path, records=3)

    stored = stored_events(tmp_path)
    assert sorted(stored["event_id"].to_list()) == sorted(str(e.event_id) for e in events)
    assert consumer.stats.invalid_records == 0
    assert stored["date"].cast(pl.String).unique().to_list() == ["2026-11-12"]


async def test_a_republished_event_is_stored_once(
    kinesis_stream: tuple["KinesisClient", str], tmp_path: Path
) -> None:
    """At-least-once delivery: the same event reaching the stream twice."""
    client, name = kinesis_stream
    publisher = _publisher(client, name)
    event = make_event()

    publisher.publish(event)
    publisher.publish(event)
    await publisher.close()

    consumer = await consume(client, name, tmp_path, records=2)

    assert stored_events(tmp_path).height == 1
    assert consumer.stats.duplicates == 1


async def test_a_restarted_consumer_does_not_reread(
    kinesis_stream: tuple["KinesisClient", str], tmp_path: Path
) -> None:
    client, name = kinesis_stream
    publisher = _publisher(client, name)
    publisher.publish(make_event())
    await publisher.close()
    await consume(client, name, tmp_path, records=1)

    second = _publisher(client, name)
    second.publish(make_event())
    await second.close()
    restarted = await consume(client, name, tmp_path, records=1)

    assert restarted.stats.records_read == 1
    assert stored_events(tmp_path).height == 2
