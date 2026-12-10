# Integration conventions: providers, retries, event producer

Business logic depends on the protocols in `*/base.py`; only this package
imports OpenAI, AWS, Celery or Redis SDKs.

## OpenAI clients

- Both adapters build their client through `openai_common.py`, so neither
  imports the other. Key and `base_url` are always passed explicitly — left
  unset, the SDK reads `OPENAI_API_KEY`/`OPENAI_BASE_URL` from the environment,
  a second config source that could redirect calls. A test pins this.
- The embedding adapter asks the provider to truncate to `EMBEDDING_DIMENSIONS`
  (capped at 2000 by pgvector HNSW; 1536 in use).
- Fake embeddings use the hashing trick (BLAKE2b), not random vectors, so vector
  search is actually exercised offline.
- Never return raw vendor errors; normalise into `app/core/exceptions.py`.

## Retries

- **Retry wraps raw vendor exceptions, never normalised ones.** `is_retryable`
  classifies SDK types; given a domain exception it judges everything
  non-retryable. Normalise *outside* the retry block.
- **429s are counted where they happen, including retried ones, on both calls.**
  `RetryTally` (`retry.py`) counts for chat *and* embeddings. `embed_query`
  returns a `QueryEmbedding` carrying its cost; the pipeline sums it into
  `RagResult` and adds it to an `LLMError`, so a later failure does not erase an
  earlier throttle.
- SDK-level retries are off (`max_attempts=1` for boto, same for OpenAI);
  Tenacity owns retrying.

## Event producer (`streaming/`)

- **Publishing can never fail or delay a request — structurally.** `publish` is
  synchronous and only enqueues into a bounded buffer; a background task sends
  `PutRecords` batches.
- **Everything the sender holds must be visible to `close`.** Batches are
  collected straight into `_in_flight`, never a local list — cancellation lands
  on the flush-interval await and a local list dies with the task.
- **`PutRecords` fails two ways:** it raises, or returns 200 with per-record
  `ErrorCode`s. Retry only refused records; resending the batch duplicates.
- **The stream is infrastructure**, created by Terraform (`infra/terraform`,
  see `infra/CLAUDE.md`), never by the application. Compose passes
  `AWS_REGION` and `KINESIS_STREAM_NAME` from `.env` with no fallback, so it
  cannot create the stream where the API does not look.
- An unreachable stream makes `/health` report `degraded` with 200, not 503.
- The LocalStack image is **pinned** (`4.9`): from 2026 `latest` requires an
  account token.
- Known gap: events still in the buffer are lost if the process is killed (clean
  shutdown flushes, bounded by `EVENT_SHUTDOWN_TIMEOUT_SECONDS`).
- `PublisherStats` is exported as `events.publisher.*` observable counters,
  labelled `publisher`. Events still buffered = `accepted − published −
  dropped`; no separate gauge.
- `RetryTally.report` exports retries and 429s (`provider.*`, label `client`)
  once per call, in a `finally` after `failed` so the final 429 is counted.
