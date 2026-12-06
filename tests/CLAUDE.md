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
  empties `documents` and `conversations` before each test and deletes staged
  uploads, because retrieval searches everything indexed. Restore samples with
  `make seed`. Always run the whole suite before committing; a single-file run
  proves nothing about isolation.
- **Tests never call the real provider.** Integration tests override
  `get_embedding_client` with the fake; the database stays real.
- **Tests never publish to the configured stream.** `conftest.py` forces
  `EVENT_PUBLISHER=none`; LocalStack tests create and delete a throwaway stream.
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
