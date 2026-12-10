"""Domain exceptions and their translation into HTTP responses.

Core principle: only text we wrote ourselves reaches the client. Errors from
external providers (OpenAI, AWS) are normalised into the exceptions defined here,
so a caller never sees a vendor traceback, a deployment name, or a fragment of a
key that happened to end up in an error message.

Debugging details go to the log (the `detail` field); the client receives the
safe `message`.
"""

from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.logging import get_logger
from app.schemas.errors import ErrorDetail, ErrorResponse

logger = get_logger(__name__)


class AppError(Exception):
    """Base application exception.

    Attributes:
        message: Safe text that may be shown to the client.
        detail: Technical context intended for logs only.
    """

    status_code: int = status.HTTP_500_INTERNAL_SERVER_ERROR
    error_code: str = "internal_error"

    def __init__(self, message: str, *, detail: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail


# --- Configuration ---


class ConfigurationError(AppError):
    """The application is misconfigured (for example, OpenAI selected with no key)."""

    status_code = status.HTTP_500_INTERNAL_SERVER_ERROR
    error_code = "configuration_error"


# --- Data ---


class NotFoundError(AppError):
    """The requested resource does not exist."""

    status_code = status.HTTP_404_NOT_FOUND
    error_code = "not_found"


class ValidationError(AppError):
    """Input failed a domain-level check."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    error_code = "validation_error"


class GuardrailViolation(ValidationError):
    """Request rejected by guardrails (too long, prompt injection, and so on)."""

    error_code = "guardrail_violation"


# --- External systems ---


class ExternalServiceError(AppError):
    """Base error for calls to an external service."""

    status_code = status.HTTP_502_BAD_GATEWAY
    error_code = "external_service_error"


class LLMError(ExternalServiceError):
    """Failure while calling the language model.

    Carries what the failed call cost, because a request that fails after three
    throttled attempts is exactly what the analytics events must not report as
    "zero retries, zero 429s".
    """

    error_code = "llm_error"

    def __init__(
        self,
        message: str,
        *,
        detail: str | None = None,
        retry_count: int = 0,
        rate_limit_count: int = 0,
    ) -> None:
        super().__init__(message, detail=detail)
        self.retry_count = retry_count
        self.rate_limit_count = rate_limit_count


class LLMTimeoutError(LLMError):
    """The model did not answer within the allotted time."""

    status_code = status.HTTP_504_GATEWAY_TIMEOUT
    error_code = "llm_timeout"


class LLMRateLimitError(LLMError):
    """The provider returned 429. Transient, so retrying is worthwhile."""

    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    error_code = "llm_rate_limit"


class LLMAuthenticationError(LLMError):
    """The key is invalid or lacks permissions.

    Retrying is pointless and only burns time. The client gets a plain 502:
    what exactly is wrong with our key is none of its business.
    """

    error_code = "llm_authentication_error"


class LLMResponseError(LLMError):
    """The model responded, but the result could not be parsed."""

    error_code = "llm_response_error"


class VectorStoreError(ExternalServiceError):
    """Vector store failure."""

    error_code = "vector_store_error"


class EventPublishError(ExternalServiceError):
    """Publishing an event to the stream failed.

    Must never fail the user's request: analytics are secondary to answering
    the question.
    """

    error_code = "event_publish_error"


class IngestionError(AppError):
    """Failure while processing an uploaded document."""

    status_code = status.HTTP_400_BAD_REQUEST
    error_code = "ingestion_error"


class QueueUnavailableError(ExternalServiceError):
    """The task queue would not accept the work.

    Deliberately not an `IngestionError`: that is a 400, which tells the client
    its file was wrong. An unreachable broker is our problem, not theirs, and
    retrying the identical request is exactly the right response -- which is
    what 503 means and 400 does not.
    """

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    error_code = "queue_unavailable"


class AnalyticsUnavailableError(AppError):
    """The event dataset could not be read (a corrupt or unreadable file).

    503 rather than 500: the request was fine and the data store is what is
    broken. An empty dataset is *not* this error -- no traffic yet is a valid
    answer, reported as zero requests.
    """

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    error_code = "analytics_unavailable"


# --- Handlers ---


def _error_body(error_code: str, message: str) -> dict[str, Any]:
    return ErrorResponse(error=ErrorDetail(code=error_code, message=message)).model_dump()


async def app_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Turn an AppError into a tidy JSON response."""
    assert isinstance(exc, AppError)  # guaranteed by how the handler is registered

    logger.warning(
        "Request failed with a domain error",
        extra={
            "error_code": exc.error_code,
            "path": request.url.path,
            "detail": exc.detail,
        },
    )
    return JSONResponse(
        status_code=exc.status_code,
        content=_error_body(exc.error_code, exc.message),
    )


async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Catch everything unforeseen.

    The response is deliberately generic: an uncaught exception may carry
    anything, including fragments of configuration.
    """
    logger.exception(
        "Unhandled exception",
        extra={"path": request.url.path},
        exc_info=exc,
    )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=_error_body("internal_error", "Internal server error"),
    )


def _field_path(location: tuple[int | str, ...]) -> str:
    # ("body", "question") -> "question"; ("query", "limit") -> "limit".
    # A whole-body error keeps its single element: "body".
    parts = location[1:] or location
    return ".".join(str(part) for part in parts)


async def request_validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Answer a request that does not match the schema in the shared error shape.

    FastAPI's own body echoes the rejected `input` back and quotes pydantic's
    messages, some of which quote part of the input too (an invalid UUID names
    the offending character). Only the field path and the error type are used
    here: both come from the schema, never from what the caller sent.
    """
    assert isinstance(exc, RequestValidationError)

    problems = [
        f"{_field_path(tuple(error.get('loc', ())))} ({error.get('type', 'invalid')})"
        for error in exc.errors()
    ]
    logger.warning(
        "Request failed validation",
        extra={"error_code": "request_validation_error", "path": request.url.path},
    )
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content=_error_body(
            "request_validation_error",
            "Invalid request: " + "; ".join(problems),
        ),
    )


_HTTP_ERROR_CODES = {
    # FastAPI's answer to a body it cannot even decode (invalid UTF-8 inside
    # JSON, multipart without a boundary), before validation can run.
    status.HTTP_400_BAD_REQUEST: "malformed_body",
    status.HTTP_404_NOT_FOUND: "not_found",
    status.HTTP_405_METHOD_NOT_ALLOWED: "method_not_allowed",
}


async def http_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Answer the framework's own errors (unknown route, wrong method) in the shared shape.

    The message is the standard reason phrase for the status, not the
    exception's detail, so nothing but text we chose reaches the caller.
    Headers are kept: a 405 must say which methods are allowed.
    """
    assert isinstance(exc, StarletteHTTPException)

    return JSONResponse(
        status_code=exc.status_code,
        content=_error_body(
            _HTTP_ERROR_CODES.get(exc.status_code, "http_error"),
            HTTPStatus(exc.status_code).phrase,
        ),
        headers=exc.headers,
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Attach the handlers to the application.

    Every error leaves in one shape (`ErrorResponse`), whichever layer raised it.
    """
    app.add_exception_handler(AppError, app_error_handler)
    app.add_exception_handler(RequestValidationError, request_validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(Exception, unhandled_error_handler)
