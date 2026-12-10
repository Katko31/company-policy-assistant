# Core conventions: settings, startup checks, logging

- **Every secret is a `SecretStr`.** `Settings` has **no** `@computed_field` at
  all — those appear in `repr()` and `model_dump()`, and the rule is absolute
  even for a boolean like "is a key configured". Use a plain `@property`;
  `test_no_computed_fields_are_exposed` enforces it. Derived state worth seeing
  is logged explicitly in `lifespan` (`app/main.py`).
- **Settings that contradict each other are checked in `startup.py`, not field
  validators**, which see one value at a time. Examples:
  `EMBEDDING_DIMENSIONS=1024` vs the fixed `Vector(1536)` column;
  `verify_embedding_model_width` (ada-002 rejects `dimensions`, 3-large without
  it returns 3072); `verify_reaper_threshold`. Add new cross-cutting checks
  there so they fail before traffic is accepted.
- **Logging must never fail a request.** `extra` keys colliding with
  `LogRecord` attributes (`filename`, `module`, `name`, …) raise `KeyError`.
  `get_logger` returns an adapter that renames them with a `ctx_` prefix
  (`tests/unit/test_logging.py`); still avoid reserved names.
- Never put credentials, full prompts, chunk text or full LLM responses into
  logs or telemetry attributes.
- **Every error leaves as `ErrorResponse`** (`app/schemas/errors.py`):
  `register_exception_handlers` also replaces FastAPI's request-validation and
  Starlette's HTTP handlers, whose bodies echo the input. Routes declare each
  failure status with `app.api.responses.error_responses`, 422 included
  whenever they take parameters, and 400 whenever they take a body (FastAPI
  answers an undecodable body with 400 before validation);
  `tests/unit/test_openapi_errors.py` enforces it, because the frontend's
  types are generated from that declaration.
- **The frontend is served by `app/api/frontend.py`: `GET /` and `/assets`
  only, never a catch-all mount at `/`** — a mount matches every path fully
  and stole a wrong-method request from its API route (405 without `Allow`).

## Telemetry (`telemetry.py`)

- **Business code uses `opentelemetry-api` only** (`trace.get_tracer`,
  `metrics.get_meter`); it is a no-op until a provider is installed. The SDK,
  exporters and instrumentations live in `telemetry.py` and the composition
  roots. ruff `TID251` enforces it (import-linter cannot: it rejects
  subpackages of external packages); per-file exemptions are in `pyproject.toml`.
- **Off by default** (`OTEL_ENABLED=false`); `tests/conftest.py` forces it off
  so a `.env` cannot install real exporters during a test run. Tests use
  in-memory providers passed in explicitly, never the globals.
- **Installed for the life of the process.** The globals accept one provider;
  `setup_telemetry` returns the installed handle on a second call. So the
  API's lifespan only **flushes** on exit, never shuts down: a shut-down
  provider cannot be replaced, and a second lifespan in the same process
  exported nothing. Shutdown happens at process exit (the handle's `atexit`
  hook; the SDK's own are off) or on `worker_process_shutdown`. **Shutdown
  starts no thread**: at interpreter exit Python 3.12 refuses to (also in
  `threading._register_atexit`), and a hook that tried exported nothing while
  the process still exited 0. It bounds the SDK's own worker threads instead
  (`_BoundedBatchSpanProcessor`); a subprocess test exits for real. After a
  shutdown, `setup_telemetry` returns a disabled handle, never the dead one.
  Only the FastAPI middleware is added in `create_app`, because it cannot be
  added later.
- **Never fails or delays a request.** Export runs on background threads,
  each attempt bounded by `OTEL_EXPORT_TIMEOUT_SECONDS`; a Collector that is
  down costs lost telemetry and exporter warnings.
- **Flush and shutdown are bounded by the handle, not the SDK.**
  `BatchSpanProcessor.force_flush` ignores its timeout and exports the whole
  queue, one exporter timeout per batch (opentelemetry-python#4568). The
  handle runs each provider on its own daemon thread and stops waiting at the
  deadline; one provider failing does not stop the other. A `force_flush`
  that returns False counts as a failure.
- **`setup_telemetry` validates `OTLP_ENDPOINT` itself**, so the worker, beat
  and consumer check it as the API does. Credentials in the URL are refused;
  the address is logged as `scheme://host:port` only (`safe_otlp_endpoint`),
  and errors never quote it.
- **SQL is traced by patching `sqlalchemy.ext.asyncio.create_async_engine`**,
  so `app/db/session.py` calls it through the module. Importing it by name
  would keep the unpatched function and silently untrace every query
  (`test_engines_are_built_through_the_patchable_module`).
- Log lines carry `trace_id`/`span_id` only inside a recording span.
- **Attributes and metric labels never carry text** (question, prompt, chunk,
  answer, file name) and labels have bounded cardinality: no `request_id`,
  no `document_id`.
- **Every exported span passes `SanitizingSpanExporter`**, because the library
  instrumentations do record text: FastAPI puts the query string in
  `http.url` and the exception message and stack trace in an event; Celery
  and SQLAlchemy put `str(exc)` in the status description (a database error
  quotes the row); Celery records `str(reason)` for a retry; FastAPI records
  the raw path (a file name where an id belongs, anything on a 404), the
  User-Agent, the Host header and the client address; a propagated
  `tracestate` rides in the span context. The exporter strips URL queries and
  credentials, drops those fields and `tracestate`, and on server spans the
  raw path, host and client address, keeping `http.route`, the method, the
  status code, the exception type and the trace ids. Tests check the
  serialized OTLP message, not a list of fields: a list once skipped the
  context.
- **The span exporter never sees metrics.** The HTTP server metrics are cut
  to `HTTP_METRIC_LABELS` by a View (`metric_views()`), because the Host
  header became the `http_host`/`http_server_name` labels: a new series per
  Host a caller sends. The View's labels do not cover exemplars: the SDK keeps
  every dropped attribute on them as `filtered_attributes` and exports it, so
  the View also wraps the exemplar reservoir (`_AllowlistedExemplars`). Test
  meter providers use the same views; the test samples traces, without which
  no exemplar exists and the check proves nothing.
- **Only `traceparent` crosses a process boundary** (`TraceparentOnlyPropagator`,
  installed by `setup_telemetry`). The default propagators took `tracestate`
  and `baggage` from the request and wrote them into every outgoing call --
  to the model provider, before any span was exported, so the exporter's
  cleaning could not help. Ids and flags still link the API to the worker.
  Not addressed: an inbound `traceparent` with the sampled flag off still
  makes that request unsampled. Also outside the sanitizer: Celery logs a
  failed task's exception message in its own error log; our tasks raise
  normalised errors, so this is narrow. One choke point covers instrumentations added later;
  `test_*_spans_carry_no_text` run FastAPI and Celery for real.
- **Manual spans go through `app/core/tracing.py`** (`span`, `root_span`), never
  `tracer.start_as_current_span` directly: its defaults attach `str(exc)` and a
  traceback, which can quote the question, a passage or a connection string.
  The helpers record `error.type` = `error_code` (or the class name) only.
  Guardrail rejections get the code but no ERROR status, like `success_rate`.
  A failed history write marks `conversation.store` as ERROR and only tags the
  root (`rag.conversation_stored=false`): the user still got the answer.
  `tests/unit/test_tracing.py` checks that no question or passage text reaches
  any span; it was proven by leaking on purpose.
- **Excluding a route is not enough to keep it out of traces**: its SQL still
  produces parentless `connect`/`SELECT` traces. `/health` runs its probes
  inside `untraced()`. The exclusion regex is searched in the full URL, host
  included, so it is anchored to the path: a bare `health` silenced every
  request to a host named `health-api.…`.
- **Worker telemetry starts on `worker_process_init`**, after the fork (export
  threads do not survive it); solo/thread pools get none. Beat installs its own
  on `beat_init`. Celery is instrumented in every process, so the upload trace
  continues from the API into `ingest_document`. The Kinesis sender's batches
  are traces of their own (`root_span`): they belong to no single request.

## Metrics (`metrics.py`)

- **Every instrument is defined in `metrics.py`**; code calls its `record_*`
  functions and never creates instruments of its own, so names, units and
  labels live in one file. Tests swap `_instruments` (`recorded_metrics`
  fixture), like `_tracer` for spans.
- **Chat metrics are recorded next to the event, from the same values**:
  `latency_ms` is measured once and given to both; `chat.llm.duration` and
  `llm.tokens` only when `retrieved_count > 0`, the event's `llm_latency`
  rule. `tests/unit/test_metrics.py` pins the agreement (proven by breaking).
- `chat.conversation_storage_failures` exists because those requests are
  `status=success` (`error_code=conversation_storage_error`) and invisible to
  `success_rate`.
- **Every counter series a process can produce starts at 0**
  (`prime_api_series` in lifespan, `prime_worker_series` on
  `worker_process_init`). `increase()` cannot see the first increment of a
  series born at 1: one storage failure read as 0, and with only errors the
  success numerator did not exist, so the success rate showed "No data" at
  0%. The chat label sets come from the `AppError` subclasses
  (`chat_outcomes`); a new outcome in the worker must join
  `INGESTION_OUTCOMES` (a test reads `app/worker.py` for it).
  Accepted limit: an increment before Prometheus' first scrape of the zero
  (within about 20 s of process start) is still invisible to `increase()`.
  For a single early failure the stored event (`conversation_storage_error`)
  is the record.
- **Component totals are read, not re-counted**: `observe_counters` turns
  `PublisherStats` / `ConsumerStats` fields into observable counters, registered
  only when telemetry is on and the component exists ("missing is not zero").
  `app` cannot import `consumer`, hence the generic `Mapping` reader.
  **The SDK keeps the first callback per name and ignores later ones**, so a
  second lifespan's publisher was never read. A repeat call switches the
  source and carries the old totals over per label set, keeping each series
  monotonic (kinesis → none → kinesis continues the kinesis series).
- Prometheus names: `chat.duration` (unit `s`) → `chat_duration_seconds_*`,
  counters gain `_total`; `job` = `service.name`. Collector ≥ 0.166 rejects
  `resource_to_telemetry_conversion` on the Prometheus exporter.

## Observability stack (`observability/`, `make up-obs`)

- Collector → Tempo (traces) and → Prometheus exporter `:8889` (metrics);
  Prometheus scrapes the Collector, never the app. Grafana is provisioned
  (datasources + dashboard), anonymous Editor, **ports bound to 127.0.0.1**.
- **The dashboard is generated**: edit `scripts/build_dashboard.py`, run
  `make dashboard`. `tests/unit/test_dashboard.py` fails when the JSON differs
  from the generator or a query names a metric the app does not export
  (Grafana shows "No data" for that, which reads as "nothing happened").
- **Exemplars live in the Collector for one export interval**, then the next
  cumulative export replaces them. The Collector scrape interval (5 s) must be
  shorter than `OTEL_METRIC_EXPORT_INTERVAL_SECONDS` (15 s) or trace links are
  lost at random; a compose test pins it.
- Prometheus 3 renders bucket bounds as floats: `le="0.0"`, never `le="0"`.
- Ratios divide by `(denominator > 0)`: no traffic is "No data", not NaN.
  Verified live: only errors 0%, only successes 100%, idle "No data".
- The HTTP metrics carry the route template as `http_target`; there is no
  `http_route` label on them, and no host label (see the View above). A `by` on a missing label is not an error, just
  one unnamed series; a test checks the labels the instrumentation emits.
- A brand-new series has no `rate` for its first sample, so a quantile panel
  stays empty until a second scrape sees it change.
- Telemetry is never a Compose dependency; with the Collector stopped, chat
  latency was unchanged (verified 2026-12-06).
- **Containers follow `OTEL_ENABLED`** (shell, then `.env`; off by default),
  and `make up-all` sets it to true. It was hardcoded, so the `full` profile
  alone exported into a Collector that was not running.
  `CONTAINER_OTLP_ENDPOINT` overrides the in-network address.
