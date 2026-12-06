"""Aggregates the chat events the consumer stored as Parquet.

Only the window's own `date=YYYY-MM-DD` directories are listed and scanned.
Globbing the whole history and filtering on the Hive column afterwards would
still *walk* every directory: one unreadable month, or a stray `date=invalid`,
would then break today's report. Listing by name also keeps the cost of a
summary proportional to the window asked for, which is why the window is
bounded (`max_window_days`). The consumer partitions by the event's own UTC
date, so the directory a file sits in is exactly its day.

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
        if start is None:
            try:
                start = end - timedelta(days=self._default_window_days - 1)
            except OverflowError:
                # A valid date near year 1 has no "six days earlier".
                raise ValidationError("'to' is too early to derive a default 'from'.") from None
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
        try:
            events = self._scan(start, end)
            totals, errors, models = pl.collect_all(
                [
                    _totals(events),
                    _count_by(events, "error_code", errors_only=True),
                    _count_by(events, "model"),
                ]
            )
        except (pl.exceptions.PolarsError, OSError) as exc:
            raise AnalyticsUnavailableError(
                "Analytics data could not be read.",
                detail=f"{type(exc).__name__}: {exc}",
            ) from exc
        return _to_response(totals.row(0, named=True), errors, models, start, end)

    def _scan(self, start: date, end: date) -> pl.LazyFrame:
        files: list[Path] = []
        try:
            self._root.stat()
        except FileNotFoundError:
            logger.warning(
                "Events directory does not exist; reporting no events",
                extra={"events_root": str(self._root)},
            )
            return pl.LazyFrame(schema=EVENT_PARQUET_SCHEMA)
        for offset in range((end - start).days + 1):
            partition = self._root / f"date={(start + timedelta(days=offset)).isoformat()}"
            try:
                files.extend(sorted(p for p in partition.iterdir() if p.suffix == ".parquet"))
            except FileNotFoundError:
                continue  # The consumer has not written this day.
        # The explicit schema types every column the way the writer did instead
        # of trusting the first file, and lets an empty list scan as an empty
        # frame. No Hive column is needed: the directory was chosen by date.
        return pl.scan_parquet(files, schema=EVENT_PARQUET_SCHEMA, glob=False)


_SUCCESS = pl.col("status") == RequestStatus.SUCCESS.value
# The pipeline skips the model when no passage survives the threshold, and
# only then: a successful request with chunks is one that called the model.
_CALLED_MODEL = _SUCCESS & (pl.col("retrieved_chunks") > 0)


def _latency(column: str, among: pl.Expr) -> list[pl.Expr]:
    values = pl.col(column).filter(among)
    return [
        values.mean().alias(f"{column}_avg"),
        # Nearest rank: the value at position ceil(0.95 * n) of the sorted
        # sample, always an observed latency. Polars' "nearest" rounds the
        # position instead and is one rank low for many n (12 values: 11, not
        # 12); "equiprobable" is the inverse empirical CDF, which is this rule.
        values.quantile(0.95, interpolation="equiprobable").alias(f"{column}_p95"),
    ]


def _totals(events: pl.LazyFrame) -> pl.LazyFrame:
    status = pl.col("status")
    return events.select(
        pl.len().alias("total"),
        _SUCCESS.sum().alias("success"),
        (status == RequestStatus.REJECTED.value).sum().alias("rejected"),
        (status == RequestStatus.ERROR.value).sum().alias("error"),
        *_latency("latency_ms", among=_SUCCESS),
        # Over requests that called the model: averaging in the zeros of
        # requests that never reached it would report generation as fast
        # whenever retrieval came back empty.
        *_latency("llm_latency_ms", among=_CALLED_MODEL),
        pl.col("input_tokens").sum().alias("input_tokens"),
        pl.col("output_tokens").sum().alias("output_tokens"),
        pl.col("retry_count").cast(pl.Int64).sum().alias("retries"),
        (pl.col("retry_count") > 0).sum().alias("requests_with_retries"),
        pl.col("rate_limit_count").cast(pl.Int64).sum().alias("rate_limits"),
        (pl.col("rate_limit_count") > 0).sum().alias("requests_with_rate_limits"),
        # Not stored: mirrors `RagRequestEvent.empty_retrieval`.
        (_SUCCESS & (pl.col("retrieved_chunks") == 0)).sum().alias("empty_retrieval"),
    )


def _count_by(events: pl.LazyFrame, column: str, *, errors_only: bool = False) -> pl.LazyFrame:
    if errors_only:
        events = events.filter(pl.col("status") == RequestStatus.ERROR.value)
    # Producers always set these; "unknown" keeps a row from an older or
    # broken producer visible instead of a null key.
    return events.group_by(pl.col(column).fill_null("unknown")).len()


def _as_dict(frame: pl.DataFrame, column: str) -> dict[str, int]:
    pairs = zip(frame[column].to_list(), frame["len"].to_list(), strict=True)
    return dict(sorted(pairs))


def _rate(part: int, whole: int) -> float | None:
    # Unrounded: one failure in 30 000 requests must not read as a perfect
    # 1.0 to a consumer that alerts on the value. Rounding is for display.
    return part / whole if whole else None


def _latency_stats(row: dict[str, object], column: str) -> LatencyStats:
    avg = row[f"{column}_avg"]
    p95 = row[f"{column}_p95"]
    return LatencyStats(
        avg_ms=round(float(avg), 1) if isinstance(avg, (int, float)) else None,
        p95_ms=int(p95) if isinstance(p95, (int, float)) else None,
    )


def _to_response(
    row: dict[str, object],
    errors: pl.DataFrame,
    models: pl.DataFrame,
    start: date,
    end: date,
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
        requests_by_model=_as_dict(models, "model"),
        success_rate=_rate(success, success + error),
        rejection_rate=_rate(rejected, total),
        errors_by_code=_as_dict(errors, "error_code"),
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
