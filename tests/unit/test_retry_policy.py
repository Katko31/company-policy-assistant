"""Tests for retry classification.

Both directions of this decision fail silently. Retrying an authentication error
just delays the inevitable by the whole backoff budget; not retrying a 429 wastes
a request the provider explicitly invited us to repeat. Neither looks like a bug
from the outside, which is why the policy is a plain function with its own tests.
"""

import httpx
import pytest
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    PermissionDeniedError,
    RateLimitError,
)

from app.integrations.retry import is_retryable


def _response(status: int) -> httpx.Response:
    return httpx.Response(status_code=status, request=httpx.Request("POST", "https://x/y"))


def _status_error(status: int) -> APIStatusError:
    return APIStatusError("boom", response=_response(status), body=None)


class TestNotRetryable:
    """Failures that repeat identically, so retrying only wastes time."""

    def test_authentication_error(self) -> None:
        error = AuthenticationError("bad key", response=_response(401), body=None)

        assert is_retryable(error) is False

    def test_permission_denied(self) -> None:
        """403 means no access to the model or a network rule; a retry cannot fix it."""
        error = PermissionDeniedError("blocked", response=_response(403), body=None)

        assert is_retryable(error) is False

    def test_bad_request(self) -> None:
        """A malformed request -- too many tokens, bad parameters -- stays malformed."""
        error = BadRequestError("too long", response=_response(400), body=None)

        assert is_retryable(error) is False

    @pytest.mark.parametrize("status", [401, 403, 404, 422])
    def test_client_error_statuses(self, status: int) -> None:
        assert is_retryable(_status_error(status)) is False

    def test_unknown_exception(self) -> None:
        """Without knowing the cause, repeating is as likely to hurt as help."""
        assert is_retryable(ValueError("something else")) is False


class TestRetryable:
    """Failures that a later attempt can plausibly survive."""

    def test_rate_limit(self) -> None:
        error = RateLimitError("slow down", response=_response(429), body=None)

        assert is_retryable(error) is True

    def test_timeout(self) -> None:
        error = APITimeoutError(request=httpx.Request("POST", "https://x/y"))

        assert is_retryable(error) is True

    def test_connection_error(self) -> None:
        error = APIConnectionError(request=httpx.Request("POST", "https://x/y"))

        assert is_retryable(error) is True

    @pytest.mark.parametrize("status", [408, 409, 429, 500, 502, 503, 504])
    def test_transient_statuses(self, status: int) -> None:
        assert is_retryable(_status_error(status)) is True
