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
"""

import socket

import pytest

from app.core.config import Settings

_DB_PROBE_TIMEOUT_SECONDS = 1.0


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register the flag that forbids skipping database tests."""
    parser.addoption(
        "--require-db",
        action="store_true",
        default=False,
        help="Fail instead of skipping when PostgreSQL is unreachable.",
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


def pytest_report_header(config: pytest.Config) -> list[str]:
    """Announce database availability before the run starts."""
    if database_port_is_open():
        return [
            "database: port open - integration tests will be attempted "
            "(a failure here may mean migrations are missing: 'make migrate')"
        ]

    if config.getoption("--require-db"):
        return ["database: PORT CLOSED - integration tests will FAIL (--require-db)"]

    return [
        "database: PORT CLOSED - integration tests will be SKIPPED "
        "(run 'make up && make migrate', or use --require-db to make this an error)"
    ]


def skip_or_fail_without_database(config: pytest.Config, reason: str) -> None:
    """Skip the current test, or fail it when the database was required."""
    if config.getoption("--require-db"):
        pytest.fail(f"{reason} (--require-db was given, so skipping is not allowed)")
    pytest.skip(reason)
