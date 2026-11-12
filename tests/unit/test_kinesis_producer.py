"""The buffered Kinesis producer, against a scripted fake client.

The fake models the two ways PutRecords fails: the whole call raising, and a
successful call reporting per-record errors. The second is the one easy to
miss, so it gets the most attention here.
"""

import asyncio
import inspect
import json
from collections.abc import Callable
from typing import Any

from app.integrations.streaming.kinesis_producer import KinesisEventPublisher
from tests.fixtures.events import make_event

Script = Callable[[list[dict[str, Any]]], dict[str, Any]]


def _accept_all(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "FailedRecordCount": 0,
        "Records": [{"SequenceNumber": str(i), "ShardId": "shardId-0"} for i in records],
    }


class FakeKinesis:
    """Records PutRecords calls and answers from a script, one entry per call."""

    def __init__(self, *responses: Script | Exception) -> None:
        self._responses = list(responses)
        self.calls: list[list[dict[str, Any]]] = []
        self.hang = False

    async def put_records(self, *, StreamName: str, Records: list[dict[str, Any]]) -> Any:
        self.calls.append(Records)
        if self.hang:
            await asyncio.sleep(3600)
        response = self._responses.pop(0) if self._responses else _accept_all
        if isinstance(response, Exception):
            raise response
        return response(Records)

    async def describe_stream_summary(self, *, StreamName: str) -> Any:
        return {"StreamDescriptionSummary": {"StreamStatus": "ACTIVE"}}

    def sent_ids(self) -> list[str]:
        return [json.loads(r["Data"])["event_id"] for call in self.calls for r in call]


def _fail_first(n: int, code: str = "ProvisionedThroughputExceededException") -> Script:
    """Accept the call but refuse the first `n` records."""

    def script(records: list[dict[str, Any]]) -> dict[str, Any]:
        results: list[dict[str, Any]] = [
            {"ErrorCode": code, "ErrorMessage": "slow down"} if i < n else {"SequenceNumber": "1"}
            for i in range(len(records))
        ]
        return {"FailedRecordCount": min(n, len(records)), "Records": results}

    return script


def _publisher(client: FakeKinesis, **overrides: Any) -> KinesisEventPublisher:
    options: dict[str, Any] = {
        "stream_name": "test-stream",
        "max_buffer": 100,
        "batch_size": 50,
        "flush_interval_seconds": 0.05,
        "max_attempts": 3,
        "shutdown_timeout_seconds": 1.0,
        # Backoff is real sleep; the retry logic is what is under test here.
        "retry_backoff_seconds": 0.0,
    }
    options.update(overrides)
    return KinesisEventPublisher(client, **options)  # type: ignore[arg-type]


async def test_publish_returns_without_waiting_for_the_stream() -> None:
    client = FakeKinesis()
    client.hang = True
    publisher = _publisher(client)
    publisher.start()

    # Synchronous by construction: there is nothing a request could await, so
    # a hung stream cannot add latency to it.
    assert not inspect.iscoroutinefunction(KinesisEventPublisher.publish)
    for _ in range(10):
        publisher.publish(make_event())
    await asyncio.sleep(0.2)  # past the flush interval: the sender is now hung

    assert publisher.stats.accepted == 10
    assert len(client.calls) == 1
    await publisher.close()


async def test_events_are_sent_in_batches() -> None:
    client = FakeKinesis()
    publisher = _publisher(client)
    publisher.start()

    events = [make_event() for _ in range(5)]
    for event in events:
        publisher.publish(event)
    await asyncio.sleep(0.2)
    await publisher.close()

    assert len(client.calls) == 1
    assert client.sent_ids() == [str(e.event_id) for e in events]
    assert publisher.stats.published == 5


async def test_records_carry_the_partition_key() -> None:
    client = FakeKinesis()
    publisher = _publisher(client)
    event = make_event()

    publisher.publish(event)
    await publisher.close()

    assert client.calls[0][0]["PartitionKey"] == str(event.conversation_id)


async def test_only_refused_records_are_retried() -> None:
    """HTTP 200 with FailedRecordCount > 0 -- resending the whole batch would
    duplicate what the stream already accepted."""
    client = FakeKinesis(_fail_first(2))
    publisher = _publisher(client)
    events = [make_event() for _ in range(5)]

    for event in events:
        publisher.publish(event)
    await publisher.close()

    assert [len(call) for call in client.calls] == [5, 2]
    retried = [json.loads(r["Data"])["event_id"] for r in client.calls[1]]
    assert retried == [str(events[0].event_id), str(events[1].event_id)]
    assert publisher.stats.published == 5
    assert publisher.stats.failed_attempts == 2
    assert publisher.stats.dropped == 0


async def test_records_refused_on_every_attempt_are_dropped_and_counted() -> None:
    client = FakeKinesis(_fail_first(1), _fail_first(1), _fail_first(1))
    publisher = _publisher(client, max_attempts=3)

    publisher.publish(make_event())
    publisher.publish(make_event())
    await publisher.close()

    assert len(client.calls) == 3
    assert publisher.stats.published == 1
    assert publisher.stats.dropped == 1


async def test_a_failing_call_is_retried_then_counted() -> None:
    client = FakeKinesis(ConnectionError("down"), ConnectionError("down"), ConnectionError("down"))
    publisher = _publisher(client, max_attempts=3)

    publisher.publish(make_event())
    await publisher.close()

    assert len(client.calls) == 3
    assert publisher.stats.dropped == 1
    assert publisher.stats.published == 0


async def test_a_full_buffer_drops_instead_of_blocking() -> None:
    client = FakeKinesis()
    publisher = _publisher(client, max_buffer=2)  # not started: nothing drains

    for _ in range(5):
        publisher.publish(make_event())

    assert publisher.stats.accepted == 2
    assert publisher.stats.dropped == 3
    await publisher.close()


async def test_close_flushes_what_is_buffered() -> None:
    client = FakeKinesis()
    publisher = _publisher(client, flush_interval_seconds=60)
    publisher.start()

    for _ in range(3):
        publisher.publish(make_event())
    await publisher.close()

    assert publisher.stats.published == 3


async def test_close_gives_up_on_a_hung_stream_within_its_limit() -> None:
    """A stream that is down at shutdown must not hold the process open."""
    client = FakeKinesis()
    client.hang = True
    publisher = _publisher(client, shutdown_timeout_seconds=0.1)

    publisher.publish(make_event())
    async with asyncio.timeout(1):
        await publisher.close()

    assert publisher.stats.dropped == 1


async def test_sender_survives_an_unexpected_error() -> None:
    """A malformed response must cost one batch, not all future publishing."""

    def malformed(records: list[dict[str, Any]]) -> dict[str, Any]:
        return {"FailedRecordCount": 0, "Records": []}  # fewer results than records

    client = FakeKinesis(malformed)
    publisher = _publisher(client)
    publisher.start()

    publisher.publish(make_event())
    await asyncio.sleep(0.2)
    publisher.publish(make_event())
    await asyncio.sleep(0.2)
    await publisher.close()

    assert publisher.stats.dropped == 1
    assert publisher.stats.published == 1


async def test_ping_reports_an_active_stream() -> None:
    assert await _publisher(FakeKinesis()).ping() is True


async def test_ping_reports_an_unreachable_stream() -> None:
    client = FakeKinesis()

    async def broken(**kwargs: Any) -> Any:
        raise ConnectionError("down")

    client.describe_stream_summary = broken  # type: ignore[method-assign]

    assert await _publisher(client).ping() is False


async def test_close_flushes_a_batch_still_being_collected() -> None:
    """The sender takes events off the queue and then waits for companions for
    up to the flush interval. A shutdown in that window -- the normal state of
    an idle sender -- must not lose the batch it is holding."""
    client = FakeKinesis()
    publisher = _publisher(client, flush_interval_seconds=60)
    publisher.start()

    publisher.publish(make_event())
    publisher.publish(make_event())
    await asyncio.sleep(0.05)  # the sender now holds both, waiting for more
    await publisher.close()

    assert publisher.stats.published == 2
    assert publisher.stats.dropped == 0
