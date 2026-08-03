"""Structured logging.

JSON is the default because logs are meant for machine processing (later
collected through the OpenTelemetry Collector). A human-readable format is
available for local debugging via LOG_FORMAT=console.

Built on the standard library logging module, with no extra dependency: at this
stage another library would add nothing, and stdlib is easier to follow.
"""

import json
import logging
import sys
from collections.abc import MutableMapping
from datetime import UTC, datetime
from typing import Any

from app.core.config import Settings

# Standard LogRecord attributes. Anything not listed here is treated as a
# user-supplied field and ends up in the JSON output as extra context.
_RESERVED_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
    }
)


class JSONFormatter(logging.Formatter):
    """Render a LogRecord as a single JSON line."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }

        # Any extra={...} passed to the logger is emitted as-is.
        for key, value in record.__dict__.items():
            if key not in _RESERVED_ATTRS and not key.startswith("_"):
                payload[key] = value

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging(settings: Settings) -> None:
    """Configure the root logger. Called once during application startup."""
    handler = logging.StreamHandler(sys.stdout)

    if settings.log_format == "json":
        handler.setFormatter(JSONFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-8s %(name)s: %(message)s"))

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(settings.log_level)

    # uvicorn installs its own handlers. Clearing them keeps every line in one
    # format instead of emitting each record twice in two different shapes.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True


class _SafeExtraAdapter(logging.LoggerAdapter[logging.Logger]):
    """Keeps `extra` fields from colliding with LogRecord's own attributes.

    The standard library raises KeyError when `extra` contains a reserved name
    such as `filename`, `module` or `name` -- and because that happens inside
    the logging call, it propagates into whatever code was logging and fails the
    request. A log line must never be able to do that: logging is diagnostics,
    not business logic.

    Colliding keys are prefixed rather than dropped, so the information survives
    and the collision is visible in the output instead of silently disappearing.
    """

    def process(
        self, msg: str, kwargs: MutableMapping[str, Any]
    ) -> tuple[str, MutableMapping[str, Any]]:
        extra = kwargs.get("extra")
        if extra:
            kwargs["extra"] = {
                (f"ctx_{key}" if key in _RESERVED_ATTRS else key): value
                for key, value in extra.items()
            }
        return msg, kwargs


def get_logger(name: str) -> _SafeExtraAdapter:
    """Return a logger for the given module."""
    return _SafeExtraAdapter(logging.getLogger(name), {})
