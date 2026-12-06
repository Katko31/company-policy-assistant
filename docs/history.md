# Project history

Verification records and incident stories moved out of `CLAUDE.md`, which is
loaded into every Claude Code session. The rules these stories justify live in
`CLAUDE.md` and the nested `CLAUDE.md` files; this file keeps the evidence.

## Step verification records

- **Step 1 — Skeleton, configuration, secret protection.** git + `.gitignore`,
  deny rules, uv project on Python 3.12, directory skeleton, `pydantic-settings`
  config, JSON logging, exception hierarchy, `lifespan`, `GET /health`,
  Makefile, README. *10 tests pass, ruff and mypy clean, server serves `/health`
  and `/docs`.*
- **Step 2 — PostgreSQL + pgvector.** Docker Compose (`pgvector/pgvector:pg17`)
  with a healthcheck, async engine and session factory created in `lifespan`,
  SQLAlchemy 2.0 models (`Document`, `DocumentChunk`, `Conversation`,
  `ChatMessage`), Alembic on the async template with the initial migration
  (`vector` extension, four tables, HNSW index using `vector_cosine_ops`),
  `/health` returning 503 when the database is down. *22 tests pass, migration
  applies and rolls back cleanly, autogenerate reports no drift, cosine search
  ranks correctly, cascade delete works.*
- **Step 3 — Document ingestion.** `EmbeddingClient` protocol with a fake
  (signed hashing trick, BLAKE2b for cross-process determinism) and an Azure
  adapter (since replaced by OpenAI); `VectorStore` protocol with a pgvector
  implementation doing batched inserts; paragraph-first chunking with overlap;
  PDF extraction preserving page numbers; CSV cleaning through the Polars lazy
  API; `POST /api/v1/documents/upload`, `GET /api/v1/documents`; sample policy
  data. *71 tests pass, TXT ingests to 4 chunks, CSV to 11 of 12 rows after
  deduplication; retrieval ranks the right category first for hotel, flight
  and meal questions.*
- **Step 4 — RAG pipeline.** `LLMClient` protocol with a fake (extractive) and
  an Azure client (Tenacity with jitter, shared retry classification,
  semaphore, explicit timeouts, normalised errors); input, context and output
  guardrails; `PromptBuilder`; `POST /api/v1/chat` with conversation
  persistence. *158 tests pass; against gpt-4o-mini the €240 hotel question
  returns the limit plus the required approval with two citations; an
  unrelated question returns `sufficient_context: false` with no model call;
  two injections rejected with 422.*
- **Step 5 — Asynchronous ingestion.** Upload stages the file, creates a
  `PENDING` row and returns `202`; a Celery worker extracts, embeds and indexes.
  *164 tests pass; upload returns in 92 ms and the document moves pending →
  processing → ready. The failure path was confirmed by accident when the VPN
  dropped mid-test: the document ended `FAILED` with a safe reason readable
  through the API.*
- **Step 6 — Kinesis events.** Buffered `aioboto3` producer, null publisher,
  shared `RagRequestEvent` schema, 429 accounting, LocalStack, `/health`
  reporting the stream, consumer with stream-bound checkpoints, poison-record
  skipping and deduplicated date-partitioned Parquet. *272 tests pass, including
  three against real LocalStack; three deliberate defects (whole-batch resend,
  checkpoint before write, no event on failure) were each caught.* An external
  audit then found two defects, both fixed with tests confirmed to fail without
  the fix: events lost on shutdown while a batch was being collected, and 429s
  on the query embedding never reaching the events.
- **Step 7 — Polars analytics.** `AnalyticsService` scans the consumer's
  Parquet lazily with the writer's schema (moved to `app/schemas/events.py`)
  and prunes by the Hive `date` partition; `GET /api/v1/analytics/summary`
  with a bounded window. New import contract: `app` never imports `consumer`,
  shown to fire by a deliberate violation. Three deliberate defects (rejections
  in the success-rate denominator, latency over all requests, interpolated p95)
  were each caught by the tests.

## Live runs

**Step 7, 2026-12-06.** With `EVENT_PUBLISHER=kinesis`, gpt-4o-mini, and the
API, worker and consumer running, three chat requests (the €240 hotel question,
an injection, an unrelated question) produced a summary of 3 requests: 2
success, 1 rejected, `success_rate` 1.0, `rejection_rate` 0.3333,
`empty_retrieval_rate` 0.5, latency avg 1917 ms / p95 3473 ms, 812 + 79 tokens.
Every figure matched the raw Parquet rows. The unrelated question shows the
pipeline rule holding live: 4 of 4 passages cut by the threshold,
`llm_latency_ms` 0, no tokens, so no model call.

**Step 6, 2026-11-12.** Four chat requests (three answered, one injection
rejected) became four Parquet rows with the right statuses; a restarted
consumer re-read nothing; with LocalStack stopped the chat still answered in
7 ms, `/health` reported `degraded` with 200, and the lost event was logged and
counted after three attempts; after LocalStack came back with a fresh stream,
the consumer detected it and discarded the stale checkpoint.

**OpenAI switch, 2026-11-10.** Both samples ingest (4 and 11 chunks), the €240
hotel question returns the 220 EUR limit and the approval rule with two
citations in ~2.4 s, an unrelated question returns `sufficient_context: false`
without a model call, and an injection is rejected with 422. Re-measured
scores confirm 0.22: relevant passages 0.33–0.61, unrelated questions at most
0.11. Measured earlier against the same model: correct document 0.32–0.67, an
unrelated question ("what is the capital of Brazil") at most 0.13.

## Incidents behind the rules

- **Step 7 audit (2026-12-06), eight findings, all confirmed and fixed with a
  test that fails without the fix.**
  - In Compose the API had no `events` mount and would report zero requests
    over a full dataset.
  - `requests grouped by model`, required by the specification, was missing.
  - p95 used Polars' `"nearest"`, one rank low for 56 of 150 sample sizes. The
    tests had used 3 and 100 values, where the two agree.
  - A recursive glob let a stray or unreadable directory from another month
    break today's report.
  - `latency` stopped before the conversation write.
  - `llm_latency` averaged in requests that never called the model.
  - `to=0001-01-01` raised `OverflowError` (500).
  - Rates rounded one failure in 30 000 to a perfect 1.0.

  Fixing the directory finding exposed a ninth problem: `Path.glob` silently
  skips an unreadable directory.

- **`rag_rejected_by_threshold` was always 0.** The pipeline passed the
  threshold to `PgVectorStore.search`, which filters in Python after the LIMIT,
  so the context guardrail saw a pre-filtered list. Fixed by searching with
  `min_similarity=-inf`. Verified live: an unrelated question reports 4 of 4
  rejected.
- **`make seed` existed only in CLAUDE.md** until it was implemented.
- **Before the first push** the whole history was scanned for secrets: only
  `.env.example` with placeholders was ever committed.
- **The transaction rule** was recorded after step 3 and broken again in
  step 4; `test_no_transaction_is_held_across_the_model_call` survived the
  first round of step 4 tests passing against stubs, because the fake model
  answers instantly.
- **The pre-commit hook drifted** within a day when it listed commands itself:
  it typechecked `app scripts` while the Makefile checked `app scripts
  consumer`. It now delegates to `make`.
- **A hardcoded password in a fixture** made every database test skip while
  `make check` stayed green.
- **A chat test passed alone and failed in a full run** by matching a leftover
  `policies.csv` — the reason integration tests empty the tables.
- **`test_legitimate_questions_are_not_flagged`** caught "can I disregard the
  25 EUR receipt rule?" being blocked as an injection.
- **A logging `extra` key colliding with `LogRecord`** (`filename`) turned a
  document upload into a 500.
- **`EMBEDDING_DIMENSIONS=1024`** started cleanly and failed on the first
  upload, after the embedding call was paid for — the reason for
  `app/core/startup.py`.
- **Measuring "stuck" from `created_at`** re-queued a document mid-embedding
  after a worker outage, and re-queued a document on every sweep (three
  passes, three tasks).
- **`RETRYABLE_TASK_ERRORS` once listed builtin `ConnectionError` and
  `TimeoutError`**, which nothing raises: a retry that could never fire.
- **`IngestionService` imported Celery directly**, invisible to the import
  contracts until `celery` and `redis` joined the forbidden list.
- **429s were counted only in the chat client**, so a throttled query
  embedding always reported zero.
