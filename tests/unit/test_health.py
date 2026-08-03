"""Tests for the /health endpoint."""

from fastapi.testclient import TestClient

from app.main import create_app


def test_health_returns_ok() -> None:
    """The application starts and answers /health."""
    with TestClient(create_app()) as client:
        response = client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["app_name"] == "company-policy-assistant"


def test_health_does_not_leak_infrastructure_details() -> None:
    """/health must not expose connection strings, hostnames, or passwords.

    Health endpoints are often reachable without authentication, so they must
    not double as a guide to the infrastructure.
    """
    with TestClient(create_app()) as client:
        response = client.get("/health")

    raw = response.text.lower()
    for forbidden in ("postgresql", "password", "api_key", "localhost", "://"):
        assert forbidden not in raw, f"/health exposes '{forbidden}'"


def test_docs_available_outside_production() -> None:
    """Swagger UI is served in the local environment."""
    with TestClient(create_app()) as client:
        assert client.get("/docs").status_code == 200
