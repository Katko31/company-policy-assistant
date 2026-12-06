"""Aggregates the chat events the consumer stored as Parquet.

Reads lazily with `pl.scan_parquet`: the filter on the Hive `date=` column
prunes whole partitions before any file is opened, so the cost of a summary
follows the window asked for, not the size of the history. That is also why
the window is bounded (`max_window_days`).

What is counted where, and why, is pinned down in `app/schemas/analytics.py`
and in `app/services/CLAUDE.md`. The data lags the API by the consumer's flush
interval: an event becomes visible only once its batch is written.
"""

import asyncio
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import polars as pl

from app.core.exceptions import AnalyticsUnavailableError, ValidationError
from app.core.logging import get_logger
from app.schemas.analytics import (
    AnalyticsSummaryResponse,
    AnalyticsWindow,
    LatencyStats,
    RateLimitStats,
    RetryStats,
    StatusCounts,
    TokenTotals,
)
from app.schemas.events import EVENT_PARQUET_SCHEMA, RequestStatus

logger = get_logger(__name__)

DEFAULT_WINDOW_DAYS = 7
MAX_WINDOW_DAYS = 90

_RATE_DIGITS = 4


def _utc_today() -> date:
    return datetime.now(UTC).date()


class AnalyticsService:
    """Summarises chat events over a window of UTC days."""

    def __init__(
        self,
        events_root: Path,
        *,
        today: Callable[[], date] = _utc_today,
        default_window_days: int = DEFAULT_WINDOW_DAYS,
        max_window_days: int = MAX_WINDOW_DAYS,
    ) -> None:
        self._root = events_root
        self._today = today
        self._default_window_days = default_window_days
        self._max_window_days = max_window_days

    def resolve_window(self, start: date | None, end: date | None) -> tuple[date, date]:
        """Fill in defaults and refuse windows that are inverted or too wide.

        Without bounds: the last `default_window_days` days, today included.
        Only `start` given: from then until today.
        """
        end = end or self._today()
        start = start or end - timedelta(days=self._default_window_days - 1)
        if start > end:
            raise ValidationError("'from' must not be later than 'to'.")
        days = (end - start).days + 1
        if days > self._max_window_days:
            raise ValidationError(f"The window may cover at most {self._max_window_days} days.")
        return start, end

    async def summarize(
        self, start: date | None = None, end: date | None = None
    ) -> AnalyticsSummaryResponse:
        """Summarise the events of the window; an empty window is not an error."""
        start, end = self.resolve_window(start, end)
        # Polars and file IO are blocking; keep them off the event loop.
        return await asyncio.to_thread(self._summarize_sync, start, end)

    def _summarize_sync(self, start: date, end: date) -> AnalyticsSummaryResponse:
        events = self._scan().filter(pl.col("date").is_between(start, end))
        try:
            totals, errors = pl.collect_all([_totals(events), _errors_by_code(events)])
        except (pl.exceptions.PolarsError, OSError) as exc:
            raise AnalyticsUnavailableError(
                "Analytics data could not be read.",
                detail=f"{type(exc).__name__}: {exc}",
            ) from exc
        return _to_response(totals.row(0, named=True), errors, start, end)

    def _scan(self) -> pl.LazyFrame:
        # The explicit schema does two jobs. It types every column the way the
        # writer did, instead of trusting the first file. And it lets a scan
        # that matches no file -- a fresh install, a consumer not yet started --
        # return an empty frame instead of raising.
        return pl.scan_parquet(
            self._root / "**" / "*.parquet",
            schema=EVENT_PARQUET_SCHEMA,
            hive_partitioning=True,
            hive_schema={"date": pl.Date()},
        )


_SUCCESS = pl.col("status") == RequestStatus.SUCCESS.value


def _latency(column: str) -> list[pl.Expr]:
    succeeded = pl.col(column).filter(_SUCCESS)
    return [
        succeeded.mean().alias(f"{column}_avg"),
        # "nearest" reports a latency that was actually observed, not an
        # interpolation between two requests.
        succeeded.quantile(0.95, interpolation="nearest").alias(f"{column}_p95"),
    ]


def _totals(events: pl.LazyFrame) -> pl.LazyFrame:
    status = pl.col("status")
    return events.select(
        pl.len().alias("total"),
        _SUCCESS.sum().alias("success"),
        (status == RequestStatus.REJECTED.value).sum().alias("rejected"),
        (status == RequestStatus.ERROR.value).sum().alias("error"),
        *_latency("latency_ms"),
        *_latency("llm_latency_ms"),
        pl.col("input_tokens").sum().alias("input_tokens"),
        pl.col("output_tokens").sum().alias("output_tokens"),
        pl.col("retry_count").sum().alias("retries"),
        (pl.col("retry_count") > 0).sum().alias("requests_with_retries"),
        pl.col("rate_limit_count").sum().alias("rate_limits"),
        (pl.col("rate_limit_count") > 0).sum().alias("requests_with_rate_limits"),
        # Not stored: mirrors `RagRequestEvent.empty_retrieval`.
        (_SUCCESS & (pl.col("retrieved_chunks") == 0)).sum().alias("empty_retrieval"),
    )


def _errors_by_code(events: pl.LazyFrame) -> pl.LazyFrame:
    return (
        events.filter(pl.col("status") == RequestStatus.ERROR.value)
        # The service always sets a code on failure; "unknown" keeps a row
        # from an older or broken producer visible instead of a null key.
        .group_by(pl.col("error_code").fill_null("unknown"))
        .len()
    )


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, _RATE_DIGITS) if whole else None


def _latency_stats(row: dict[str, object], column: str) -> LatencyStats:
    avg = row[f"{column}_avg"]
    p95 = row[f"{column}_p95"]
    return LatencyStats(
        avg_ms=round(float(avg), 1) if isinstance(avg, (int, float)) else None,
        p95_ms=int(p95) if isinstance(p95, (int, float)) else None,
    )


def _to_response(
    row: dict[str, object], errors: pl.DataFrame, start: date, end: date
) -> AnalyticsSummaryResponse:
    def count(name: str) -> int:
        value = row[name]
        # Sums over an empty frame are 0, but be explicit about null too.
        return int(value) if isinstance(value, int) else 0

    total, success, rejected, error = (
        count("total"),
        count("success"),
        count("rejected"),
        count("error"),
    )
    return AnalyticsSummaryResponse(
        window=AnalyticsWindow(from_=start, to=end),
        total_requests=total,
        by_status=StatusCounts(success=success, rejected=rejected, error=error),
        success_rate=_rate(success, success + error),
        rejection_rate=_rate(rejected, total),
        errors_by_code=dict(
            sorted(zip(errors["error_code"].to_list(), errors["len"].to_list(), strict=True))
        ),
        latency=_latency_stats(row, "latency_ms"),
        llm_latency=_latency_stats(row, "llm_latency_ms"),
        tokens=TokenTotals(input=count("input_tokens"), output=count("output_tokens")),
        retries=RetryStats(
            total=count("retries"), requests_with_retries=count("requests_with_retries")
        ),
        rate_limits=RateLimitStats(
            total=count("rate_limits"),
            requests_with_rate_limits=count("requests_with_rate_limits"),
        ),
        empty_retrieval_rate=_rate(count("empty_retrieval"), success),
    )
