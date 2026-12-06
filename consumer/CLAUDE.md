# Consumer conventions: Kinesis → Parquet

- **Delivery is at least once at both ends; `event_id` makes it effectively
  once.** Checkpoint only *after* the Parquet write (the reverse loses events on
  a crash); the writer deduplicates within the batch and against the day's
  partition.
- **Parquet files have an explicit schema** (`parquet_writer.py`). Inferred types
  make an all-null column `Null` in one file and `String` in the next, and
  scanning both fails. Files are written under a dot-prefixed temporary name and
  renamed.
- **Checkpoints are bound to the stream's ARN and creation time.** LocalStack
  recreates the stream on restart and rejects old sequence numbers; a mismatch
  resets to the beginning of the new stream.
- Poison records are skipped, not retried for ever.
- Known gaps, accepted: shards are listed once at start (reshard picked up on
  restart); one consumer process per stream; dedup reads the whole day's
  `event_id` column, which grows with volume.
- `ConsumerStats` is exported as `events.consumer.*` observable counters
  (read at each collection, never counted twice). Lag is `records_read` pulling
  ahead of `events_written`. Telemetry is set up in `__main__.py`, shut down
  (flushed, bounded) on exit.
