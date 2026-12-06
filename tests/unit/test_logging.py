"""Tests for logging.

The point of these is that logging must never be able to fail the code that
calls it. A diagnostic line is not worth an HTTP 500.
"""

import json
import logging

from app.core.logging import JSONFormatter, get_logger


def test_reserved_extra_keys_do_not_raise(caplog) -> None:
    """`extra` may collide with LogRecord attributes without breaking the call.

    The standard library raises KeyError for names like `filename` or `module`,
    and since it happens inside the logging call it propagates into the caller.
    This exact case turned a document upload into a 500.
    """
    logger = get_logger("test.reserved")

    with caplog.at_level(logging.INFO):
        logger.info(
            "Document ingested",
            extra={"filename": "travel_policy.txt", "module": "ingestion", "chunks": 7},
        )

    assert len(caplog.records) == 1


def test_colliding_keys_are_preserved_under_a_prefix() -> None:
    """A collision must not silently discard the value."""
    logger = get_logger("test.prefix")
    records: list[logging.LogRecord] = []

    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    logger.logger.addHandler(handler)
    logger.logger.setLevel(logging.INFO)

    try:
        logger.info("uploaded", extra={"filename": "policies.csv", "chunk_count": 3})
    finally:
        logger.logger.removeHandler(handler)

    record = records[0]
    # Renamed, not dropped.
    assert record.ctx_filename == "policies.csv"  # type: ignore[attr-defined]
    # Non-colliding keys are untouched.
    assert record.chunk_count == 3  # type: ignore[attr-defined]
    # The real attribute keeps its own meaning: the source file that logged.
    assert record.filename.endswith(".py")


def test_console_format_keeps_the_context() -> None:
    """The readable format must not drop `extra`.

    A plain logging.Formatter prints only the message, so the console format --
    which exists for local debugging -- would hide the error code, the path and
    the failure detail exactly when they are needed.
    """
    from app.core.logging import ConsoleFormatter

    record = logging.LogRecord(
        name="app.core.exceptions",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="Request failed with a domain error",
        args=(),
        exc_info=None,
    )
    record.error_code = "ingestion_error"  # type: ignore[attr-defined]
    record.path = "/api/v1/documents/upload"  # type: ignore[attr-defined]

    output = ConsoleFormatter().format(record)

    assert "Request failed with a domain error" in output
    assert "error_code=ingestion_error" in output
    assert "path=/api/v1/documents/upload" in output


def test_extra_fields_reach_the_json_output() -> None:
    """Context passed through `extra` must appear in the formatted line."""
    formatter = JSONFormatter()
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="ingested",
        args=(),
        exc_info=None,
    )
    record.document_id = "abc"  # type: ignore[attr-defined]
    record.chunk_count = 12  # type: ignore[attr-defined]

    payload = json.loads(formatter.format(record))

    assert payload["document_id"] == "abc"
    assert payload["chunk_count"] == 12
    assert payload["message"] == "ingested"


def _format(formatter: logging.Formatter) -> str:
    record = logging.LogRecord("test", logging.INFO, __file__, 1, "hello", None, None)
    return formatter.format(record)


def test_log_lines_carry_the_current_trace() -> None:
    """A log line must lead to its trace: same ids, in the format Tempo uses."""
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider

    tracer = TracerProvider().get_tracer(__name__)
    with tracer.start_as_current_span("request") as span:
        payload = json.loads(_format(JSONFormatter()))
        context = span.get_span_context()

    assert payload["trace_id"] == trace.format_trace_id(context.trace_id)
    assert payload["span_id"] == trace.format_span_id(context.span_id)
    assert len(payload["trace_id"]) == 32


def test_no_trace_ids_outside_a_span() -> None:
    """All-zero ids would point at a trace that does not exist."""
    payload = json.loads(_format(JSONFormatter()))

    assert "trace_id" not in payload
    assert "span_id" not in payload
