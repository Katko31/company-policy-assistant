# Test conventions

## Tests that skip

Integration tests skip when their dependency is unreachable, so `make test`
works without Docker. **A silent skip is a hazard**: the suite stays green while
verifying nothing. Anything that can skip must use all three:

1. `-ra` in `[tool.pytest.ini_options]` prints every skip reason.
2. `pytest_report_header` in `conftest.py` states dependency availability.
3. A `--require-*` flag turns skips into failures: `--require-db`, and
   `--require-localstack` for `@pytest.mark.localstack`. `make test-integration`
   and `make check-all` use both; CI should too.

## Isolation and configuration

- **Never let a fixture pin credentials or connection details** — read them
  through `Settings()` as the application does.
- **Integration tests own the database contents.** `integration/conftest.py`
  empties `documents` and `conversations` before each test and after the last
  one, and deletes staged uploads, because retrieval searches everything
  indexed. Restore samples with `make seed`. Always run the whole suite before committing; a single-file run
  proves nothing about isolation.
- **Tests never call the real provider.** Integration tests override
  `get_embedding_client` with the fake; the database stays real. To exercise
  the production OpenAI adapters, give them an `httpx.MockTransport` through
  `http_client=` (`test_chat_provider.py`), with a key that cannot work.
- **Tests never publish to the configured stream.** `conftest.py` forces
  `EVENT_PUBLISHER=none`; LocalStack tests use the `kinesis_stream` fixture, a
  throwaway stream deleted afterwards. To run the app's own lifespan publisher
  against it, set the env and call `get_settings.cache_clear()` on both sides
  (`test_analytics_e2e.py`).
- **Staged uploads live in a temporary directory** (`TEST_UPLOAD_DIRECTORY`,
  forced in `conftest.py`), never the real `UPLOAD_STORAGE_PATH`: cleanup would
  delete a running `make dev`'s pending uploads. The production guard runs
  before *any* cleanup, unconditionally.
- **Wait for the expected result, never a fixed time.** `consume(…, records=n)`
  runs the consumer until it has read `n` records, with a timeout that fails.
- `TestClient` runs its own event loop: never hand it an async client created
  on the test's loop. Build such clients inside the app or per loop.
- Invariants that only a real database can show (transaction windows, HNSW
  index, cascades) need real-database tests — stubs hide them.

## Telemetry tests

- **Never install OpenTelemetry globals.** Build a provider with an in-memory
  exporter or reader and pass it in (`instrument_app(app, tracer_provider=…)`);
  for spans and metrics recorded by application code use the `spans` and
  `recorded_metrics` fixtures. The globals accept one provider per process.
- **A leak test checks the serialized OTLP message**, not a list of fields:
  a field list once skipped the span context, and `tracestate` leaked past it.
  Use `encode_spans` / `encode_metrics`.
- **Make sure the thing under test happened.** Exemplars exist only inside a
  sampled span; a Celery or httpx test must assert spans or requests were
  produced. Each such test asserts it before checking for the leak.
- Meter providers in tests use `metric_views()`, as production does.
- The global propagator lives in `opentelemetry.propagate._HTTP_TEXT_FORMAT`;
  patching `propagator` instead silently changes nothing.
