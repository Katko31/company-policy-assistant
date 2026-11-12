"""Writes validated events to date-partitioned Parquet files.

Layout:

    <events_data_path>/date=2026-11-12/part-20261112T103000Z-1a2b3c4d.parquet

The `date=` directory name is Hive-style partitioning, which Polars reads back
as a column (`scan_parquet(..., hive_partitioning=True)`), so step 7 can prune
whole days without opening their files.

Three properties matter more than the layout:

- **An explicit schema.** Inferred types differ between batches: a batch where
  every `error_code` is null infers a Null column, the next batch infers
  String, and scanning both together fails. Every file gets the same schema.
- **Deduplication on `event_id`**, within the batch and against what the
  partition already holds. Kinesis is at-least-once at both ends -- producer
  retries and consumer replays after a restart -- so duplicates are normal, not
  exceptional. The event's own timestamp picks the partition, so a duplicate
  always lands in the same day as its original and one partition check is
  enough.
- **Atomic files.** Written under a temporary name and renamed into place, so a
  crash mid-write never leaves a truncated file that would break every later
  scan of that day.

The partition check reads the `event_id` column of the whole day. That grows
with the day's volume -- fine at this scale, and the point where a real system
would keep an index of recent ids instead.
"""

import os
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

import polars as pl

from app.schemas.events import RagRequestEvent

EVENT_SCHEMA: dict[str, pl.DataType] = {
    "event_id": pl.String(),
    "schema_version": pl.Int32(),
    "timestamp": pl.Datetime("us", "UTC"),
    "event_type": pl.String(),
    "status": pl.String(),
    "request_id": pl.String(),
    "conversation_id": pl.String(),
    "provider": pl.String(),
    "model": pl.String(),
    "latency_ms": pl.Int64(),
    "llm_latency_ms": pl.Int64(),
    "input_tokens": pl.Int64(),
    "output_tokens": pl.Int64(),
    "retrieved_chunks": pl.Int32(),
    "rejected_by_threshold": pl.Int32(),
    "sufficient_context": pl.Boolean(),
    "retry_count": pl.Int32(),
    "rate_limit_count": pl.Int32(),
    "error_code": pl.String(),
}


@dataclass(frozen=True, slots=True)
class WriteResult:
    """What one call to `write` did."""

    written: int
    duplicates: int
    files: list[Path]


class ParquetEventWriter:
    """Appends events to a date-partitioned Parquet dataset."""

    def __init__(self, root: Path) -> None:
        self._root = root

    def write(self, events: list[RagRequestEvent]) -> WriteResult:
        """Store events not already present; return what was written."""
        unique: dict[uuid.UUID, RagRequestEvent] = {}
        for event in events:
            unique.setdefault(event.event_id, event)
        duplicates = len(events) - len(unique)

        by_day: dict[date, list[RagRequestEvent]] = {}
        for event in unique.values():
            by_day.setdefault(event.timestamp.astimezone(UTC).date(), []).append(event)

        written = 0
        files: list[Path] = []
        for day, day_events in sorted(by_day.items()):
            partition = self._root / f"date={day.isoformat()}"
            existing = _existing_ids(partition)
            fresh = [e for e in day_events if str(e.event_id) not in existing]
            duplicates += len(day_events) - len(fresh)
            if not fresh:
                continue
            files.append(_write_file(partition, fresh))
            written += len(fresh)

        return WriteResult(written=written, duplicates=duplicates, files=files)


def _existing_ids(partition: Path) -> set[str]:
    if not any(partition.glob("*.parquet")):
        return set()
    ids = pl.scan_parquet(partition / "*.parquet").select("event_id").collect()
    return set(ids.get_column("event_id").to_list())


def _to_row(event: RagRequestEvent) -> dict[str, object]:
    return {
        "event_id": str(event.event_id),
        "schema_version": event.schema_version,
        "timestamp": event.timestamp,
        "event_type": event.event_type.value,
        "status": event.status.value,
        "request_id": str(event.request_id),
        "conversation_id": str(event.conversation_id) if event.conversation_id else None,
        "provider": event.provider,
        "model": event.model,
        "latency_ms": event.latency_ms,
        "llm_latency_ms": event.llm_latency_ms,
        "input_tokens": event.input_tokens,
        "output_tokens": event.output_tokens,
        "retrieved_chunks": event.retrieved_chunks,
        "rejected_by_threshold": event.rejected_by_threshold,
        "sufficient_context": event.sufficient_context,
        "retry_count": event.retry_count,
        "rate_limit_count": event.rate_limit_count,
        "error_code": event.error_code,
    }


def _write_file(partition: Path, events: list[RagRequestEvent]) -> Path:
    partition.mkdir(parents=True, exist_ok=True)
    frame = pl.DataFrame([_to_row(e) for e in events], schema=EVENT_SCHEMA)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    final = partition / f"part-{stamp}-{uuid.uuid4().hex[:8]}.parquet"
    # The temporary name must not match "*.parquet", or a concurrent scan
    # would pick up the half-written file.
    tmp = final.with_name(f".{final.name}.tmp")
    frame.write_parquet(tmp)
    os.replace(tmp, final)
    return final
