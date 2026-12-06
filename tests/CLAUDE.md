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
