"""Event publishing interface.

Business logic hands events to this protocol and knows nothing about Kinesis,
exactly as it knows nothing about OpenAI behind `LLMClient`.

The contract is stricter than "publish an event", and the strictness is the
point: analytics are secondary to answering the question. An implementation
must therefore never raise from `publish` and never make the caller wait on the
network. A stream outage costs analytics, not answers.
"""

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from app.schemas.events import BaseEvent


@dataclass(slots=True)
class PublisherStats:
    """Running totals of what happened to published events.

    The specification asks for publishing errors to be logged *and counted*.
    These counters are the count; step 8 exports them as metrics. Until then
    they are readable by tests and by anyone attaching a debugger, which is
    already more than a log line that scrolls away.
    """

    accepted: int = 0
    """Taken into the buffer."""
    published: int = 0
    """Acknowledged by the stream."""
    failed_attempts: int = 0
    """Records the stream refused on one attempt; they may still succeed later."""
    dropped: int = 0
    """Lost for good: buffer full, attempts exhausted, or shutdown timed out."""


@runtime_checkable
class EventPublisher(Protocol):
    """Sends analytics events to the event stream."""

    @property
    def stats(self) -> PublisherStats:
        """Counters for accepted, published and lost events."""
        ...

    def publish(self, event: BaseEvent) -> None:
        """Hand an event over for delivery.

        Synchronous and non-raising by contract: it only enqueues. Delivery,
        retries and failure accounting happen elsewhere, so a slow or broken
        stream can never add latency to a request or turn it into an error.
        """
        ...

    async def ping(self) -> bool:
        """Report whether the stream is reachable, for the health check."""
        ...
