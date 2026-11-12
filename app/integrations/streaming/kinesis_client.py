"""Construction of the Kinesis client, shared by the producer and the consumer.

One place builds it, so the two processes cannot disagree on timeouts, retry
mode or how credentials are chosen -- the same reason both OpenAI adapters go
through `openai_common`.
"""

from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any

import aioboto3
from aiobotocore.config import AioConfig

from app.core.config import Settings

if TYPE_CHECKING:
    from types_aiobotocore_kinesis import KinesisClient


def kinesis_client(settings: Settings) -> AbstractAsyncContextManager["KinesisClient"]:
    """Return a context manager yielding a configured Kinesis client.

    The client owns an HTTP connection pool, so it is opened once per process
    (in `lifespan`, or at consumer start) and closed on shutdown.
    """
    config = AioConfig(
        connect_timeout=settings.kinesis_connect_timeout_seconds,
        read_timeout=settings.kinesis_read_timeout_seconds,
        # One attempt per call: the producer and consumer run their own retry
        # loops, and SDK retries inside them would multiply the attempts and
        # hide them from our counters. Same decision as the OpenAI clients.
        retries={"max_attempts": 1, "mode": "standard"},
    )

    kwargs: dict[str, Any] = {"region_name": settings.aws_region, "config": config}
    if settings.kinesis_endpoint_url:
        kwargs["endpoint_url"] = settings.kinesis_endpoint_url

    key_id = settings.aws_access_key_id.get_secret_value()
    secret = settings.aws_secret_access_key.get_secret_value()
    # Explicit keys only when both are configured. Otherwise the standard chain
    # applies, which on real infrastructure means an instance or task role --
    # better than any key in a file.
    if key_id and secret:
        kwargs["aws_access_key_id"] = key_id
        kwargs["aws_secret_access_key"] = secret

    client: AbstractAsyncContextManager[KinesisClient] = aioboto3.Session().client(
        "kinesis", **kwargs
    )
    return client
