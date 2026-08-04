"""Tests for startup consistency checks.

These cover mistakes that per-field validation cannot: each setting is valid on
its own, and only the combination is wrong.
"""

import pytest

from app.core.config import Settings
from app.core.exceptions import ConfigurationError
from app.core.startup import run_startup_checks, verify_embedding_dimensions
from app.db.models import EMBEDDING_DIMENSIONS


def test_matching_width_passes() -> None:
    """The default configuration agrees with the schema."""
    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    verify_embedding_dimensions(settings)


@pytest.mark.parametrize("width", [256, 512, 1024, 1999])
def test_mismatched_width_is_rejected(width: int) -> None:
    """A width that differs from the column must stop startup.

    All of these are legitimate outputs for text-embedding-3-large and pass
    every per-field check: they are under the 2000-dimension index ceiling and
    positive. Only the schema disagrees. Without this check the application
    starts, accepts an upload, pays for the embedding call, and only then fails
    with a driver-level "expected 1536 dimensions" error surfaced as a 500.
    """
    settings = Settings(_env_file=None, embedding_dimensions=width)  # type: ignore[call-arg]

    with pytest.raises(ConfigurationError) as exc_info:
        verify_embedding_dimensions(settings)

    assert "does not match the database schema" in exc_info.value.message
    # The detail must say what to do, not merely that something is wrong.
    assert exc_info.value.detail is not None
    assert "migration" in exc_info.value.detail
    assert str(EMBEDDING_DIMENSIONS) in exc_info.value.detail


def test_startup_checks_run_every_check() -> None:
    """The aggregate entry point surfaces the same failure."""
    settings = Settings(_env_file=None, embedding_dimensions=1024)  # type: ignore[call-arg]

    with pytest.raises(ConfigurationError):
        run_startup_checks(settings)
