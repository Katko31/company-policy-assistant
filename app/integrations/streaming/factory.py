"""Selects the event publisher from configuration.

Part of the composition root, alongside the LLM and embedding factories: the
only place that knows which implementation is configured.
"""

from contextlib import AsyncExitStack

from app.core.config import EventPublisherKind, Settings
from app.integrations.streaming.base import EventPublisher
from app.integrations.streaming.kinesis_client import kinesis_client
from app.integrations.streaming.kinesis_producer import KinesisEventPublisher
from app.integrations.streaming.null_publisher import NullEventPublisher


async def create_event_publisher(settings: Settings, stack: AsyncExitStack) -> EventPublisher:
    """Build the configured publisher and register its shutdown on `stack`.

    Nothing here contacts the stream. Like the database, an unavailable stream
    must not stop the API from starting: answers do not depend on it, and
    /health reports its state.
    """
    if settings.event_publisher is EventPublisherKind.NONE:
        return NullEventPublisher()

    client = await stack.enter_async_context(kinesis_client(settings))
    publisher = KinesisEventPublisher(
        client,
        stream_name=settings.kinesis_stream_name,
        max_buffer=settings.event_buffer_size,
        batch_size=settings.event_batch_size,
        flush_interval_seconds=settings.event_flush_interval_seconds,
        max_attempts=settings.event_max_attempts,
        shutdown_timeout_seconds=settings.event_shutdown_timeout_seconds,
    )
    publisher.start()
    # Registered after the client, so it runs first on exit (LIFO): buffered
    # events are flushed while the client is still open.
    stack.push_async_callback(publisher.close)
    return publisher
