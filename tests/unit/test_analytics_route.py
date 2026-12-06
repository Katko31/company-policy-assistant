"""GET /api/v1/analytics/summary over a temporary Parquet dataset."""

from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.dependencies import get_analytics_service
from app.main import create_app
from app.schemas.events import RequestStatus
from app.services.analytics_service import AnalyticsService
from consumer.parquet_writer import ParquetEventWriter
from tests.fixtures.events import make_event

TODAY = date(2026, 11, 12)


@pytest.fixture
def events_root(tmp_path: Path) -> Path:
    return tmp_path / "events"


@pytest.fixture
def client(events_root: Path) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[get_analytics_service] = lambda: AnalyticsService(
        events_root, today=lambda: TODAY
    )
    with TestClient(app) as test_client:
        yield test_client


def test_summary_reports_the_default_window(client: TestClient, events_root: Path) -> None:
    ParquetEventWriter(events_root).write(
        [
            make_event(timestamp=datetime(2026, 11, 12, 9, tzinfo=UTC)),
            make_event(
                status=RequestStatus.REJECTED,
                timestamp=datetime(2026, 11, 10, 9, tzinfo=UTC),
            ),
            make_event(timestamp=datetime(2026, 11, 1, 9, tzinfo=UTC)),  # outside
        ]
    )

    response = client.get("/api/v1/analytics/summary")

    assert response.status_code == 200
    body = response.json()
    assert body["window"] == {"from": "2026-11-06", "to": "2026-11-12"}
    assert body["total_requests"] == 2
    assert body["by_status"] == {"success": 1, "rejected": 1, "error": 0}
    assert body["success_rate"] == 1.0
    assert set(body) >= {"latency", "llm_latency", "tokens", "retries", "rate_limits"}


def test_window_is_taken_from_the_query(client: TestClient) -> None:
    response = client.get("/api/v1/analytics/summary?from=2026-11-01&to=2026-11-02")

    assert response.status_code == 200
    assert response.json()["window"] == {"from": "2026-11-01", "to": "2026-11-02"}
    assert response.json()["total_requests"] == 0


@pytest.mark.parametrize(
    "query",
    ["from=2026-11-12&to=2026-11-01", "from=2026-01-01&to=2026-11-12", "from=yesterday"],
    ids=["inverted", "too-wide", "not-a-date"],
)
def test_bad_windows_are_422(client: TestClient, query: str) -> None:
    response = client.get(f"/api/v1/analytics/summary?{query}")

    assert response.status_code == 422


def test_unreadable_dataset_is_503_without_details(client: TestClient, events_root: Path) -> None:
    broken = events_root / "date=2026-11-12"
    broken.mkdir(parents=True)
    (broken / "part-broken.parquet").write_bytes(b"garbage")

    response = client.get("/api/v1/analytics/summary")

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "analytics_unavailable"
    assert "part-broken" not in error["message"]


def test_a_to_near_year_one_is_422_not_500(client: TestClient) -> None:
    response = client.get("/api/v1/analytics/summary?to=0001-01-01")

    assert response.status_code == 422


@pytest.mark.parametrize("target", ["root", "partition", "parent-permission"])
def test_invalid_dataset_returns_503(client: TestClient, events_root: Path, target: str) -> None:
    if target == "root":
        events_root.touch()
    elif target == "partition":
        events_root.mkdir()
        (events_root / f"date={TODAY}").touch()
    else:
        events_root.parent.chmod(0)
    try:
        response = client.get("/api/v1/analytics/summary")
    finally:
        if target == "parent-permission":
            events_root.parent.chmod(0o700)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "analytics_unavailable"
