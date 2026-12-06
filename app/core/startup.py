"""Consistency checks performed before the application accepts traffic.

These exist for settings that are individually valid but contradict something
else — a class of mistake that per-field validation cannot catch, because each
value looks fine on its own.

Failing at startup is the point. The alternative is failing on the first request
that happens to exercise the contradiction, which is slower to diagnose, wastes
whatever work preceded it, and reaches the user as an opaque 500.
"""

from urllib.parse import urlsplit

from app.core.config import LLMProvider, Settings
from app.core.exceptions import ConfigurationError
from app.core.logging import get_logger
from app.db.models import EMBEDDING_DIMENSIONS as SCHEMA_EMBEDDING_DIMENSIONS

logger = get_logger(__name__)


def verify_embedding_dimensions(settings: Settings) -> None:
    """Ensure the configured vector width matches the database column.

    The column is `Vector(1536)`: a fixed width, set by a migration. Settings
    presents `EMBEDDING_DIMENSIONS` as a free parameter, and 256, 512 or 1024
    are all legitimate widths for text-embedding-3-large — so a plausible
    reading of the documentation leads straight to a value that passes every
    per-field check and then fails at the first INSERT with a driver-level
    "expected 1536 dimensions" error, after the embedding call has already been
    paid for.

    Raises:
        ConfigurationError: The width does not match the schema.
    """
    if settings.embedding_dimensions == SCHEMA_EMBEDDING_DIMENSIONS:
        return

    raise ConfigurationError(
        "EMBEDDING_DIMENSIONS does not match the database schema",
        detail=(
            f"configured {settings.embedding_dimensions}, "
            f"schema expects {SCHEMA_EMBEDDING_DIMENSIONS}. "
            "The column width is fixed DDL, so changing it means writing a "
            "migration that alters document_chunks.embedding and rebuilds the "
            "HNSW index, then re-ingesting every document — existing vectors "
            "cannot be converted. To use a narrower vector from the provider "
            "without that, leave this at "
            f"{SCHEMA_EMBEDDING_DIMENSIONS}."
        ),
    )


# Width each known model returns when not asked for a specific one. Only these
# can be checked; an unlisted model is trusted, and a wrong width is still
# caught by the adapter's size check -- just later, on the first call.
NATIVE_EMBEDDING_WIDTHS = {
    "text-embedding-ada-002": 1536,
    "text-embedding-3-small": 1536,
    "text-embedding-3-large": 3072,
}

# Models that reject the `dimensions` parameter outright.
MODELS_WITHOUT_DIMENSIONS_PARAMETER = frozenset({"text-embedding-ada-002"})


def verify_embedding_model_width(settings: Settings) -> None:
    """Ensure the embedding model can actually return the configured width.

    Two settings decide it together, and each is valid alone:

      - ada-002 with OPENAI_EMBEDDING_SEND_DIMENSIONS=true: the model rejects
        the parameter, so every embedding call fails with a 400;
      - 3-large with OPENAI_EMBEDDING_SEND_DIMENSIONS=false: it returns its
        native 3072, and every batch fails the size check.

    Either way ingestion fails on the first upload, after the request has been
    accepted, instead of here.

    Raises:
        ConfigurationError: The model cannot produce vectors of this width.
    """
    if settings.llm_provider is not LLMProvider.OPENAI:
        return

    model = settings.openai_embedding_model
    width = settings.embedding_dimensions

    if settings.openai_embedding_send_dimensions:
        if model in MODELS_WITHOUT_DIMENSIONS_PARAMETER:
            raise ConfigurationError(
                f"{model} does not accept a requested vector width",
                detail=(
                    "Set OPENAI_EMBEDDING_SEND_DIMENSIONS=false: this model rejects "
                    "the dimensions parameter, so every embedding call would fail."
                ),
            )
        return

    native = NATIVE_EMBEDDING_WIDTHS.get(model)
    if native is None or native == width:
        return

    raise ConfigurationError(
        f"{model} returns {native}-dimensional vectors, not {width}",
        detail=(
            "With OPENAI_EMBEDDING_SEND_DIMENSIONS=false the model answers at its "
            "native width, which does not fit the column. Set it to true so the "
            f"model is asked for {width} dimensions."
        ),
    )


def verify_reaper_threshold(settings: Settings) -> None:
    """Ensure the recovery sweep cannot re-queue documents still being processed.

    `stuck_document_threshold_seconds` must exceed `celery_task_time_limit_seconds`.
    If it does not, a document that is merely slow gets swept up and queued a
    second time while the first worker is still on it: the work is done twice,
    the embedding provider is billed twice, and -- because a second task claims
    the same row -- the status flips back and forth for anyone polling.

    Nothing about that failure looks like a misconfiguration from the outside,
    which is exactly why it is checked before the process accepts traffic.

    Raises:
        ConfigurationError: The threshold does not leave room for a slow task.
    """
    threshold = settings.stuck_document_threshold_seconds
    time_limit = settings.celery_task_time_limit_seconds

    if threshold > time_limit:
        return

    raise ConfigurationError(
        "STUCK_DOCUMENT_THRESHOLD_SECONDS must be greater than CELERY_TASK_TIME_LIMIT_SECONDS",
        detail=(
            f"threshold {threshold}s does not exceed the task time limit "
            f"{time_limit}s, so the recovery sweep would re-queue documents that "
            "are still being processed -- duplicating the work and the embedding "
            "cost. Set the threshold comfortably above the time limit."
        ),
    )


def verify_otlp_endpoint(settings: Settings) -> None:
    """Ensure the OTLP endpoint is a usable gRPC address when telemetry is on.

    A malformed endpoint is not an error the exporter reports at startup: it
    accepts the string, then fails every export on a background thread, and
    the only symptom is an empty Grafana. The usual mistakes are a bare
    `localhost:4317` (no scheme, so the exporter cannot tell whether to use TLS)
    and the HTTP port 4318, which speaks a different protocol.

    Raises:
        ConfigurationError: Telemetry is enabled and the endpoint is unusable.
    """
    if not settings.otel_enabled:
        return

    # The value is never quoted back: an address with credentials in it would
    # otherwise end up in the log through this very error.
    try:
        parts = urlsplit(settings.otlp_endpoint)
        port = parts.port
    except ValueError:  # a malformed IPv6 host or a non-numeric port
        parts, port = None, None

    if parts is None or parts.scheme not in {"http", "https"} or not parts.hostname or port is None:
        raise ConfigurationError(
            "OTLP_ENDPOINT is not a usable gRPC address",
            detail=(
                "Give a scheme, host and port, for example http://localhost:4317: "
                "http means plaintext, https means TLS."
            ),
        )
    if parts.username is not None or parts.password is not None:
        raise ConfigurationError(
            "OTLP_ENDPOINT must not contain credentials",
            detail=(
                "The address is logged at startup. Collector authentication "
                "belongs in headers, which this application does not send."
            ),
        )
    if port == 4318:
        raise ConfigurationError(
            "OTLP_ENDPOINT points at the OTLP/HTTP port",
            detail=(
                "4318 is the Collector's HTTP receiver; the exporters here speak "
                "gRPC, which the Collector serves on 4317."
            ),
        )


def safe_otlp_endpoint(endpoint: str) -> str:
    """The endpoint as scheme://host:port, safe to log whatever it contains."""
    try:
        parts = urlsplit(endpoint)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return "<invalid>"
    if not parts.scheme or not host:
        return "<invalid>"
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")


def run_startup_checks(settings: Settings) -> None:
    """Run every consistency check. Called from `lifespan`."""
    verify_embedding_dimensions(settings)
    verify_embedding_model_width(settings)
    verify_reaper_threshold(settings)
    verify_otlp_endpoint(settings)
    logger.info(
        "Startup checks passed",
        extra={"embedding_dimensions": settings.embedding_dimensions},
    )
