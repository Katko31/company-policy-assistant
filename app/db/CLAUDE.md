# Database and transaction conventions

Easy to break silently, so stated rather than implied.

## Schema and session

- **Schema comes from migrations only. Never `Base.metadata.create_all`.** The
  HNSW index lives in the migration (its build parameters are DDL tuning), so a
  `create_all` schema has no ANN index: `test_hnsw_index_exists_with_cosine_ops`
  fails and retrieval degrades to a sequential scan. Tests get their schema
  from `make migrate`.
- **`autoflush=False` is deliberate.** Service code must `await session.flush()`
  before any query that depends on objects added in the same transaction.
- **Every timeout is explicit** in `build_connect_args`. Driver defaults are
  60 s to connect and no statement limit. `tests/unit/test_session.py` pins it.
- **Compose has no credential fallbacks.** A default password would initialise
  the volume with one value while the app uses another, and a later `.env` fix
  does not take effect. Missing variables must fail loudly.
- **Order by cosine *distance*, never by a similarity expression.** The HNSW
  index is built on distance; `1 - distance` in ORDER BY forces a sequential
  scan. `PgVectorStore.search` converts to similarity after retrieval.
- Revisit HNSW `ef_search` (default 40) when `top_k` grows — it bounds recall.

## Transactions

- **Never hold a transaction across a network call.** A flush *or a SELECT*
  opens one; the connection then sits `idle in transaction`, trips
  `idle_in_transaction_session_timeout` and holds one of fifteen pooled
  connections.
  - Ingestion: extract and embed first, then a short write.
    `test_no_database_work_precedes_embedding` enforces it.
  - Chat: read transaction → **commit** → model call → write transaction. The
    commit after retrieval is load-bearing.
    `test_no_transaction_is_held_across_the_model_call` enforces it against a
    real database — stubs answer instantly and cannot observe the window.
- **A failed request writes nothing.** The request transaction rolls back whole,
  so a "record the failure" row in the same session vanishes. Recording failures
  needs a separately committed transaction; until then failures are reported
  and logged, not stored. Do not reintroduce create-then-mark-failed.
- **Enforce size limits while reading, not after** — see `_read_within_limit`.
