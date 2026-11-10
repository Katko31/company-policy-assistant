"""Retry policy for external provider calls.

Shared by the chat and embedding clients, because "is this worth retrying" is
one decision and two implementations of it would inevitably drift apart.

The classification matters more than the mechanics. Retrying an authentication
failure cannot succeed and merely delays the error by the full backoff budget;
retrying a malformed request repeats the same rejection. Meanwhile *not*
retrying a 429 wastes a request the provider explicitly invited us to repeat.

Jitter is not decoration. Without it, every request rejected in the same second
retries in the same later second, so a brief overload reproduces itself at each
attempt — the thundering herd. Randomising spreads them out.
"""

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    PermissionDeniedError,
    RateLimitError,
)

# Server-side failures that are transient by definition.
_RETRYABLE_STATUS_CODES = frozenset({408, 409, 429, 500, 502, 503, 504})


def is_retryable(error: BaseException) -> bool:
    """Decide whether an exception is worth another attempt.

    A plain function rather than a Tenacity predicate bound to a decorator, so
    the policy can be unit-tested directly: this is the part that is easy to get
    subtly wrong and hard to notice, since both mistakes -- retrying the
    hopeless and giving up on the transient -- look like ordinary failures.
    """
    # Credentials and permissions never fix themselves within a retry window.
    # PermissionDeniedError is a 403: a project without access to the model,
    # or a network rule blocking the caller -- not something a retry resolves.
    if isinstance(error, AuthenticationError | PermissionDeniedError):
        return False

    # The request itself is wrong: too many tokens, invalid parameters. Sending
    # it again produces the same rejection.
    if isinstance(error, BadRequestError):
        return False

    # Explicitly invited to try again.
    if isinstance(error, RateLimitError):
        return True

    # The connection failed or the response did not arrive in time. The request
    # may or may not have been processed, which is acceptable here because
    # generation and embedding are side-effect free.
    if isinstance(error, APIConnectionError | APITimeoutError):
        return True

    if isinstance(error, APIStatusError):
        return error.status_code in _RETRYABLE_STATUS_CODES

    # Unknown failures are not retried: without knowing the cause, repeating
    # the call is as likely to make things worse as better.
    return False
