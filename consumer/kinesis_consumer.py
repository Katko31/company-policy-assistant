"""Polls Kinesis and hands validated events to the Parquet writer.

A deliberately small stand-in for the Kinesis Client Library: one process, one
task, every shard of the stream polled in turn. What it keeps from the KCL is
the part that decides correctness:

- **Checkpoint after write.** The position advances only once the events it
  covers are on disk (see `checkpoint.py`), so a crash replays instead of
  losing. The writer deduplicates the replay.
- **Poison records are skipped, not retried.** A record that fails validation
  will fail it again on every read; stopping on it would block the shard for
  ever behind one bad event. It is counted, logged by sequence number (never by
  content), and the checkpoint moves past it.
- **Back-pressure on write failure.** If Parquet cannot be written (disk full,
  permissions), polling pauses rather than buffering without bound. Nothing is
  checkpointed, so nothing is lost.

What it leaves out, knowingly:

- shards are listed once at start. After a reshard the child shards are picked
  up on the next restart, which also resumes the parent from its checkpoint;
- one consumer process per stream. Two would each read everything -- harmless
  thanks to deduplication, but double the cost. Coordinating several is what
  the KCL's lease table is for.
"""

import asyncio
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from botocore.exceptions import ClientError
from pydantic import ValidationError

from app.core.logging import get_logger
from app.schemas.events import RagRequestEvent
from consumer.checkpoint import CheckpointStore
from consumer.parquet_writer import ParquetEventWriter

if TYPE_CHECKING:
    from types_aiobotocore_kinesis import KinesisClient
    from types_aiobotocore_kinesis.literals import ShardIteratorTypeType

logger = get_logger(__name__)

# Pause after a failed Parquet write before trying again.
_WRITE_RETRY_SECONDS = 5.0


@dataclass(slots=True)
class ConsumerStats:
    """Running totals; exported as metrics in step 8."""

    records_read: int = 0
    events_written: int = 0
    duplicates: int = 0
    invalid_records: int = 0
    write_errors: int = 0
    flushes: int = 0


class KinesisConsumer:
    """Reads one stream into a Parquet dataset."""

    def __init__(
        self,
        client: "KinesisClient",
        *,
        stream_name: str,
        writer: ParquetEventWriter,
        checkpoints: CheckpointStore,
        batch_size: int,
        poll_interval_seconds: float,
        flush_interval_seconds: float,
        flush_max_events: int,
    ) -> None:
        self._client = client
        self._stream_name = stream_name
        self._writer = writer
        self._checkpoints = checkpoints
        self._batch_size = batch_size
        self._poll_interval = poll_interval_seconds
        self._flush_interval = flush_interval_seconds
        self._flush_max = flush_max_events

        self.stats = ConsumerStats()
        self._iterators: dict[str, str] = {}
        self._buffer: list[RagRequestEvent] = []
        # Positions read but not yet stored; saved only after a flush succeeds.
        self._unsaved: dict[str, str] = {}
        self._last_flush = time.monotonic()

    async def run(self, stop: asyncio.Event) -> None:
        """Consume until `stop` is set, then flush what is buffered."""
        await self._open_shards()
        try:
            while not stop.is_set():
                if len(self._buffer) >= self._flush_max and not await self._flush():
                    # Back-pressure: keep what we have, read nothing more.
                    await _wait(stop, _WRITE_RETRY_SECONDS)
                    continue

                received = await self.poll_once()

                if len(self._buffer) >= self._flush_max or (
                    self._buffer and time.monotonic() - self._last_flush >= self._flush_interval
                ):
                    await self._flush()

                if not self._iterators:
                    logger.warning("All shards are closed; restart to pick up child shards")
                    break
                if received == 0:
                    await _wait(stop, self._poll_interval)
        finally:
            if self._buffer:
                await self._flush()

    async def poll_once(self) -> int:
        """Read one batch from every open shard; return how many records arrived."""
        received = 0
        for shard_id, iterator in list(self._iterators.items()):
            try:
                response = await self._client.get_records(
                    ShardIterator=iterator, Limit=self._batch_size
                )
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                if code == "ExpiredIteratorException":
                    # Iterators live five minutes. Resume from the last record
                    # read -- not the last saved -- so the buffer is not re-read.
                    self._iterators[shard_id] = await self._iterator_for(shard_id)
                    continue
                if code in ("ProvisionedThroughputExceededException", "LimitExceededException"):
                    logger.warning("Kinesis read throttled", extra={"shard_id": shard_id})
                    continue
                raise

            for record in response["Records"]:
                received += 1
                self.stats.records_read += 1
                self._accept(shard_id, record["SequenceNumber"], record["Data"])

            # The stubs declare this key always present, but the API omits it
            # for a closed shard. Trusting the stubs would make the branch
            # below "unreachable" -- and the consumer spin on a dead iterator.
            next_iterator = cast("str | None", response.get("NextShardIterator"))
            if next_iterator is None:
                # The shard was closed by a reshard and has been read to its end.
                logger.info("Shard closed", extra={"shard_id": shard_id})
                del self._iterators[shard_id]
            else:
                self._iterators[shard_id] = next_iterator
        return received

    def _accept(self, shard_id: str, sequence_number: str, data: bytes) -> None:
        self._unsaved[shard_id] = sequence_number
        try:
            event = RagRequestEvent.model_validate_json(data)
        except ValidationError as exc:
            self.stats.invalid_records += 1
            # The sequence number locates the record; the content stays out of
            # the log, which is no place for arbitrary stream data.
            logger.warning(
                "Skipping invalid event",
                extra={
                    "shard_id": shard_id,
                    "sequence_number": sequence_number,
                    "validation_errors": exc.error_count(),
                },
            )
            return
        self._buffer.append(event)

    async def _flush(self) -> bool:
        """Write the buffer, then checkpoint. Return whether it succeeded."""
        self._last_flush = time.monotonic()
        try:
            # Polars and file IO are blocking; keep them off the event loop.
            result = await asyncio.to_thread(self._writer.write, self._buffer)
        except Exception as exc:
            self.stats.write_errors += 1
            logger.exception(
                "Failed to write events to Parquet; will retry without checkpointing",
                extra={"buffered_events": len(self._buffer)},
                exc_info=exc,
            )
            return False

        self._checkpoints.save(self._unsaved)
        self.stats.flushes += 1
        self.stats.events_written += result.written
        self.stats.duplicates += result.duplicates
        logger.info(
            "Events written",
            extra={
                "events_written": result.written,
                "events_duplicate": result.duplicates,
                "parquet_files": len(result.files),
            },
        )
        self._buffer = []
        self._unsaved = {}
        return True

    async def _open_shards(self) -> None:
        summary = (await self._client.describe_stream_summary(StreamName=self._stream_name))[
            "StreamDescriptionSummary"
        ]
        self._checkpoints.bind(
            f"{summary['StreamARN']}@{summary['StreamCreationTimestamp'].isoformat()}"
        )
        shards = await self._client.list_shards(StreamName=self._stream_name)
        for shard in shards["Shards"]:
            shard_id = shard["ShardId"]
            self._iterators[shard_id] = await self._iterator_for(shard_id)
        logger.info(
            "Consumer started",
            extra={"stream": self._stream_name, "shards": len(self._iterators)},
        )

    async def _iterator_for(self, shard_id: str) -> str:
        position = self._unsaved.get(shard_id) or self._checkpoints.get(shard_id)
        iterator_type: ShardIteratorTypeType
        if position is None:
            # Never read: start at the oldest retained record, not the newest.
            # LATEST would silently skip everything published while the
            # consumer was not yet running.
            iterator_type = "TRIM_HORIZON"
            response = await self._client.get_shard_iterator(
                StreamName=self._stream_name, ShardId=shard_id, ShardIteratorType=iterator_type
            )
        else:
            iterator_type = "AFTER_SEQUENCE_NUMBER"
            response = await self._client.get_shard_iterator(
                StreamName=self._stream_name,
                ShardId=shard_id,
                ShardIteratorType=iterator_type,
                StartingSequenceNumber=position,
            )
        return response["ShardIterator"]


async def _wait(stop: asyncio.Event, seconds: float) -> None:
    """Sleep, but wake immediately when asked to stop."""
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        pass
