"""The analytics service over a real Parquet dataset.

Data is written through the consumer's own `ParquetEventWriter`, never by hand,
so these tests read exactly what production reads: same layout, same types,
same temporary-file convention.
"""

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from app.core.exceptions import AnalyticsUnavailableError, ValidationError
from app.schemas.events import EventType, RagRequestEvent, RequestStatus
from app.services.analytics_service import AnalyticsService
from consumer.parquet_writer import ParquetEventWriter
from tests.fixtures.events import make_event

DAY = date(2026, 11, 12)


def _at(day: date, hour: int = 10) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC)


def _failed(**overrides: Any) -> RagRequestEvent:
    """A failure as `RagService._publish_failure` builds it: no tokens, no chunks."""
    fields: dict[str, Any] = {
        "event_type": EventType.FAILED,
        "status": RequestStatus.ERROR,
        "error_code": "llm_timeout",
        "latency_ms": 30_000,
        "input_tokens": 0,
        "output_tokens": 0,
        "retrieved_chunks": 0,
        "sufficient_context": False,
        "timestamp": _at(DAY),
    }
    fields.update(overrides)
    return make_event(**fields)


def _rejected(**overrides: Any) -> RagRequestEvent:
    fields: dict[str, Any] = {
        "status": RequestStatus.REJECTED,
        "error_code": "guardrail_violation",
        "latency_ms": 1,
        "conversation_id": None,
    }
    fields.update(overrides)
    return _failed(**fields)


def _service(root: Path, today: date = DAY) -> AnalyticsService:
    return AnalyticsService(root, today=lambda: today)


async def _summary(root: Path, events: list[RagRequestEvent]) -> Any:
    ParquetEventWriter(root).write(events)
    return await _service(root).summarize(DAY, DAY)


# --- Counts and rates ---


async def test_requests_are_counted_by_status(tmp_path: Path) -> None:
    summary = await _summary(
        tmp_path, [make_event(), make_event(), make_event(), _failed(), _rejected()]
    )

    assert summary.total_requests == 5
    assert (summary.by_status.success, summary.by_status.rejected, summary.by_status.error) == (
        3,
        1,
        1,
    )


async def test_success_rate_leaves_guardrail_rejections_out(tmp_path: Path) -> None:
    """Three answered, one failed, four injections refused: 3 / (3 + 1), not 3 / 8."""
    events = [make_event() for _ in range(3)] + [_failed()] + [_rejected() for _ in range(4)]

    summary = await _summary(tmp_path, events)

    assert summary.success_rate == 0.75
    assert summary.rejection_rate == 0.5


async def test_rates_are_null_when_there_is_nothing_to_divide_by(tmp_path: Path) -> None:
    """Only rejections: no success rate exists, and saying 0 would claim an outage."""
    summary = await _summary(tmp_path, [_rejected(), _rejected()])

    assert summary.success_rate is None
    assert summary.empty_retrieval_rate is None
    assert summary.rejection_rate == 1.0
    assert summary.latency.avg_ms is None
    assert summary.latency.p95_ms is None


async def test_errors_are_grouped_by_code(tmp_path: Path) -> None:
    events = [
        _failed(error_code="llm_timeout"),
        _failed(error_code="llm_timeout"),
        _failed(error_code="vector_store_error"),
        _failed(error_code=None),
        _rejected(),
    ]

    summary = await _summary(tmp_path, events)

    assert summary.errors_by_code == {"llm_timeout": 2, "unknown": 1, "vector_store_error": 1}


# --- Latency ---


async def test_latency_is_measured_over_successful_requests_only(tmp_path: Path) -> None:
    """Latencies 1..100 ms; the 30 s timeout and the 1 ms rejection must not move it."""
    events = [make_event(latency_ms=ms, llm_latency_ms=ms // 2) for ms in range(1, 101)]
    events += [_failed(latency_ms=30_000), _rejected(latency_ms=1)]

    summary = await _summary(tmp_path, events)

    assert summary.latency.avg_ms == 50.5
    assert summary.latency.p95_ms == 95
    assert summary.llm_latency.p95_ms == 47


async def test_p95_is_a_latency_that_was_observed(tmp_path: Path) -> None:
    """Nearest rank, not interpolation between two requests."""
    events = [make_event(latency_ms=ms) for ms in (100, 200, 1000)]

    summary = await _summary(tmp_path, events)

    assert summary.latency.p95_ms == 1000


# --- Tokens, retries, 429s, retrieval ---


async def test_tokens_retries_and_rate_limits_are_totalled(tmp_path: Path) -> None:
    events = [
        make_event(input_tokens=300, output_tokens=40),
        make_event(input_tokens=500, output_tokens=60, retry_count=2, rate_limit_count=2),
        _failed(retry_count=3, rate_limit_count=4),
    ]

    summary = await _summary(tmp_path, events)

    assert (summary.tokens.input, summary.tokens.output) == (800, 100)
    assert (summary.retries.total, summary.retries.requests_with_retries) == (5, 2)
    assert (summary.rate_limits.total, summary.rate_limits.requests_with_rate_limits) == (6, 2)


async def test_empty_retrieval_rate_matches_the_event_property(tmp_path: Path) -> None:
    """Not stored in Parquet; the aggregation must agree with `empty_retrieval`."""
    events = [
        make_event(retrieved_chunks=0, sufficient_context=False),
        make_event(retrieved_chunks=3),
        make_event(retrieved_chunks=2),
        make_event(retrieved_chunks=4),
        _failed(retrieved_chunks=0),
        _rejected(),
    ]
    expected = sum(e.empty_retrieval for e in events) / sum(
        e.status is RequestStatus.SUCCESS for e in events
    )

    summary = await _summary(tmp_path, events)

    assert summary.empty_retrieval_rate == expected == 0.25


# --- Window ---


async def test_only_days_inside_the_window_are_counted(tmp_path: Path) -> None:
    days = [date(2026, 11, d) for d in (10, 11, 12, 13)]
    ParquetEventWriter(tmp_path).write([make_event(timestamp=_at(d)) for d in days])

    summary = await _service(tmp_path).summarize(date(2026, 11, 11), date(2026, 11, 12))

    assert summary.total_requests == 2
    assert (summary.window.from_, summary.window.to) == (date(2026, 11, 11), date(2026, 11, 12))


async def test_default_window_is_the_last_seven_days_including_today(tmp_path: Path) -> None:
    days = [date(2026, 11, 5), date(2026, 11, 6), date(2026, 11, 12)]
    ParquetEventWriter(tmp_path).write([make_event(timestamp=_at(d)) for d in days])

    summary = await _service(tmp_path, today=DAY).summarize()

    assert (summary.window.from_, summary.window.to) == (date(2026, 11, 6), DAY)
    assert summary.total_requests == 2


def test_only_from_runs_until_today(tmp_path: Path) -> None:
    assert _service(tmp_path).resolve_window(date(2026, 11, 1), None) == (date(2026, 11, 1), DAY)


@pytest.mark.parametrize(
    ("start", "end"),
    [(date(2026, 11, 12), date(2026, 11, 11)), (date(2026, 8, 1), date(2026, 11, 12))],
    ids=["inverted", "longer-than-90-days"],
)
def test_unbounded_or_inverted_windows_are_refused(tmp_path: Path, start: date, end: date) -> None:
    with pytest.raises(ValidationError):
        _service(tmp_path).resolve_window(start, end)


def test_a_window_of_exactly_ninety_days_is_allowed(tmp_path: Path) -> None:
    start = date(2026, 8, 15)
    assert (DAY - start).days + 1 == 90
    assert _service(tmp_path).resolve_window(start, DAY) == (start, DAY)


# --- The dataset itself ---


@pytest.mark.parametrize("exists", [True, False], ids=["empty-directory", "no-directory"])
async def test_no_data_yet_is_an_empty_summary_not_an_error(tmp_path: Path, exists: bool) -> None:
    root = tmp_path / "events"
    if exists:
        root.mkdir()

    summary = await _service(root).summarize(DAY, DAY)

    assert summary.total_requests == 0
    assert summary.tokens.input == 0
    assert summary.success_rate is None
    assert summary.errors_by_code == {}


async def test_a_file_being_written_is_not_read(tmp_path: Path) -> None:
    """The writer's temporary name does not match *.parquet; garbage in it must not matter."""
    ParquetEventWriter(tmp_path).write([make_event()])
    (tmp_path / f"date={DAY.isoformat()}" / ".part-x.parquet.tmp").write_bytes(b"half written")

    summary = await _service(tmp_path).summarize(DAY, DAY)

    assert summary.total_requests == 1


async def test_a_corrupt_file_is_reported_without_its_details(tmp_path: Path) -> None:
    ParquetEventWriter(tmp_path).write([make_event()])
    (tmp_path / f"date={DAY.isoformat()}" / "part-broken.parquet").write_bytes(b"garbage")

    with pytest.raises(AnalyticsUnavailableError) as caught:
        await _service(tmp_path).summarize(DAY, DAY)

    assert "part-broken" not in caught.value.message
    assert caught.value.detail is not None and "ComputeError" in caught.value.detail


async def test_a_corrupt_file_outside_the_window_is_never_opened(tmp_path: Path) -> None:
    """Partition pruning: a broken day must not take down a summary of other days."""
    ParquetEventWriter(tmp_path).write([make_event()])
    broken = tmp_path / "date=2026-11-01"
    broken.mkdir()
    (broken / "part-broken.parquet").write_bytes(b"garbage")

    summary = await _service(tmp_path).summarize(DAY, DAY)

    assert summary.total_requests == 1
