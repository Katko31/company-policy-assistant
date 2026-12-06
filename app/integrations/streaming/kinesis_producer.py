"""Kinesis producer: buffered, batched, and unable to fail a request.

`publish` puts the event in a bounded in-memory queue and returns. A background
task drains the queue into `PutRecords` calls. The request path therefore never
waits on Kinesis and never sees its errors, which is the specification's rule
("publishing must not make a successful chat request fail") made structural
rather than a matter of remembering a try/except at every call site.

Why not simply `await put_record` inside the request:
  - a slow stream would add its latency to every answer;
  - one call per event wastes the per-shard request budget (PutRecords takes up
    to 500 records in one call);
  - a stream outage would have every request pay the full timeout.

What the buffer costs, accepted deliberately:
  - events still in memory are lost if the process is killed. `close` drains on
    a normal shutdown, and losses are counted, so the gap is visible;
  - the buffer is bounded, so a long outage drops events instead of growing
    memory until the API itself dies. Dropping is counted and logged.

Failure handling has two levels, because `PutRecords` fails in two ways:
  - the whole call raises (network, throttling of the call, bad credentials);
  - the call succeeds but some records carry an `ErrorCode`
    (`ProvisionedThroughputExceededException` per shard). This is the easy one
    to miss: HTTP 200 and `FailedRecordCount > 0`. Only the failed records are
    retried, so a hot shard does not resend what was already accepted.

The SDK's own retries are switched off in the factory, as they are for OpenAI:
retrying inside a retry multiplies attempts and hides who decided what.

Delivery is at least once. A batch interrupted by shutdown after Kinesis
accepted it but before the response arrived is sent again; the consumer
deduplicates on `event_id`, which is why every event carries one.
"""

import asyncio
import random
from typing import TYPE_CHECKING

from opentelemetry.trace import Status, StatusCode, get_current_span

from app.core.logging import get_logger
from app.core.tracing import root_span, span
from app.integrations.streaming.base import PublisherStats
from app.schemas.events import BaseEvent

if TYPE_CHECKING:
    from types_aiobotocore_kinesis import KinesisClient
    from types_aiobotocore_kinesis.type_defs import PutRecordsRequestEntryTypeDef

logger = get_logger(__name__)

# Hard limit of the PutRecords API.
MAX_RECORDS_PER_CALL = 500


class KinesisEventPublisher:
    """Publishes events to one Kinesis stream from a background task."""

    def __init__(
        self,
        client: "KinesisClient",
        *,
        stream_name: str,
        max_buffer: int,
        batch_size: int,
        flush_interval_seconds: float,
        max_attempts: int,
        shutdown_timeout_seconds: float,
        retry_backoff_seconds: float = 0.2,
    ) -> None:
        if not 1 <= batch_size <= MAX_RECORDS_PER_CALL:
            raise ValueError(f"batch_size must be between 1 and {MAX_RECORDS_PER_CALL}")
        self._client = client
        self._stream_name = stream_name
        self._queue: asyncio.Queue[BaseEvent] = asyncio.Queue(maxsize=max_buffer)
        self._batch_size = batch_size
        self._flush_interval = flush_interval_seconds
        self._max_attempts = max_attempts
        self._shutdown_timeout = shutdown_timeout_seconds
        self._backoff = retry_backoff_seconds
        self._stats = PublisherStats()
        self._task: asyncio.Task[None] | None = None
        # The batch being collected or sent right now. Kept on the instance so
        # `close` can still send it if the task is cancelled at any await,
        # instead of losing it silently.
        self._in_flight: list[BaseEvent] = []

    @property
    def stats(self) -> PublisherStats:
        return self._stats

    def start(self) -> None:
        """Start the background sender. Must be called inside the event loop."""
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="kinesis-event-publisher")

    def publish(self, event: BaseEvent) -> None:
        """Buffer an event; never blocks and never raises."""
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self._stats.dropped += 1
            logger.warning(
                "Event buffer full; dropping event",
                extra={"event_id": str(event.event_id), "events_dropped": self._stats.dropped},
            )
            return
        self._stats.accepted += 1

    async def ping(self) -> bool:
        """Whether the stream exists and accepts writes."""
        try:
            summary = await self._client.describe_stream_summary(StreamName=self._stream_name)
        except Exception as exc:
            logger.warning("Event stream is unreachable", extra={"error_type": type(exc).__name__})
            return False
        status = summary["StreamDescriptionSummary"]["StreamStatus"]
        # UPDATING still accepts writes (for example during a reshard).
        return status in ("ACTIVE", "UPDATING")

    async def close(self) -> None:
        """Stop the sender and flush what is buffered, within a time limit."""
        if self._task is not None:
            self._task.cancel()
            # The task swallows nothing but cancellation, so waiting is safe.
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

        remaining = list(self._in_flight)
        self._in_flight = []
        while not self._queue.empty():
            remaining.append(self._queue.get_nowait())
        if not remaining:
            return

        # Bounded: a stream that is down at shutdown must not hold the process
        # open, or a deployment waits on analytics before it can restart.
        batch: list[BaseEvent] = []
        try:
            async with asyncio.timeout(self._shutdown_timeout):
                while remaining:
                    batch, remaining = remaining[: self._batch_size], remaining[self._batch_size :]
                    await self._send(batch)
                    batch = []
        except TimeoutError:
            # An upper bound: part of the interrupted batch may have been
            # accepted already. Over-reporting a loss is the safer error.
            lost = len(batch) + len(remaining)
            self._stats.dropped += lost
            logger.error(
                "Event flush timed out on shutdown; events lost",
                extra={"events_dropped": lost},
            )

    async def _run(self) -> None:
        """Drain the buffer for as long as the application runs."""
        while True:
            await self._collect_batch()
            batch = self._in_flight
            try:
                await self._send(batch)
            except Exception as exc:
                # `_send` handles every expected failure itself. Anything that
                # still escapes is a bug -- but letting it end this task would
                # stop all publishing for the rest of the process, silently.
                self._stats.dropped += len(batch)
                logger.exception(
                    "Unexpected error in the event publisher; batch dropped",
                    extra={"events_dropped": len(batch)},
                    exc_info=exc,
                )
            self._in_flight = []

    async def _collect_batch(self) -> None:
        """Wait for one event, then collect more until full or the interval ends.

        The wait adds delivery delay, never request latency: the request has
        long since returned. It is what lets a busy API send hundreds of events
        per call instead of one.

        Events go straight into `_in_flight`, never into a local list. While
        collecting, the sender holds events that are no longer in the queue --
        for up to the flush interval, which is the normal state of an idle
        sender. Cancellation by `close` arrives at one of the awaits below; a
        local list would die with the task, and those events would vanish
        without reaching either `published` or `dropped`.
        """
        self._in_flight = [await self._queue.get()]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._flush_interval
        while len(self._in_flight) < self._batch_size:
            # Take whatever is already waiting without yielding first.
            if not self._queue.empty():
                self._in_flight.append(self._queue.get_nowait())
                continue
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                self._in_flight.append(await asyncio.wait_for(self._queue.get(), remaining))
            except TimeoutError:
                break

    async def _send(self, batch: list[BaseEvent]) -> None:
        """Send a batch, retrying only the records that were refused.

        Traced as a trace of its own: the batch mixes events from many
        requests and is sent long after they returned, so it belongs to none
        of them.
        """
        with root_span("kinesis.put_records", {"messaging.batch.message_count": len(batch)}):
            await self._send_with_retries(batch)

    async def _send_with_retries(self, batch: list[BaseEvent]) -> None:
        pending = batch
        for attempt in range(1, self._max_attempts + 1):
            records: list[PutRecordsRequestEntryTypeDef] = [
                {"Data": event.model_dump_json().encode(), "PartitionKey": event.partition_key()}
                for event in pending
            ]
            error_code: str
            with span(
                "kinesis.attempt", {"retry.attempt": attempt, "kinesis.records": len(records)}
            ) as current:
                try:
                    response = await self._client.put_records(
                        StreamName=self._stream_name, Records=records
                    )
                except Exception as exc:
                    failed = pending
                    error_code = type(exc).__name__
                else:
                    # Results come back in request order, one per record.
                    failed = [
                        event
                        for event, result in zip(pending, response["Records"], strict=True)
                        if "ErrorCode" in result
                    ]
                    self._stats.published += len(pending) - len(failed)
                    error_code = next(
                        (r.get("ErrorCode", "") for r in response["Records"] if "ErrorCode" in r),
                        "",
                    )
                current.set_attribute("kinesis.records_failed", len(failed))
                if failed:
                    current.set_attribute("error.type", error_code)

            if not failed:
                return

            self._stats.failed_attempts += len(failed)
            logger.warning(
                "Event publishing attempt failed",
                extra={
                    "events_failed": len(failed),
                    "attempt": attempt,
                    "max_attempts": self._max_attempts,
                    "error_type": error_code,
                },
            )
            pending = failed
            if attempt < self._max_attempts:
                # Exponential with full jitter: refusals are usually throughput
                # limits on a shard, and synchronised retries recreate them.
                await asyncio.sleep(random.uniform(0, self._backoff * 2**attempt))  # noqa: S311

        self._stats.dropped += len(pending)
        trace_span = get_current_span()
        trace_span.set_attribute("kinesis.records_dropped", len(pending))
        trace_span.set_status(Status(StatusCode.ERROR, "events_dropped"))
        logger.error(
            "Events dropped after exhausting attempts",
            extra={"events_dropped": len(pending), "max_attempts": self._max_attempts},
        )
