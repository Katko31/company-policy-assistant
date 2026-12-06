"""Entry point: `python -m consumer` (or `make consumer`).

A separate process from the API, as the specification requires: reading the
stream and writing files has its own failure modes and its own pace, and must
not share a process or an event loop with request handling.
"""

import asyncio
import signal
import sys
from dataclasses import asdict
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import Settings, get_settings
from app.core.logging import get_logger, setup_logging
from app.core.metrics import observe_counters
from app.core.telemetry import setup_telemetry
from app.integrations.streaming.kinesis_client import kinesis_client
from consumer.checkpoint import CheckpointStore
from consumer.kinesis_consumer import KinesisConsumer
from consumer.parquet_writer import ParquetEventWriter

logger = get_logger(__name__)


async def main() -> int:
    settings = get_settings()
    setup_logging(settings)
    telemetry = setup_telemetry(settings, "policy-assistant-consumer")
    try:
        return await _run(settings, telemetry_enabled=telemetry.enabled)
    finally:
        telemetry.shutdown(settings.otel_export_timeout_seconds)


async def _run(settings: Settings, *, telemetry_enabled: bool) -> int:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    # SIGTERM is what Docker sends on `compose stop`; handling it lets the
    # consumer flush its buffer and checkpoint instead of replaying it later.
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    async with kinesis_client(settings) as client:
        consumer = KinesisConsumer(
            client,
            stream_name=settings.kinesis_stream_name,
            writer=ParquetEventWriter(Path(settings.events_data_path)),
            checkpoints=CheckpointStore(Path(settings.consumer_checkpoint_path)),
            batch_size=settings.kinesis_batch_size,
            poll_interval_seconds=settings.consumer_poll_interval_seconds,
            flush_interval_seconds=settings.consumer_flush_interval_seconds,
            flush_max_events=settings.consumer_flush_max_events,
        )
        if telemetry_enabled:
            # Lag shows up as records_read pulling ahead of events_written,
            # write_errors as files that could not be written.
            observe_counters("events.consumer", lambda: asdict(consumer.stats))
        try:
            await consumer.run(stop)
        except (ClientError, BotoCoreError) as exc:
            # Most often: LocalStack not running, or the stream not created.
            # Fail loudly with the cause rather than retry in silence.
            logger.error(
                "Cannot read the event stream; is LocalStack up ('make up')?",
                extra={"stream": settings.kinesis_stream_name, "error_type": type(exc).__name__},
            )
            return 1

    logger.info("Consumer stopped", extra={"events_written": consumer.stats.events_written})
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
