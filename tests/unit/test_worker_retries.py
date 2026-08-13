"""Tests for the worker's retry classification.

An earlier version listed `ConnectionError` and `TimeoutError` in
`autoretry_for` and documented them as covering "a database blip, a rate-limited
embedding provider". Neither is ever raised here: the embedding client
normalises rate limits into `LLMRateLimitError`, and SQLAlchemy raises
`OperationalError`. The retry was configured, documented, and could not fire --
the same "a check that never runs is a check that does not exist" failure the
project keeps guarding against.
"""

import pytest
from sqlalchemy.exc import OperationalError

from app.core.exceptions import (
    IngestionError,
    LLMAuthenticationError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from app.worker import MAX_TASK_RETRIES, RETRYABLE_TASK_ERRORS, _will_be_retried


def _operational_error() -> OperationalError:
    return OperationalError("SELECT 1", {}, Exception("server closed the connection"))


class TestRetryClassification:
    @pytest.mark.parametrize(
        "error",
        [
            LLMRateLimitError("rate limited"),
            LLMTimeoutError("timed out"),
            _operational_error(),
        ],
    )
    def test_transient_failures_are_retried(self, error: Exception) -> None:
        """These can succeed on a later attempt, so they are worth repeating."""
        assert _will_be_retried(error, attempts_left=MAX_TASK_RETRIES)

    @pytest.mark.parametrize(
        "error",
        [
            IngestionError("the CSV file contains no usable rows"),
            LLMAuthenticationError("bad key"),
            ValueError("something else"),
        ],
    )
    def test_permanent_failures_are_not_retried(self, error: Exception) -> None:
        """A malformed document fails identically every time.

        Retrying it burns the whole backoff budget before reporting a failure
        the first attempt already knew about.
        """
        assert not _will_be_retried(error, attempts_left=MAX_TASK_RETRIES)

    def test_exhausted_attempts_end_the_retries(self) -> None:
        """With no attempts left even a transient failure is final."""
        assert not _will_be_retried(LLMRateLimitError("still limited"), attempts_left=0)

    def test_the_classifier_matches_the_celery_configuration(self) -> None:
        """`_will_be_retried` must mirror `autoretry_for`.

        The decision is taken inside the task, before the exception reaches
        Celery, so the two lists have to agree. If they drift, a document is
        either marked FAILED while a retry is still coming -- making the status
        flicker for a polling client -- or never marked at all.
        """
        registered = app_task_retry_types()

        assert set(registered) == set(RETRYABLE_TASK_ERRORS)


def app_task_retry_types() -> tuple[type[BaseException], ...]:
    """Read back what the task was actually registered with."""
    from app.worker import ingest_document

    autoretry: tuple[type[BaseException], ...] = ingest_document.autoretry_for
    return autoretry
