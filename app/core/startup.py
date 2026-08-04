"""Consistency checks performed before the application accepts traffic.

These exist for settings that are individually valid but contradict something
else — a class of mistake that per-field validation cannot catch, because each
value looks fine on its own.

Failing at startup is the point. The alternative is failing on the first request
that happens to exercise the contradiction, which is slower to diagnose, wastes
whatever work preceded it, and reaches the user as an opaque 500.
"""

from app.core.config import Settings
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


def run_startup_checks(settings: Settings) -> None:
    """Run every consistency check. Called from `lifespan`."""
    verify_embedding_dimensions(settings)
    logger.info(
        "Startup checks passed",
        extra={"embedding_dimensions": settings.embedding_dimensions},
    )
