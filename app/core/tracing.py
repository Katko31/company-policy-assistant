"""Manual spans that cannot leak text.

`tracer.start_as_current_span` records any exception that escapes it as a span
event carrying `str(exc)` and the traceback -- and the message of a vendor
error, a guardrail rejection or a database failure can quote the question, a
passage or a connection string. Spans opened here record a stable code
instead: `error.type` is the `AppError.error_code`, or the exception's class
name for anything else, and nothing about the message is kept.

Uses `opentelemetry-api`, plus the instrumentation package's context flag for
suppressing auto-instrumentation; with no provider installed every call is a
no-op.
"""

from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager

from opentelemetry import trace
from opentelemetry.instrumentation.utils import suppress_instrumentation
from opentelemetry.trace import Span, Status, StatusCode
from opentelemetry.util.types import AttributeValue

from app.core.exceptions import AppError, GuardrailViolation

_tracer = trace.get_tracer("app")


def error_code(error: BaseException) -> str:
    """The stable code an exception is reported under, never its message."""
    if isinstance(error, AppError):
        return error.error_code
    return type(error).__name__


def mark_error(span: Span, error: BaseException) -> None:
    """Mark a span as failed by its error code.

    A guardrail rejection is the system working as intended, not a fault: it
    gets the code but keeps the default status, so trace error rates mirror
    `success_rate`, which also excludes rejections.
    """
    code = error_code(error)
    span.set_attribute("error.type", code)
    if not isinstance(error, GuardrailViolation):
        span.set_status(Status(StatusCode.ERROR, code))


@contextmanager
def span(name: str, attributes: Mapping[str, AttributeValue] | None = None) -> Iterator[Span]:
    """Open a child of the current span; failures are recorded by code only."""
    with _tracer.start_as_current_span(
        name,
        attributes=attributes,
        record_exception=False,
        set_status_on_exception=False,
    ) as current:
        try:
            yield current
        except BaseException as exc:
            mark_error(current, exc)
            raise


def untraced() -> AbstractContextManager[None]:
    """Record nothing inside: no spans, no auto-instrumented SQL or HTTP.

    For work excluded from tracing on purpose, such as /health. Excluding the
    route alone is not enough: its database probe would still produce
    `connect` and `SELECT` spans, each with no parent and so a trace of its own
    -- one every few seconds, burying the traces worth reading.
    """
    return suppress_instrumentation()


@contextmanager
def root_span(name: str, attributes: Mapping[str, AttributeValue] | None = None) -> Iterator[Span]:
    """Open a span that starts its own trace, for work outside any request.

    The event publisher's background sender runs in a task created at startup;
    without this its spans would attach to whatever context that task copied.
    """
    with _tracer.start_as_current_span(
        name,
        context=trace.set_span_in_context(trace.INVALID_SPAN),
        attributes=attributes,
        record_exception=False,
        set_status_on_exception=False,
    ) as current:
        try:
            yield current
        except BaseException as exc:
            mark_error(current, exc)
            raise
