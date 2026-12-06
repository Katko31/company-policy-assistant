# Service conventions: ingestion, recovery, chat

Transaction rules for both flows are in `app/db/CLAUDE.md`:
@../db/CLAUDE.md

## Asynchronous ingestion

- **The request queues; the worker processes.** The API validates the type,
  stages the bytes and creates the row; `202` says the document is not yet
  searchable.
- **Commit the row before queueing**, or a worker can start on a document that
  does not exist yet.
- **Files travel on disk, not through the broker.** Redis is a queue; the shared
  volume stands in for object storage.
- **Tasks must be safe to run twice.** `acks_late` redelivers, so `ingest_into`
  deletes existing chunks before writing — appending would double every passage.
- **Each task owns its event loop and resources** (`asyncio.run`); never reuse
  an engine or client created in another loop.
- **Queue access goes through `TaskQueue`**, never Celery directly; `celery` and
  `redis` are on the forbidden import list.
- **Retry only what can recover, naming types actually raised.**
  `RETRYABLE_TASK_ERRORS` = `LLMRateLimitError`, `LLMTimeoutError`, SQLAlchemy
  `OperationalError`. `_will_be_retried` mirrors `autoretry_for` and a test
  asserts they agree; drift means `FAILED` while a retry is coming, or never.

## Recovery of stranded work

Two mechanisms, neither sufficient alone:

- `IngestionService` compensates a failed `enqueue`: the row is committed, so it
  deletes the document and staged file and answers `503`.
- `RecoveryService` (Celery Beat) re-queues documents stuck in
  `PENDING`/`PROCESSING` past `stuck_document_threshold_seconds`, and deletes
  staged files with no document or older than the TTL. Covers broker restarts
  and killed workers.

Rules:

- The threshold **must** exceed `celery_task_time_limit_seconds`, or slow
  documents are re-queued (double work and bill). `verify_reaper_threshold`
  refuses to start otherwise.
- **"Stuck" is measured from `status_changed_at`, never `created_at`.** Every
  transition goes through `DocumentRepository._set_status`, which stamps it.
- The sweep **commits before dispatching**; otherwise a failed commit rolls back
  the attempt counter while the task is queued, weakening `max_reaper_requeues`.
- Re-queueing is bounded by `max_reaper_requeues`; `0` disables it (abandoned on
  first sight).
- Assumed, not enforced: one Beat scheduler, sweeps shorter than their interval.
  Overlap double-queues harmlessly; `SELECT … FOR UPDATE SKIP LOCKED` if it
  becomes real.

## Chat events (`RagService`)

- **Every request produces exactly one event**, failures included:
  `rag_request_failed` with a stable `error_code`, never the message. Guardrail
  rejections are `status=rejected`, not `error`.
- `publish` *and* event construction are wrapped in a guard, so a validation
  error in an event never replaces the real error.
- The event never carries text — `test_event_carries_no_conversation_text`.

## Analytics (`AnalyticsService`)

- **Reads with the writer's schema.** `EVENT_PARQUET_SCHEMA` lives in
  `app/schemas/events.py`; the consumer writes with it, the service scans with
  it. `app` never imports `consumer` (import-linter contract).
- **List the window's `date=` directories by name; never glob the history.**
  A recursive glob walks every directory before any filter applies, so one
  unreadable month or a stray `date=invalid` broke today's report. List with
  `iterdir`, not `glob`: glob swallows permission errors and turns an
  unreadable day into a day with no requests. Windows are bounded (default
  7 days, at most 90), so cost follows the request.
- **The API and the consumer must share the events volume.** In Compose the API
  once had no mount and answered 200 with zero requests over a full dataset;
  `tests/unit/test_compose.py` guards it. A missing directory is logged as a
  warning, because that is what a misconfigured reader sees.
- **Polars runs off the event loop** (`asyncio.to_thread`), like the consumer.
- **No data is not an error**: the explicit schema makes an empty file list an
  empty frame. An unreadable file or directory in the window is
  `AnalyticsUnavailableError` (503), details logged only.
- Definitions, each pinned by a test that fails without it:
  - `success_rate = success / (success + error)`; rejections are reported
    separately as `rejection_rate`.
  - `requests_by_model` counts all statuses and sums to `total_requests`
    (specification: "requests grouped by model").
  - `latency` includes the commit or rollback of the history transaction.
    A generated answer can still be returned after storage failure. Its
    completed event then carries `error_code=conversation_storage_error`.
  - `llm_latency` covers successful requests that called the model
    (`retrieved_chunks > 0`); empty retrievals never reach it. Not
    `llm_latency_ms > 0`, which drops real sub-millisecond calls.
  - p95 is nearest rank, `ceil(0.95·n)`: `interpolation="equiprobable"`.
    Polars' `"nearest"` rounds the position and is one rank low for many n.
  - Empty retrieval = success with `retrieved_chunks == 0` (mirrors
    `RagRequestEvent.empty_retrieval`, not stored).
  - Rates are unrounded, and `null` when the denominator is 0.
- Data lags the API by `consumer_flush_interval_seconds`.
