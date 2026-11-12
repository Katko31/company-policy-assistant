# CLAUDE.md

Guidance for Claude Code when working in this repository.

## Project

**Company Policy Assistant** — a small but production-structured RAG service.
Users upload company-policy documents (PDF / TXT / CSV) and ask questions such
as *"Can I book a €240 hotel in Paris?"*. The service retrieves relevant policy
chunks, builds a grounded prompt, calls an LLM, returns an answer with source
citations, and publishes an analytics event to Kinesis. A separate consumer
writes those events to Parquet; a Polars-based service aggregates them into a
report. The whole path is instrumented with OpenTelemetry.

The goal is **learning the technologies**, not shipping a product. Keep the
application small and locally runnable, but structure it with real production
practices.

Original specification: `description.odt` (the plan file that used to be
referenced here no longer exists; the step list below is the plan).

## Where things stand

Steps 1–6 are done and verified against real infrastructure. **Step 7, Polars
analytics, is next.** 272 tests pass, and the pre-commit hook starts PostgreSQL,
Redis and LocalStack itself for any commit touching code.

Step 6 was verified live on 2026-11-12: four chat requests (three answered, one
injection rejected) became four Parquet rows with the right statuses; a
restarted consumer re-read nothing; with LocalStack stopped the chat still
answered in 7 ms, `/health` reported `degraded` with 200, and the lost event was
logged and counted after three attempts; after LocalStack came back with a
fresh stream, the consumer detected it and discarded the stale checkpoint.

Your `.env` predates `EVENT_PUBLISHER`, so it defaults to `none` (events
discarded, announced at startup). Add `EVENT_PUBLISHER=kinesis` to enable them.

Between steps 5 and 6 the provider moved from Azure OpenAI (access lost) to the
OpenAI platform API, keeping the same two models. Verified end to end on
2026-11-10: both samples ingest (4 and 11 chunks), the €240 hotel question
returns the 220 EUR limit and the approval rule with two citations in ~2.4 s,
an unrelated question returns `sufficient_context: false` without a model
call, and an injection is rejected with 422. Re-measured scores confirm 0.22:
relevant passages 0.33–0.61, unrelated questions at most 0.11.

Fixes made in the same session:

- `rag_rejected_by_threshold` was always 0. The pipeline passed the threshold
  to `PgVectorStore.search`, which filters in Python *after* the LIMIT -- no
  database work saved, but the context guardrail then saw a pre-filtered list.
  The pipeline now searches with `min_similarity=-inf` -- not 0.0, because
  cosine similarity ranges over [-1, 1] and 0.0 still drops passages pointing
  away from the query -- so `build_context` is the threshold's only owner.
  `RagResult.rejected_by_threshold` carries the count for the step 6 events.
  Verified live: an unrelated question reports 4 of 4 rejected.
- `make seed` existed only in this file. It now uploads `sample_data/` through
  the API, waits until each document is ready, and skips names already loaded
  (there is no delete endpoint, and a second copy would double every passage).
  It walks every page of the listing: reading only the first would miss an
  older sample once the table outgrows a page and upload it again.

Two operational notes that cost time when forgotten:

- A 403 from OpenAI means the project has no access to the model; a 401 means
  the key. `make check-provider` makes one call of each kind and says which.
  API billing is separate from a ChatGPT subscription.
- Integration tests wipe `documents` and `conversations` and delete staged
  uploads. After a test run the database is empty, so run `make seed` (with
  `make dev` and `make worker` up) before trying a question by hand.

## Conventions

- **All code, comments, docstrings, log messages, commit messages and documentation
  are in English.** Only the chat with the user is in Russian. `RUF001-003`
  (homoglyph detection) are enabled in ruff precisely to enforce this — a
  Cyrillic look-alike character in the code is a bug, not a style choice.
- Python 3.12, fully type-annotated; `mypy --strict` must pass.
- Formatting and linting via ruff, line length 100.
- Routes stay thin: validate HTTP input, call a service, return a response.
  Orchestration belongs in services and pipelines.
- Business logic depends on protocols in `integrations/*/base.py`, never on
  OpenAI or AWS SDKs directly.
- Long-lived resources (DB pool, HTTP clients) are created in `lifespan`,
  never at module import time.

## Automated enforcement

Rules written here are not self-executing — that is how the transaction rule was
recorded after step 3 and broken again in step 4. Three mechanisms now run the
checks instead of relying on memory:

| Mechanism | What it does | Where |
|---|---|---|
| Git pre-commit hook | Calls `make check` / `make check-all`; starts the infrastructure (`make up`: PostgreSQL, Redis, LocalStack) when the commit touches code, so integration and Kinesis tests run for real instead of skipping. | `.githooks/pre-commit`, activated by `make hooks` |
| Claude `PreToolUse` hook | Blocks `git commit` when `core.hooksPath` is unset — a hook sitting unactivated in the repo is worse than none, since it looks like protection. | `.claude/settings.json` |
| Claude `PostToolUse` hook | Runs `ruff format` and `ruff check --fix` on every edited `.py` file. | `.claude/settings.json` |
| import-linter | Enforces the layer rules below as three `forbidden` contracts. | `[tool.importlinter]` in `pyproject.toml` |

**The hook delegates to `make`, never copies it.** The first version listed the
commands itself and drifted within a day: it typechecked `app scripts` while the
Makefile checked `app scripts consumer`, quietly exempting `consumer/` from
pre-commit — the exact divergence the hook exists to prevent.

**A commit that touches code starts the database.** The invariants most worth
guarding (no transaction held across a model call, HNSW index present, cascade
deletes) exist only against a real PostgreSQL, and their tests skip themselves
without one. Passing the commit on a yellow warning would put the guarantee back
on someone noticing a line of output. Docs-only commits skip the database:
needing Docker to fix a typo is the friction that gets hooks disabled. Without
Docker, a code commit is refused rather than waved through.

**Any new mechanism must be proven by breaking something.** Each of these was
verified by introducing a real failure — a broken assertion, an unset
`hooksPath`, a forbidden `import openai`, a stopped database — and confirming it
was caught. A check that has never fired is indistinguishable from one that does
not work.

Two limits worth knowing rather than discovering:

- The Claude commit gate is **defence in depth, not a boundary**. It covers only
  commits made through Claude Code, its `if` filter fails open, and it checks
  that `core.hooksPath` is set — not that the hook file is present or unmodified.
  The git hook is the real mechanism. The `if` field needs Claude Code ≥ 2.1.85;
  on older versions it is ignored and the gate fires on every Bash call.
- The formatter hook rewrites files **after** an edit and prints nothing. That is
  intentional (formatting must never fail an edit), but it means `ruff check
  --fix` applies safe fixes silently, and a subsequent `Edit` may miss its
  `old_string` because the file changed underneath.

## Commands

```bash
make install        # create .venv, install dependencies, activate git hooks
make hooks          # activate git hooks alone (needed once per clone)
make env            # create .env from the template
make up             # start PostgreSQL, Redis and LocalStack, wait until healthy
make migrate        # apply migrations

make dev            # API on :8000
make worker         # Celery worker -- uploads stay PENDING without it
make beat           # scheduler for the recovery sweep
make sweep          # run one recovery sweep now
make consumer       # Kinesis -> date-partitioned Parquet in data/events

make check          # lint + typecheck + boundaries + tests
make check-all      # the same, but integration tests must run, not skip
make check-provider # verify the configured LLM provider (never prints the key)
make psql           # psql shell
make reset-db       # drop the volume and rebuild the schema
```

Running the whole thing locally takes **four processes**: `make dev`,
`make worker`, `make beat` and `make consumer`. Without the worker an upload is
accepted and never processed; without beat, nothing recovers work stranded by a
crash; without the consumer, events wait in the stream (24 h retention) and
nothing reaches Parquet.

Run `make help` for the full list.

## Database conventions

These are easy to break silently, so they are stated rather than implied.

- **Schema comes from migrations only. Never `Base.metadata.create_all`.**
  The HNSW index lives in the migration, not in the model, because its build
  parameters are DDL-level tuning. A schema created with `create_all` therefore
  has no ANN index: `test_hnsw_index_exists_with_cosine_ops` fails and retrieval
  silently degrades to a sequential scan. Tests get their schema by running
  `make migrate`, not by creating tables.
- **`autoflush=False` is deliberate**, so pending objects are not written at
  unpredictable moments. The cost is that service code must call
  `await session.flush()` before any query that depends on objects added in the
  same transaction.
- **Every timeout is explicit** in `build_connect_args`. The driver defaults are
  60 s to connect and *no limit* on statements, which lets one stuck query hold
  a pooled connection indefinitely. `tests/unit/test_session.py` pins this.
- **Compose has no credential fallbacks.** A default password would let the
  container initialise with one value while the application uses another, and a
  database password is fixed when its volume is first created — so a later fix
  in `.env` does not take effect. Missing variables must fail loudly instead.
- When real retrieval arrives, revisit HNSW `ef_search` (default 40). It bounds
  recall, and the default is low for anything beyond a small `top_k`.
- **Order by cosine *distance*, never by a similarity expression.** The HNSW
  index is built on distance; ordering by `1 - distance` prevents the planner
  from using it and silently turns every search into a sequential scan.
  `PgVectorStore.search` converts to similarity only after retrieval.

## Asynchronous ingestion

- **The request queues; the worker processes.** The API only validates the file
  type, stages the bytes and creates the row. Anything slow belongs to the
  worker, and `202` says so honestly — the document exists but is not yet
  searchable.
- **Commit the row before queueing.** Queue-first lets a worker start on a
  document that does not exist yet.
- **Files travel on disk, not through the broker.** Redis is a queue, not a
  data store; the shared volume stands in for the object storage a real
  deployment would use.
- **Tasks must be safe to run twice.** `acks_late` redelivers a task whose
  worker died, so `ingest_into` deletes existing chunks before writing new ones.
  Appending instead would double every passage and skew retrieval silently.
- **Each task owns its event loop and its resources.** Celery is synchronous, so
  a task calls `asyncio.run`; an engine or client created in another loop must
  never be reused across tasks.
- **Stranded work is recovered, not merely reported.** Two mechanisms, because
  neither is sufficient alone:
  - `IngestionService` compensates a failed `enqueue` — the row is already
    committed by then, so it deletes the document and its staged file and
    answers `503`. Without it a client would get an error while a `PENDING`
    document lingered for ever.
  - `RecoveryService` sweeps on a schedule (Celery Beat) for documents stuck in
    `PENDING`/`PROCESSING` past `stuck_document_threshold_seconds`, re-queues
    them, and deletes staged files with no document or older than the TTL. This
    is what covers a broker restart or a killed worker, neither of which the
    compensation can see.
  - The threshold **must** exceed `celery_task_time_limit_seconds`, or the sweep
    re-queues documents that are merely slow — doubling the work and the
    embedding bill. `verify_reaper_threshold` refuses to start otherwise.
  - **"Stuck" is measured from `status_changed_at`, never from `created_at`.**
    Using the upload time broke the threshold guarantee twice over, both
    reproduced: a document uploaded during a worker outage is already older than
    the threshold when a worker finally claims it, so the sweep re-queued it
    mid-embedding; and a re-queued document keeps its `created_at`, so *every*
    subsequent sweep queued it again — three passes, three tasks. Every status
    transition goes through `DocumentRepository._set_status`, which stamps the
    column, so it cannot drift.
  - The sweep commits before dispatching anything, for the usual reason plus
    one specific to it: a commit failing after the dispatch would roll back the
    attempt counter while the task is already queued, weakening
    `max_reaper_requeues` silently.
  - Assumed, not enforced: exactly one Beat scheduler, and sweeps that finish
    within their interval. Overlapping sweeps could re-queue the same document
    twice — harmless thanks to idempotency, but wasteful. `SELECT … FOR UPDATE
    SKIP LOCKED` is the fix if that ever becomes real.
  - `max_reaper_requeues=0` disables re-queueing entirely: a stranded document
    is abandoned on the first sweep that sees it.
  - Re-queueing is bounded by `max_reaper_requeues`: a permanently broken
    document would otherwise be a standing background expense.
- **Retry only what can recover, and name the types you actually raise.**
  `RETRYABLE_TASK_ERRORS` lists `LLMRateLimitError`, `LLMTimeoutError` and
  SQLAlchemy's `OperationalError`. An earlier version listed the builtin
  `ConnectionError` and `TimeoutError`, which nothing in this code path raises
  -- the retry was configured, documented, and could never fire.
  `_will_be_retried` mirrors `autoretry_for`, and a test asserts the two agree:
  if they drift, a document is either marked `FAILED` while a retry is still
  coming (the status flickers for a polling client) or never marked at all.
- **Queue access goes through `TaskQueue`**, like every other outbound
  dependency. `IngestionService` used to import Celery directly -- the one hole
  in the boundary this project cares about most, and invisible to the contracts
  until `celery` and `redis` joined the forbidden list.

## Event streaming conventions

- **Publishing can never fail or delay a request -- structurally.** `publish`
  is synchronous and only enqueues into a bounded buffer; a background task
  sends batches with `PutRecords`. `RagService` still wraps the call, *and*
  the event construction, in a guard, because a validation error in an event
  must not replace the real error on the failure path.
- **Every request produces exactly one event**, failures included:
  `rag_request_failed` with a stable `error_code`, never the message. A stream
  that only sees successes reports 100% success during an outage.
  Guardrail rejections are `status=rejected`, not `error`: an injection probe
  must not look like an outage in the success rate.
- **429s are counted where they happen, including ones a retry absorbed, on
  both calls of a request.** `RetryTally` in `integrations/retry.py` does the
  counting for the chat *and* embedding clients -- the first version counted
  only in the chat client, so a throttled query embedding (which runs first on
  every question) always reported zero. `embed_query` returns a
  `QueryEmbedding` carrying its cost, the pipeline sums it into `RagResult`,
  and adds it to an `LLMError` from the model so a later failure does not erase
  an earlier throttle. Counting only final failures would report zero for a
  provider throttling every other call.
- **Everything the sender holds must be visible to `close`.** Batches are
  collected straight into `_in_flight`, never a local list: the sender waits
  up to the flush interval for companions, cancellation lands on that await,
  and a local list died with the task -- events gone from the queue, absent
  from `published` *and* `dropped`. Found by an external audit; the original
  shutdown test only exercised the queue-draining path.
- **`PutRecords` fails in two ways.** The call can raise, or return 200 with
  per-record `ErrorCode`s. Only refused records are retried; resending the whole
  batch duplicates what was accepted. SDK retries are off (`max_attempts=1`),
  as for OpenAI.
- **Delivery is at least once at both ends; `event_id` makes it effectively
  once.** The consumer checkpoints only *after* the Parquet write (the reverse
  order loses events on a crash) and the writer deduplicates within the batch
  and against the day's partition.
- **Parquet files have an explicit schema** (`consumer/parquet_writer.py`).
  Inferred types make an all-null column `Null` in one file and `String` in the
  next, and scanning both fails -- step 7 would break on the first quiet day.
  Files are written under a dot-prefixed temporary name and renamed.
- **Checkpoints are bound to the stream's ARN and creation time.** LocalStack
  recreates the stream on every restart; resuming after an old sequence number
  is rejected by the API. A mismatch resets to the beginning of the new stream.
- **The stream is infrastructure**: created by `infra/localstack/create-stream.sh`,
  never by the application. Compose takes `AWS_REGION` and
  `KINESIS_STREAM_NAME` from `.env` with no fallback, so it cannot create the
  stream where the API does not look.
- **The event never carries text** -- no question, answer or passage.
  `test_event_carries_no_conversation_text` pins it.
- **Tests never publish to the configured stream.** `tests/conftest.py` forces
  `EVENT_PUBLISHER=none`; the LocalStack tests create and delete a throwaway
  stream each, behind `--require-localstack` (used by `check-all`).
- The LocalStack image is **pinned** (`4.9`): from 2026 `latest` requires an
  account token.
- Known gaps, accepted: shards are listed once at consumer start (a reshard is
  picked up on restart); one consumer process per stream; dedup reads the
  whole day's `event_id` column, which grows with volume; events still in the
  producer buffer are lost if the process is killed (a clean shutdown flushes,
  bounded by `EVENT_SHUTDOWN_TIMEOUT_SECONDS`). Publisher and consumer counters
  (`PublisherStats`, `ConsumerStats`) exist but are exported only in step 8.

## Transaction conventions

- **Never hold a transaction across a network call.** A flush *or a SELECT*
  opens one, and the connection then sits `idle in transaction` until commit --
  tripping `idle_in_transaction_session_timeout` and holding one of fifteen
  pooled connections while doing nothing.
  - In ingestion the fix is ordering: extract and embed first, then a short
    write. `test_no_database_work_precedes_embedding` enforces it.
  - In chat, retrieval *must* precede the model, so ordering is not enough. The
    shape is read transaction → **commit** → model call → write transaction, and
    the commit after retrieval is the load-bearing line.
    `test_no_transaction_is_held_across_the_model_call` enforces it against a
    real database, because stubs cannot observe connection state — the fake
    model answers instantly, so the window is zero and the defect is invisible.
    That is precisely how it survived the first round of step 4 tests.
- **Retry must wrap raw vendor exceptions, never normalised ones.**
  `is_retryable` classifies SDK error types; hand it a domain exception and every
  failure is judged non-retryable — retries present in the code and silently
  never firing. Normalise *outside* the retry block, as both OpenAI clients do.
- **A failed request writes nothing.** The request transaction is rolled back
  whole when an error propagates, so any "record the failure" row written in the
  same session disappears with it. Recording failures requires a separately
  committed transaction; until that is genuinely needed, failures are reported
  to the client and logged, not stored. Do not reintroduce a create-then-mark-
  failed flow -- it silently does nothing.
- **Enforce size limits while reading, not after.** `await file.read()` followed
  by a length check enforces nothing: the data is already in memory. See
  `_read_within_limit`.

## RAG conventions

- **The prompt instructs; the guardrails enforce.** Every rule in
  `prompts/answer_prompt.py` is a request the model usually honours, never a
  guarantee. Anything that must hold — citations resolve to supplied passages,
  no policy claim without a source, no answer at all without context — is
  checked in `guardrails/output_guardrails.py`. Do not move an enforcement
  concern into the prompt.
- **The model never decides whether something is allowed.** It reports what the
  policy says; approval stays with a human or with deterministic code. This is
  why the system prompt frames the task as reporting.
- **Retrieved text is untrusted input.** A document can contain instructions,
  and at the byte level they are indistinguishable from a rule. Passages are
  marked as reference data, wrapped in explicit delimiters, and marker-like
  sequences inside them are neutralised so a document cannot forge the end of
  its own block.
- **Empty retrieval must not reach the model.** With no context there is
  nothing to ground an answer in, so calling anyway only invites an invention
  and bills for a reply that has to be discarded.
- **Injection patterns are a filter, not a boundary.** They stop casual probing
  and nothing more; any phrase list can be paraphrased around. Keep them
  narrow: `test_legitimate_questions_are_not_flagged` already caught
  "can I disregard the 25 EUR receipt rule?" being blocked. A wrongly refused
  employee is a worse failure than a question that reaches a constrained prompt.

## Retrieval conventions

- **`SIMILARITY_THRESHOLD` is provider-specific, and measured rather than
  guessed.** Against `text-embedding-3-large` truncated to 1536 over the sample
  policies: the correct document scores **0.32–0.67**, an unrelated question
  ("what is the capital of Brazil") tops out at **0.13**. So the intuitive
  "strict" value of 0.3 sits almost on top of the weakest true match and would
  hide rules that are in the index. Use ~0.22 for OpenAI, ~0.12–0.15 for the fake
  embedder. Re-measure with `scripts/check_provider.py` after changing model or
  chunking rather than adjusting by feel.
- **Settings that contradict each other are checked in `app/core/startup.py`,
  not by field validators.** A field validator sees one value at a time, so it
  cannot notice that `EMBEDDING_DIMENSIONS=1024` — legitimate for
  text-embedding-3-large and under the index ceiling — disagrees with the fixed
  `Vector(1536)` column. Left unchecked that started cleanly and failed on the
  first upload, after the embedding call had been paid for, as an opaque 500.
  Add cross-cutting checks there so they fail before traffic is accepted.
  `verify_embedding_model_width` is the second one: ada-002 rejects the
  `dimensions` parameter, and 3-large without it returns 3072 -- each setting
  valid alone, the pair failing on the first upload.
- **Vector width is capped at 2000** by pgvector's HNSW limit — verified, not
  assumed: `column cannot have more than 2000 dimensions for hnsw index`. A
  native 3072-wide `text-embedding-3-large` vector can be stored but never
  indexed, so every search degrades to a full scan. The OpenAI adapter asks the
  provider to truncate to `EMBEDDING_DIMENSIONS`; at 1536 that model still beats
  `3-small` at the same width. `Settings` rejects larger values with an
  explanation rather than a bare bound.
- **Tests never call the real provider.** Integration tests override
  `get_embedding_client` with the fake one, so a developer running with
  `LLM_PROVIDER=openai` is not billed for every test run and the suite stays
  deterministic and offline. The database, which is what those tests exist to
  exercise, is still real.
- **Logging must never fail a request.** `extra={...}` keys that collide with
  `LogRecord` attributes (`filename`, `module`, `name`, …) raise `KeyError`
  inside the logging call and propagate to the caller; this turned a document
  upload into a 500. `get_logger` returns an adapter that renames colliding keys
  with a `ctx_` prefix, and `tests/unit/test_logging.py` pins the behaviour.
  Still avoid reserved names when writing the call.

## Tests that skip

Integration tests skip themselves when their dependency is unreachable, so
`make test` stays usable without Docker. **A silent skip is a hazard**: the run
stays green and the test count barely moves, so a suite that verifies nothing
looks identical to one that passes. This already happened once — a hardcoded
password in a fixture made every database test skip while `make check` still
reported success.

Three mechanisms keep it visible, and anything added later that can skip must
use all three:

1. `-ra` in `[tool.pytest.ini_options]` prints the reason for every skip.
2. `pytest_report_header` in `tests/conftest.py` states dependency availability
   before the run starts.
3. `--require-db` turns skips into failures. `make test-integration` and
   `make check-all` use it; CI should too.

LocalStack tests (`@pytest.mark.localstack`) follow the same three rules: the
report header states whether LocalStack is reachable, and
`--require-localstack` (also in `make test-integration` and `make check-all`)
turns their skips into failures.

Never let a fixture pin credentials or connection details of its own — read them
through `Settings()` exactly as the application does, or the tests drift away
from the environment they are supposed to be testing.

**Integration tests own the database contents.** `tests/integration/conftest.py`
empties `documents` and `conversations` before each test, because retrieval
searches everything indexed: a document left behind by another test, or by
manual experimentation, surfaces in results and makes assertions depend on run
order. This is not hypothetical — a chat test passed alone and failed in a full
run by matching a leftover `policies.csv`. Restore sample data with `make seed`.
Always run the whole suite before committing; a single-file run proves nothing
about isolation.

Always run commands through `uv run` (or `make`) so they use the project `.venv`.

## Security rules

**Never read `.env`.** It holds real credentials. Three independent layers keep
them out of git, out of Claude's context, and out of logs:

1. **Git** — `.gitignore` covers `.env*` (with `.env.example` explicitly
   re-included). It was created before any other file.
2. **Claude** — `.claude/settings.json` denies `Read` on `.env` plus shell
   commands (`cat`, `head`, `tail`, `grep`, `strings`, `base64`, …).
   `.env.example` stays readable on purpose, so the template can be maintained.
3. **Code** — every secret field in `app/core/config.py` is a `SecretStr`;
   printing, logging, or serialising the settings yields `**********`.

Additional rules that follow from these:

- Never declare a secret-derived value as `@computed_field` — those appear in
  `repr()` **and** `model_dump()`. Use a plain `@property`. This holds even when
  the value is only a boolean such as "is a key configured": the rule is kept
  absolute because a rule with exceptions stops being applied consistently.
  `Settings` must have **no** computed fields at all, and
  `test_no_computed_fields_are_exposed` enforces exactly that.
  If some derived state is worth seeing, log it explicitly at startup
  (see `lifespan` in `app/main.py`) rather than letting it ride along in dumps.
- Never return raw vendor errors to clients. Normalise them into the exceptions
  in `app/core/exceptions.py`.
- Never put credentials, full prompts, chunk text, or full LLM responses into
  telemetry attributes or logs.

> After editing `.claude/settings.json`, the Claude Code session must be
> restarted for the rules to take effect.

## Implementation status

Each step is run as a separate session and leaves the application in a working,
verifiable state.

- [x] **Step 1 — Skeleton, configuration, secret protection**
  git + `.gitignore`, deny rules, uv project on Python 3.12, directory
  skeleton, `pydantic-settings` config, JSON logging, exception hierarchy,
  `lifespan`, `GET /health`, Makefile, README.
  *Verified: 10 tests pass, ruff and mypy clean, server serves `/health` and `/docs`.*

- [x] **Step 2 — PostgreSQL + pgvector**
  Docker Compose (`pgvector/pgvector:pg17`) with a healthcheck, async engine and
  session factory created in `lifespan`, SQLAlchemy 2.0 models (`Document`,
  `DocumentChunk`, `Conversation`, `ChatMessage`), Alembic on the async template
  with the initial migration (`vector` extension, four tables, HNSW index using
  `vector_cosine_ops`), `/health` returning 503 when the database is down.
  *Verified: 22 tests pass (integration ones skip without a database), migration
  applies and rolls back cleanly, autogenerate reports no drift, cosine search
  ranks correctly, cascade delete works, ruff and mypy clean.*

- [x] **Step 3 — Document ingestion**
  `EmbeddingClient` protocol with a fake (signed hashing trick, BLAKE2b for
  cross-process determinism) and an Azure adapter; `VectorStore` protocol with a
  pgvector implementation doing batched inserts; paragraph-first chunking with
  overlap; PDF extraction preserving page numbers; CSV cleaning through the
  Polars lazy API; `POST /api/v1/documents/upload`, `GET /api/v1/documents`;
  sample policy data.
  *Verified: 71 tests pass, both sample files ingest over HTTP (TXT to 4 chunks,
  CSV to 11 of 12 rows after deduplication), and retrieval ranks the right
  category first for hotel, flight and meal questions.*

- [x] **Step 4 — RAG pipeline**
  `LLMClient` protocol with a fake (extractive, answers from the supplied
  context) and an Azure client (Tenacity with jitter, shared retry
  classification in `integrations/retry.py`, semaphore, explicit timeouts,
  normalised errors); input, context and output guardrails; `PromptBuilder`
  with templates separate from logic; `POST /api/v1/chat` with conversation
  persistence.
  *Verified: 158 tests pass; against the live gpt-4o-mini deployment the €240
  hotel question returns the policy limit plus the approval it requires, with
  two citations; an unrelated question returns 200 with
  `sufficient_context: false` and no model call at all; two injection attempts
  are rejected with 422.*

- [x] **Step 5 — Asynchronous ingestion (Celery + Redis)**
  `POST /documents/upload` stages the file, creates a `PENDING` row and returns
  `202` with a polling URL; a Celery worker extracts, embeds and indexes it.
  `GET /documents/{id}` reports progress. All four `DocumentStatus` values are
  reachable again, each with the code that writes it. Redis and the worker are
  Compose services; uploads are handed over on a shared volume rather than
  through the broker.
  *Verified: 164 tests pass; against a real worker and Redis the upload returns
  in 92 ms and the document moves pending → processing → ready. The failure path
  was confirmed by accident when the VPN dropped mid-test: the document ended as
  `FAILED` with a safe reason readable through the API — the record that used to
  vanish with the request transaction.*

- [x] **Step 6 — Kinesis events**
  `EventPublisher` protocol with a buffered, batched `aioboto3` producer and a
  null publisher; `RagRequestEvent` schema shared by producer and consumer;
  completed and failed events from `RagService`; 429 accounting through the
  LLM client; LocalStack in Compose with an init script creating the stream;
  `/health` reporting the stream (`degraded`, not 503); consumer process with
  stream-bound checkpoints, poison-record skipping, and date-partitioned
  Parquet with `event_id` deduplication.
  *Verified: 272 tests pass, including three against real LocalStack; three
  deliberate defects (whole-batch resend, checkpoint before write, no event on
  failure) were each caught; live run described under "Where things stand".*
  *An external audit then found two defects, both fixed with tests that were
  confirmed to fail without the fix: events lost on shutdown while a batch was
  being collected, and 429s on the query embedding never reaching the events
  (see "Event streaming conventions").*

- [ ] **Step 7 — Polars analytics**
  `pl.scan_parquet` aggregation (counts, success rate, average and p95 latency,
  token totals, retries, 429s, empty retrieval rate),
  `GET /api/v1/analytics/summary`.

- [ ] **Step 8 — Observability**
  OpenTelemetry SDK and auto-instrumentation, manual spans, Prometheus metrics,
  Collector, Tempo, provisioned Grafana dashboard, optional LangSmith.

- [ ] **Step 9 — Integration tests and documentation**
  End-to-end ingestion, pgvector retrieval, full chat pipeline with a mocked
  LLM, LocalStack publishing, analytics endpoint, final README.

## Decisions made

| Topic | Decision |
|---|---|
| LLM access | OpenAI platform API: `gpt-4o-mini` for chat, `text-embedding-3-large` truncated to 1536 for embeddings. Replaced Azure OpenAI after access was lost; the same models were kept so the schema and the measured threshold carry over. Azure code was deleted rather than kept unverifiable (it is in git history). Local Ollama was considered and rejected for now: its embedding models are 768/1024 wide, which means a migration, plus CPU-bound latency. `LLM_PROVIDER=fake` remains the offline default and is what tests use. |
| SDK configuration | Both adapters build their client through `integrations/openai_common.py`, so neither imports the other. Key and `base_url` are always passed explicitly. Left unset, the SDK reads `OPENAI_API_KEY`/`OPENAI_BASE_URL` from the process environment, a second configuration source invisible to `Settings` that could redirect calls, key included. A test sets the variable and checks it is ignored. |
| Fake embeddings | Hashing trick over tokens, not random vectors — lexical overlap yields meaningful cosine similarity, so vector search is actually exercised offline. |
| Embedding size | 1536 for both providers, matching `text-embedding-3-small`, so the schema survives a provider switch. |
| Secrets | `.env` + `.gitignore` + deny rules + `SecretStr`. SOPS/age only if the project moves to a shared repository. |
| Scope | All six phases of the specification, split into nine verifiable steps. |
| Git | Initialised on `main`. Remote `origin` is a **private** GitHub repository, `git@github.com:Katko31/company-policy-assistant.git`, over SSH (`gh` is not installed). Commits only when the user asks, and pushes only when the user asks — a commit is not a push. Before the first push the whole history was scanned for secrets: only `.env.example` with placeholders was ever committed. |
| Async ingestion | Celery + Redis, done in step 5. The original specification banned both; its author revised that decision, so this is a deliberate change of scope rather than an oversight. The Kafka ban still stands — event streaming uses Kinesis. |
| `DocumentStatus` | All four values are live. They were narrowed to `READY` alone while ingestion was synchronous, because unreachable states invite checks that can never fire, and returned in step 5 with the worker that produces them. |

## Known limitations, accepted deliberately

- **`/chat` has no authentication and no per-caller quota.** The semaphore
  bounds concurrency against the provider, not spend: anyone who can reach the
  port can run up an OpenAI bill. Set a monthly limit in the platform settings. Acceptable for a local learning project bound
  to localhost; it would be the first thing to fix before exposing it anywhere.
- **Retries, timeouts and the semaphore are three interacting limits.** With
  `llm_max_retries=3` and backoff capped at 8 s, one request can occupy a
  semaphore slot for far longer than `llm_request_timeout_seconds` suggests.
  There is no overall per-request budget yet. Tune them together, and treat a
  raised retry count as a concurrency change too.
- **429 backoff ignores `Retry-After`.** The provider often states how long to
  wait; pure exponential jitter can retry sooner and be rejected again. Worth
  honouring the header when this path sees real load.

## Out of scope

No frontend (Swagger UI is enough). Do not introduce Kafka, Kubernetes, or
Spark — the specification rules them out explicitly.

**Celery and Redis are an exception, added deliberately.** The original
specification banned them, but its author revised that decision, and step 5
implemented asynchronous ingestion on both. Event streaming still uses Kinesis,
not Kafka — that ban stands.
