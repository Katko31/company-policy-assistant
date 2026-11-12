"""The events consumer: Parquet writer, checkpoints, and the polling loop.

The loop is driven by a scripted fake client, so the ordering guarantees --
checkpoint only after a successful write, poison records skipped, expired
iterators resumed -- are checked without LocalStack. The real stream is covered
in tests/integration/test_events_localstack.py.
"""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import polars as pl
import pytest
from botocore.exceptions import ClientError

from consumer.checkpoint import CheckpointStore
from consumer.kinesis_consumer import KinesisConsumer
from consumer.parquet_writer import ParquetEventWriter
from tests.fixtures.events import make_event

# --- Parquet writer ---


def _scan(root: Path) -> pl.DataFrame:
    return pl.scan_parquet(root / "**" / "*.parquet", hive_partitioning=True).collect()


def test_events_are_partitioned_by_their_own_date(tmp_path: Path) -> None:
    writer = ParquetEventWriter(tmp_path)
    late = make_event(timestamp=datetime(2026, 11, 11, 23, 59, tzinfo=UTC))
    early = make_event(timestamp=datetime(2026, 11, 12, 0, 1, tzinfo=UTC))

    writer.write([late, early])

    assert sorted(p.name for p in tmp_path.iterdir()) == ["date=2026-11-11", "date=2026-11-12"]


def test_duplicates_within_a_batch_are_written_once(tmp_path: Path) -> None:
    event = make_event()

    result = ParquetEventWriter(tmp_path).write([event, event, event])

    assert (result.written, result.duplicates) == (1, 2)
    assert _scan(tmp_path).height == 1


def test_replayed_events_are_not_written_again(tmp_path: Path) -> None:
    """A consumer restarting before its checkpoint re-reads what it stored."""
    writer = ParquetEventWriter(tmp_path)
    first, second = make_event(), make_event()
    writer.write([first])

    result = writer.write([first, second])

    assert (result.written, result.duplicates) == (1, 1)
    assert sorted(_scan(tmp_path)["event_id"].to_list()) == sorted(
        [str(first.event_id), str(second.event_id)]
    )


def test_files_with_and_without_nulls_scan_together(tmp_path: Path) -> None:
    """Inferred types would make an all-null error_code a Null column in one
    file and String in the next, and scanning both would fail."""
    writer = ParquetEventWriter(tmp_path)
    writer.write([make_event()])
    writer.write([make_event(error_code="llm_timeout", conversation_id=None)])

    frame = _scan(tmp_path)

    assert frame.height == 2
    assert frame.schema["error_code"] == pl.String
    assert frame.schema["timestamp"] == pl.Datetime("us", "UTC")


def test_no_temporary_files_are_left_behind(tmp_path: Path) -> None:
    ParquetEventWriter(tmp_path).write([make_event()])

    leftovers = [p for p in tmp_path.rglob("*") if p.is_file() and p.suffix != ".parquet"]
    assert leftovers == []


# --- Checkpoints ---


def test_positions_survive_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "cp.json"
    store = CheckpointStore(path)
    store.bind("stream-a")
    store.save({"shard-0": "100"})

    reopened = CheckpointStore(path)
    reopened.bind("stream-a")

    assert reopened.get("shard-0") == "100"


def test_positions_of_a_recreated_stream_are_discarded(tmp_path: Path) -> None:
    """LocalStack recreates the stream on every start; resuming after an old
    sequence number would be rejected by the API."""
    path = tmp_path / "cp.json"
    store = CheckpointStore(path)
    store.bind("stream-a@created-monday")
    store.save({"shard-0": "100"})

    reopened = CheckpointStore(path)
    reopened.bind("stream-a@created-tuesday")

    assert reopened.get("shard-0") is None


def test_malformed_checkpoint_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "cp.json"
    path.write_text(json.dumps({"shard-0": 100}))

    with pytest.raises(ValueError, match="malformed"):
        CheckpointStore(path).bind("stream-a")


# --- Polling loop ---


def _record(sequence: int, payload: bytes) -> dict[str, Any]:
    return {"SequenceNumber": str(sequence), "Data": payload, "PartitionKey": "k"}


class FakeKinesisReader:
    """One shard whose GetRecords answers come from a script."""

    def __init__(self, *batches: list[dict[str, Any]] | Exception) -> None:
        self._batches = list(batches)
        self.iterator_requests: list[dict[str, Any]] = []

    async def describe_stream_summary(self, **kwargs: Any) -> Any:
        return {
            "StreamDescriptionSummary": {
                "StreamARN": "arn:aws:kinesis:eu-central-1:000000000000:stream/test",
                "StreamCreationTimestamp": datetime(2026, 11, 12, tzinfo=UTC),
            }
        }

    async def list_shards(self, **kwargs: Any) -> Any:
        return {"Shards": [{"ShardId": "shardId-0"}]}

    async def get_shard_iterator(self, **kwargs: Any) -> Any:
        self.iterator_requests.append(kwargs)
        return {"ShardIterator": f"it-{len(self.iterator_requests)}"}

    async def get_records(self, **kwargs: Any) -> Any:
        batch = self._batches.pop(0) if self._batches else []
        if isinstance(batch, Exception):
            raise batch
        return {"Records": batch, "NextShardIterator": "next"}


class FailingWriter(ParquetEventWriter):
    def write(self, events: list[Any]) -> Any:
        raise OSError("disk full")


def _consumer(
    client: FakeKinesisReader, tmp_path: Path, writer: ParquetEventWriter | None = None
) -> tuple[KinesisConsumer, CheckpointStore]:
    checkpoints = CheckpointStore(tmp_path / "cp.json")
    consumer = KinesisConsumer(
        client,  # type: ignore[arg-type]
        stream_name="test",
        writer=writer or ParquetEventWriter(tmp_path / "events"),
        checkpoints=checkpoints,
        batch_size=100,
        poll_interval_seconds=0.01,
        flush_interval_seconds=60,
        flush_max_events=1000,
    )
    return consumer, checkpoints


async def _run_briefly(consumer: KinesisConsumer) -> None:
    stop = asyncio.Event()
    task = asyncio.create_task(consumer.run(stop))
    await asyncio.sleep(0.1)
    stop.set()
    await task


async def test_events_reach_parquet_and_the_checkpoint_advances(tmp_path: Path) -> None:
    events = [make_event(), make_event()]
    client = FakeKinesisReader(
        [_record(i, e.model_dump_json().encode()) for i, e in enumerate(events, start=1)]
    )
    consumer, checkpoints = _consumer(client, tmp_path)

    await _run_briefly(consumer)

    assert _scan(tmp_path / "events").height == 2
    assert checkpoints.get("shardId-0") == "2"


async def test_first_start_reads_from_the_oldest_record(tmp_path: Path) -> None:
    """LATEST would skip everything published before the consumer started."""
    client = FakeKinesisReader()
    consumer, _ = _consumer(client, tmp_path)

    await _run_briefly(consumer)

    assert client.iterator_requests[0]["ShardIteratorType"] == "TRIM_HORIZON"


async def test_restart_resumes_after_the_checkpoint(tmp_path: Path) -> None:
    first = FakeKinesisReader([_record(7, make_event().model_dump_json().encode())])
    consumer, _ = _consumer(first, tmp_path)
    await _run_briefly(consumer)

    second = FakeKinesisReader()
    consumer, _ = _consumer(second, tmp_path)
    await _run_briefly(consumer)

    request = second.iterator_requests[0]
    assert request["ShardIteratorType"] == "AFTER_SEQUENCE_NUMBER"
    assert request["StartingSequenceNumber"] == "7"


async def test_invalid_record_is_skipped_without_blocking_the_shard(tmp_path: Path) -> None:
    good = make_event()
    client = FakeKinesisReader(
        [_record(1, b"not json at all"), _record(2, good.model_dump_json().encode())]
    )
    consumer, checkpoints = _consumer(client, tmp_path)

    await _run_briefly(consumer)

    assert consumer.stats.invalid_records == 1
    assert _scan(tmp_path / "events")["event_id"].to_list() == [str(good.event_id)]
    assert checkpoints.get("shardId-0") == "2"


async def test_failed_write_does_not_advance_the_checkpoint(tmp_path: Path) -> None:
    """Checkpointing first would lose these events on the next start."""
    client = FakeKinesisReader([_record(1, make_event().model_dump_json().encode())])
    consumer, checkpoints = _consumer(client, tmp_path, writer=FailingWriter(tmp_path))

    await _run_briefly(consumer)

    assert consumer.stats.write_errors >= 1
    assert checkpoints.get("shardId-0") is None
    assert not (tmp_path / "cp.json").exists()


async def test_expired_iterator_resumes_from_the_last_record_read(tmp_path: Path) -> None:
    expired = ClientError(
        {"Error": {"Code": "ExpiredIteratorException", "Message": "expired"}}, "GetRecords"
    )
    client = FakeKinesisReader([_record(5, make_event().model_dump_json().encode())], expired)
    consumer, _ = _consumer(client, tmp_path)

    await _run_briefly(consumer)

    resumed = client.iterator_requests[1]
    assert resumed["ShardIteratorType"] == "AFTER_SEQUENCE_NUMBER"
    assert resumed["StartingSequenceNumber"] == "5"


async def test_closed_shard_stops_the_consumer(tmp_path: Path) -> None:
    class ClosingReader(FakeKinesisReader):
        async def get_records(self, **kwargs: Any) -> Any:
            return {"Records": [], "NextShardIterator": None}

    consumer, _ = _consumer(ClosingReader(), tmp_path)

    async with asyncio.timeout(1):
        await consumer.run(asyncio.Event())
