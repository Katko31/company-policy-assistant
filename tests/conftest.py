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
"""

import os
import socket
from urllib.parse import urlparse

import pytest

from app.core.config import Settings

os.environ["EVENT_PUBLISHER"] = "none"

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
