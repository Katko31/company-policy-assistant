"""The whole event path against a real Kinesis (LocalStack).

producer -> stream -> consumer -> Parquet, using the same classes the API and
the consumer process use. The fakes in the unit tests can only check what the
fakes were told the API does; this checks what LocalStack actually does with
our requests -- record encoding, partition keys, iterator types, sequence
numbers.

Each test creates its own throwaway stream and deletes it afterwards, so it
neither reads events published by manual experimentation nor leaves its own
events in the stream the consumer process reads.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING

import polars as pl
import pytest
import pytest_asyncio

from app.core.config import Settings
from app.integrations.streaming.kinesis_client import kinesis_client
from app.integrations.streaming.kinesis_producer import KinesisEventPublisher
from consumer.checkpoint import CheckpointStore
from consumer.kinesis_consumer import KinesisConsumer
from consumer.parquet_writer import ParquetEventWriter
from tests.conftest import localstack_port_is_open, localstack_url, skip_or_fail_without_localstack
from tests.fixtures.events import make_event

if TYPE_CHECKING:
    from types_aiobotocore_kinesis import KinesisClient

pytestmark = pytest.mark.localstack


def _settings() -> Settings:
    # Only the endpoint is pinned to LocalStack; credentials and region come
    # from the environment exactly as the application reads them.
    return Settings(kinesis_endpoint_url=localstack_url())


@pytest_asyncio.fixture
async def stream(request: pytest.FixtureRequest) -> AsyncIterator[tuple["KinesisClient", str]]:
    if not localstack_port_is_open():
        skip_or_fail_without_localstack(request.config, "LocalStack is not running; 'make up'")

    name = f"test-events-{uuid.uuid4().hex[:8]}"
    async with kinesis_client(_settings()) as client:
        await client.create_stream(StreamName=name, ShardCount=1)
        waiter = client.get_waiter("stream_exists")
        await waiter.wait(StreamName=name, WaiterConfig={"Delay": 1, "MaxAttempts": 30})
        try:
            yield client, name
        finally:
            await client.delete_stream(StreamName=name, EnforceConsumerDeletion=True)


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


async def _consume(client: "KinesisClient", name: str, root: Path) -> KinesisConsumer:
    consumer = KinesisConsumer(
        client,
        stream_name=name,
        writer=ParquetEventWriter(root / "events"),
        checkpoints=CheckpointStore(root / "checkpoints.json"),
        batch_size=100,
        poll_interval_seconds=0.2,
        flush_interval_seconds=0.5,
        flush_max_events=1000,
    )
    stop = asyncio.Event()
    task = asyncio.create_task(consumer.run(stop))
    await asyncio.sleep(2)
    stop.set()
    await task
    return consumer


def _stored(root: Path) -> pl.DataFrame:
    return pl.scan_parquet(root / "events" / "**" / "*.parquet", hive_partitioning=True).collect()


async def test_published_events_arrive_in_parquet(
    stream: tuple["KinesisClient", str], tmp_path: Path
) -> None:
    client, name = stream
    publisher = _publisher(client, name)
    publisher.start()
    events = [make_event() for _ in range(3)]

    for event in events:
        publisher.publish(event)
    await publisher.close()
    assert publisher.stats.published == 3

    consumer = await _consume(client, name, tmp_path)

    stored = _stored(tmp_path)
    assert sorted(stored["event_id"].to_list()) == sorted(str(e.event_id) for e in events)
    assert consumer.stats.invalid_records == 0
    assert stored["date"].cast(pl.String).unique().to_list() == ["2026-11-12"]


async def test_a_republished_event_is_stored_once(
    stream: tuple["KinesisClient", str], tmp_path: Path
) -> None:
    """At-least-once delivery: the same event reaching the stream twice."""
    client, name = stream
    publisher = _publisher(client, name)
    event = make_event()

    publisher.publish(event)
    publisher.publish(event)
    await publisher.close()

    consumer = await _consume(client, name, tmp_path)

    assert _stored(tmp_path).height == 1
    assert consumer.stats.duplicates == 1


async def test_a_restarted_consumer_does_not_reread(
    stream: tuple["KinesisClient", str], tmp_path: Path
) -> None:
    client, name = stream
    publisher = _publisher(client, name)
    publisher.publish(make_event())
    await publisher.close()
    await _consume(client, name, tmp_path)

    second = _publisher(client, name)
    second.publish(make_event())
    await second.close()
    restarted = await _consume(client, name, tmp_path)

    assert restarted.stats.records_read == 1
    assert _stored(tmp_path).height == 2
