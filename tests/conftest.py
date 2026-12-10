"""Shared pytest configuration.

A skipped test reads almost like a passing one: the run stays green and the
count barely changes. That is fine when skipping is a deliberate choice, and
dangerous when it happens because the environment quietly drifted -- which is
exactly how the integration tests once stopped exercising the database without
anyone noticing.

Three mechanisms keep that visible:

  - `-ra` in the pytest options prints the reason for every skip, always;
  - the report header states up front whether the database is reachable, so the
    situation is known before the run rather than inferred from the summary;
  - `--require-db` turns a skip into a failure, for CI and for anyone who wants
    to be certain the database was actually exercised.

LocalStack tests follow the same three rules with `--require-localstack`.

Tests never publish to the configured event stream. A developer running with
EVENT_PUBLISHER=kinesis would otherwise feed every test request into the
analytics dataset -- the same reason tests never call the real LLM provider.
The variable is forced here, before any Settings object is built; the
LocalStack tests construct their own publisher against a throwaway stream.

Staged uploads go to a temporary directory for the same reason. Tests stage
files and delete what they staged; pointed at the real UPLOAD_STORAGE_PATH,
that cleanup would also delete the pending uploads of a running `make dev`.

Telemetry is forced off for the same reason: OTEL_ENABLED=true in .env would
install process-wide exporters on the first app the tests build, ship test
traffic to the Collector, and leave httpx and SQLAlchemy patched for every
test after it. Telemetry tests install in-memory providers of their own.
"""

import os
import shutil
import socket
import tempfile
from typing import Any
from urllib.parse import urlparse

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.core import metrics, tracing
from app.core.config import Settings

os.environ["EVENT_PUBLISHER"] = "none"
os.environ["OTEL_ENABLED"] = "false"
TEST_UPLOAD_DIRECTORY = tempfile.mkdtemp(prefix="policy-test-uploads-")
os.environ["UPLOAD_STORAGE_PATH"] = TEST_UPLOAD_DIRECTORY

_DB_PROBE_TIMEOUT_SECONDS = 1.0
_LOCALSTACK_DEFAULT_URL = "http://localhost:4566"


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register the flag that forbids skipping database tests."""
    parser.addoption(
        "--require-db",
        action="store_true",
        default=False,
        help="Fail instead of skipping when PostgreSQL is unreachable.",
    )
    parser.addoption(
        "--require-localstack",
        action="store_true",
        default=False,
        help="Fail instead of skipping when LocalStack is unreachable.",
    )


def database_port_is_open() -> bool:
    """Check whether anything accepts TCP connections on the database port.

    A plain socket probe, not a real connection: this runs during report-header
    generation, where an async engine cannot be created and a slow check would
    stall every test run.

    It deliberately answers a narrow question -- "is something listening" -- and
    says nothing about credentials or whether migrations have been applied. The
    header wording reflects that: an open port means the tests will attempt to
    run, not that they will pass.
    """
    settings = Settings()
    try:
        with socket.create_connection(
            (settings.postgres_host, settings.postgres_port),
            timeout=_DB_PROBE_TIMEOUT_SECONDS,
        ):
            return True
    except OSError:
        return False


def localstack_url() -> str:
    """Where the LocalStack tests look for Kinesis."""
    return Settings().kinesis_endpoint_url or _LOCALSTACK_DEFAULT_URL


def localstack_port_is_open() -> bool:
    """Same narrow probe as for the database: is anything listening."""
    parsed = urlparse(localstack_url())
    try:
        with socket.create_connection(
            (parsed.hostname or "localhost", parsed.port or 4566),
            timeout=_DB_PROBE_TIMEOUT_SECONDS,
        ):
            return True
    except OSError:
        return False


def pytest_report_header(config: pytest.Config) -> list[str]:
    """Announce database and LocalStack availability before the run starts."""
    lines: list[str] = []
    if database_port_is_open():
        lines.append(
            "database: port open - integration tests will be attempted "
            "(a failure here may mean migrations are missing: 'make migrate')"
        )
    elif config.getoption("--require-db"):
        lines.append("database: PORT CLOSED - integration tests will FAIL (--require-db)")
    else:
        lines.append(
            "database: PORT CLOSED - integration tests will be SKIPPED "
            "(run 'make up && make migrate', or use --require-db to make this an error)"
        )

    if localstack_port_is_open():
        lines.append("localstack: port open - Kinesis tests will be attempted")
    elif config.getoption("--require-localstack"):
        lines.append("localstack: PORT CLOSED - Kinesis tests will FAIL (--require-localstack)")
    else:
        lines.append(
            "localstack: PORT CLOSED - Kinesis tests will be SKIPPED "
            "(run 'make up', or use --require-localstack to make this an error)"
        )
    return lines


def skip_or_fail_without_database(config: pytest.Config, reason: str) -> None:
    """Skip the current test, or fail it when the database was required."""
    if config.getoption("--require-db"):
        pytest.fail(f"{reason} (--require-db was given, so skipping is not allowed)")
    pytest.skip(reason)


def skip_or_fail_without_localstack(config: pytest.Config, reason: str) -> None:
    """Skip the current test, or fail it when LocalStack was required."""
    if config.getoption("--require-localstack"):
        pytest.fail(f"{reason} (--require-localstack was given, so skipping is not allowed)")
    pytest.skip(reason)


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch) -> InMemorySpanExporter:
    """Capture the spans opened through `app.core.tracing`, in memory.

    The global tracer provider can be set once per process, so it is never
    touched: the module's tracer is swapped for one from a private provider.
    Auto-instrumented spans (httpx, SQLAlchemy) do not appear here.
    """
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "_tracer", provider.get_tracer("test"))
    return exporter


class RecordedMetrics:
    """Reads what was recorded through `app.core.metrics`, by name and labels."""

    def __init__(self, reader: InMemoryMetricReader, provider: MeterProvider) -> None:
        self.reader = reader
        self.provider = provider

    def points(self, name: str) -> list[Any]:
        data = self.reader.get_metrics_data()
        if data is None:
            return []
        return [
            point
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            if metric.name == name
            for point in metric.data.data_points
        ]

    def value(self, name: str, **labels: str) -> float | None:
        """A counter's value for exactly these labels; None if never recorded."""
        for point in self.points(name):
            if dict(point.attributes) == labels:
                return float(point.value)
        return None

    def histogram(self, name: str, **labels: str) -> Any | None:
        for point in self.points(name):
            if dict(point.attributes) == labels:
                return point
        return None


@pytest.fixture
def recorded_metrics(monkeypatch: pytest.MonkeyPatch) -> RecordedMetrics:
    """Capture metrics recorded through `app.core.metrics`, in memory.

    Like `spans`: the global meter provider is never touched; the module's
    instruments are rebuilt on a private provider.
    """
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(
        metrics, "_instruments", metrics.Instruments.from_meter(provider.get_meter("test"))
    )
    return RecordedMetrics(reader, provider)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Remove the temporary upload directory."""
    shutil.rmtree(TEST_UPLOAD_DIRECTORY, ignore_errors=True)
