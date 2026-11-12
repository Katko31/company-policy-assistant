"""Tests for the /health endpoint.

The database is replaced with a stub through dependency_overrides, so these stay
unit tests: they run without Docker and cover both the healthy and the failing
branch. Behaviour against a real PostgreSQL is covered in tests/integration.
"""

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies import get_db_engine
from app.main import create_app


class _FakeEngine:
    """Stands in for AsyncEngine in the health check.

    `check_database` only ever calls `connect()`, so a stub that either yields a
    connection or raises is enough to drive both branches.
    """

    def __init__(self, *, healthy: bool) -> None:
        self._healthy = healthy

    def connect(self) -> "_FakeEngine":
        return self

    async def __aenter__(self) -> "_FakeEngine":
        if not self._healthy:
            raise ConnectionRefusedError("connection refused to db.internal:5432")
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, *args: object, **kwargs: object) -> None:
        return None


def _client(*, db_healthy: bool) -> Iterator[TestClient]:
    app: FastAPI = create_app()
    app.dependency_overrides[get_db_engine] = lambda: _FakeEngine(healthy=db_healthy)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def healthy_client() -> Iterator[TestClient]:
    yield from _client(db_healthy=True)


@pytest.fixture
def broken_db_client() -> Iterator[TestClient]:
    yield from _client(db_healthy=False)


def test_health_returns_ok_when_database_is_up(healthy_client: TestClient) -> None:
    """A reachable database yields 200 and an ok component."""
    response = healthy_client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["components"]["database"] == "ok"
    assert body["app_name"] == "company-policy-assistant"


def test_health_returns_503_when_database_is_down(broken_db_client: TestClient) -> None:
    """An unreachable database must change the status code, not just the body.

    Orchestrators and load balancers route on the status code alone; reporting
    200 with a failure buried in the payload would keep traffic coming to an
    instance that cannot serve it.
    """
    response = broken_db_client.get("/health")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "unavailable"
    assert body["components"]["database"] == "unavailable"


def test_health_does_not_leak_infrastructure_details(
    broken_db_client: TestClient,
) -> None:
    """Even when failing, /health must not expose connection details.

    The failure path is the interesting one: driver exceptions carry the host,
    port and user, and it is tempting to pass them through to the caller.
    """
    response = broken_db_client.get("/health")

    raw = response.text.lower()
    for forbidden in ("postgresql", "password", "db.internal", "5432", "refused", "://"):
        assert forbidden not in raw, f"/health exposes '{forbidden}'"


def test_docs_available_outside_production(healthy_client: TestClient) -> None:
    """Swagger UI is served in the local environment."""
    assert healthy_client.get("/docs").status_code == 200


class _StreamStub:
    def __init__(self, *, reachable: bool) -> None:
        self._reachable = reachable

    async def ping(self) -> bool:
        return self._reachable


def _client_with_stream(*, reachable: bool) -> Iterator[TestClient]:
    from app.api.dependencies import get_event_publisher
    from app.core.config import EventPublisherKind, Settings, get_settings

    app: FastAPI = create_app()
    app.dependency_overrides[get_db_engine] = lambda: _FakeEngine(healthy=True)
    app.dependency_overrides[get_settings] = lambda: Settings(
        event_publisher=EventPublisherKind.KINESIS
    )
    app.dependency_overrides[get_event_publisher] = lambda: _StreamStub(reachable=reachable)
    with TestClient(app) as client:
        yield client


def test_event_stream_is_reported_as_not_configured_when_off(
    healthy_client: TestClient,
) -> None:
    """Tests force EVENT_PUBLISHER=none, so this is also the default here."""
    body = healthy_client.get("/health").json()

    assert body["components"]["event_stream"] == "not_configured"
    assert body["status"] == "ok"


@pytest.fixture
def stream_up_client() -> Iterator[TestClient]:
    yield from _client_with_stream(reachable=True)


@pytest.fixture
def stream_down_client() -> Iterator[TestClient]:
    yield from _client_with_stream(reachable=False)


def test_reachable_event_stream_is_ok(stream_up_client: TestClient) -> None:
    body = stream_up_client.get("/health").json()

    assert body["components"]["event_stream"] == "ok"
    assert body["status"] == "ok"


def test_unreachable_event_stream_degrades_without_503(stream_down_client: TestClient) -> None:
    """Answers do not depend on the stream; a 503 would let an orchestrator
    restart a working API over lost analytics."""
    response = stream_down_client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "degraded"
    assert response.json()["components"]["event_stream"] == "unavailable"
