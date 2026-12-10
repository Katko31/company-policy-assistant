"""Helpers for tests that run against LocalStack's Kinesis.

Every test gets its own throwaway stream (the `kinesis_stream` fixture in
`tests/integration/conftest.py`), so none reads events published by manual
experimentation or leaves its own in the stream the consumer process reads.
"""

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

import polars as pl
import pytest

from app.core.config import Settings
from consumer.checkpoint import CheckpointStore
from consumer.kinesis_consumer import KinesisConsumer
from consumer.parquet_writer import ParquetEventWriter
from tests.conftest import localstack_url

if TYPE_CHECKING:
    from types_aiobotocore_kinesis import KinesisClient

# GetRecords allows five calls per second per shard.
_GET_RECORDS_PAUSE_SECONDS = 0.2
_COUNT_RECORDS_TIMEOUT_SECONDS = 30.0


def localstack_settings() -> Settings:
    """Settings pointing Kinesis at LocalStack.

    Only the endpoint is pinned; credentials and region come from the
    environment exactly as the application reads them.
    """
    return Settings(kinesis_endpoint_url=localstack_url())


async def consume(
    client: "KinesisClient",
    name: str,
    root: Path,
    *,
    records: int,
    timeout_seconds: float = 30.0,
) -> KinesisConsumer:
    """Run the real consumer into `root` until it has read `records` records.

    Waits for the records rather than for a fixed time: LocalStack can take
    seconds to open a shard, and a consumer stopped before its first read
    writes nothing. Stopping flushes the buffer, so everything read is on disk
    when this returns. Fails, rather than returning short, on timeout.
    """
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

    async def enough_read() -> None:
        # Polling: the consumer exposes counters, not an event to wait on.
        while consumer.stats.records_read < records and not task.done():  # noqa: ASYNC110
            await asyncio.sleep(0.02)

    # wait_for cancels at the deadline itself. A loop that checked the clock
    # only between sleeps let a record read during the last sleep, after the
    # deadline, count as on time.
    timed_out = False
    try:
        await asyncio.wait_for(enough_read(), timeout_seconds)
    except TimeoutError:
        timed_out = True
    # Taken before stopping: the consumer may still read while it shuts down.
    read_in_time = consumer.stats.records_read
    stop.set()
    await task
    if timed_out or read_in_time < records:
        pytest.fail(f"consumer read {read_in_time} of {records} records within {timeout_seconds} s")
    return consumer


async def records_in_stream(client: "KinesisClient", name: str) -> int:
    """Count every record in the stream's single shard, from the beginning.

    Read straight from Kinesis, before the consumer deduplicates by event_id:
    a request that published its event twice leaves one row in Parquet but two
    records here. Reads until a call returns nothing and reports the shard
    caught up. Bounded: pauses between calls (GetRecords allows five per
    second per shard) and fails after a fixed timeout instead of spinning
    until the CI job times out on a shard that keeps reporting lag.
    """
    shards = await client.list_shards(StreamName=name)
    assert len(shards["Shards"]) == 1, "helper assumes a single-shard test stream"
    iterator = (
        await client.get_shard_iterator(
            StreamName=name,
            ShardId=shards["Shards"][0]["ShardId"],
            ShardIteratorType="TRIM_HORIZON",
        )
    )["ShardIterator"]
    count = 0
    try:
        async with asyncio.timeout(_COUNT_RECORDS_TIMEOUT_SECONDS):
            while iterator:
                page = await client.get_records(ShardIterator=iterator, Limit=1000)
                count += len(page["Records"])
                if not page["Records"] and page.get("MillisBehindLatest", 0) == 0:
                    break
                iterator = page.get("NextShardIterator", "")
                await asyncio.sleep(_GET_RECORDS_PAUSE_SECONDS)
    except TimeoutError:
        pytest.fail(
            f"stream {name} not caught up within {_COUNT_RECORDS_TIMEOUT_SECONDS} s;"
            f" counted {count} records"
        )
    return count


def stored_events(root: Path) -> pl.DataFrame:
    """Everything `consume` wrote under `root`."""
    return pl.scan_parquet(root / "events" / "**" / "*.parquet", hive_partitioning=True).collect()
