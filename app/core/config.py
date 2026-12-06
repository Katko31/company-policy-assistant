"""Application configuration.

All settings are read from environment variables or a .env file. Secrets are
declared as SecretStr: printing the settings object, logging it, or capturing it
in a traceback yields `**********` instead of the value. The real value is only
reachable through an explicit `.get_secret_value()` call, which makes leaks
visible during code review.

Hardcoding credentials is forbidden: secret fields have no defaults other than
an empty string meaning "not configured".
"""

from enum import StrEnum
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# pgvector refuses to build an HNSW or IVFFlat index above this width. Vectors
# wider than it can be stored, but never indexed -- so retrieval silently
# degrades to a sequential scan of every chunk.
MAX_INDEXABLE_DIMENSIONS = 2000


class Environment(StrEnum):
    """Environment the application runs in."""

    LOCAL = "local"
    TEST = "test"
    PRODUCTION = "production"


class LLMProvider(StrEnum):
    """Provider for chat completions and embeddings.

    FAKE is a deterministic local implementation that needs neither network
    access nor credentials. OPENAI is the OpenAI platform API.
    """

    FAKE = "fake"
    OPENAI = "openai"


class EventPublisherKind(StrEnum):
    """Where analytics events go."""

    NONE = "none"
    KINESIS = "kinesis"


class Settings(BaseSettings):
    """Application settings assembled from the environment."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # Nested settings can be provided as GROUP__FIELD if groups are needed.
        env_nested_delimiter="__",
    )

    # --- General ---
    environment: Environment = Environment.LOCAL
    app_name: str = "company-policy-assistant"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_format: Literal["json", "console"] = "json"

    # --- Database ---
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_user: str = "postgres"
    postgres_password: SecretStr = SecretStr("")
    postgres_db: str = "policy_assistant"

    # --- Database timeouts and pool ---
    # Every one of these has an unbounded or near-unbounded driver default:
    # asyncpg connects with a 60 s timeout and runs statements with no limit at
    # all. Without explicit bounds a single stuck query holds its connection
    # until the server closes it, and enough of those exhaust the pool and take
    # the whole service down. Each layer needs its own limit.
    db_connect_timeout_seconds: float = Field(default=5.0, gt=0)
    # Client-side cap on a single statement.
    db_command_timeout_seconds: float = Field(default=30.0, gt=0)
    # Server-side cap, enforced by PostgreSQL itself. Also covers the case where
    # the client stops waiting but the query keeps consuming server resources.
    db_statement_timeout_seconds: float = Field(default=30.0, gt=0)
    # A transaction left open holds locks and blocks vacuum; this bounds it.
    db_idle_in_transaction_timeout_seconds: float = Field(default=60.0, gt=0)
    # How long a request waits for a free connection before failing fast.
    db_pool_timeout_seconds: float = Field(default=10.0, gt=0)
    db_pool_size: int = Field(default=10, gt=0)
    db_max_overflow: int = Field(default=5, ge=0)

    # --- Provider selection ---
    llm_provider: LLMProvider = LLMProvider.FAKE

    # --- OpenAI ---
    # The key defaults to empty because the FAKE provider needs none; the
    # adapters refuse to start without it. Model names have real defaults:
    # unlike Azure deployment names, they are the same for every account.
    openai_api_key: SecretStr = SecretStr("")
    openai_chat_model: str = "gpt-4o-mini"
    openai_embedding_model: str = "text-embedding-3-large"

    # --- Embeddings ---
    # 1536 matches text-embedding-3-small, and is also what larger models are
    # asked to truncate to. The ceiling is not arbitrary: pgvector refuses to
    # build an HNSW index on more than 2000 dimensions, so a full-width
    # text-embedding-3-large vector (3072) could be stored but never indexed,
    # turning every search into a sequential scan.
    embedding_dimensions: int = Field(default=1536, gt=0)

    # Whether to ask the provider for a specific vector width. The
    # text-embedding-3 family supports this ("Matryoshka" training makes the
    # leading coordinates meaningful on their own), so 3-large can be truncated
    # to 1536 and still outperform 3-small at the same width. The older
    # text-embedding-ada-002 rejects the parameter -- set this to false for it.
    openai_embedding_send_dimensions: bool = True

    # --- External call behaviour ---
    llm_request_timeout_seconds: float = Field(default=30.0, gt=0)
    llm_connect_timeout_seconds: float = Field(default=5.0, gt=0)
    llm_max_retries: int = Field(default=3, ge=0)
    llm_max_concurrency: int = Field(default=8, gt=0)

    # --- Retrieval ---
    retrieval_top_k: int = Field(default=4, gt=0)
    # Provider-specific, and lower than intuition suggests. Measured against
    # text-embedding-3-large truncated to 1536 over the sample policies:
    #
    #   correct document scores   0.32 - 0.67
    #   unrelated question scores up to 0.13
    #
    # So 0.3, the value that "feels" safe for a neural model, sits almost on top
    # of the weakest true match and would discard it -- the assistant would
    # answer "insufficient information" about a rule that is right there in the
    # database. 0.22 leaves room on both sides. The fake embedder needs a lower
    # value still (its matches land around 0.2-0.4 with noise close behind),
    # which is why this is configuration rather than a constant.
    similarity_threshold: float = Field(default=0.15, ge=0.0, le=1.0)
    max_context_chars: int = Field(default=8000, gt=0)

    # --- Guardrails ---
    max_question_length: int = Field(default=2000, gt=0)

    # --- Celery and Redis ---
    redis_host: str = "localhost"
    redis_port: int = 6379
    # Separate logical databases so a `FLUSHDB` on results cannot drop queued
    # tasks, and so the two can be inspected independently.
    redis_broker_db: int = 0
    redis_result_db: int = 1
    # An upload that has been queued but never picked up is a bug, not a wait.
    # This bounds how long a result is kept before it is considered lost.
    celery_result_expires_seconds: int = Field(default=3600, gt=0)
    # A document large enough to exceed this is a problem to investigate, not to
    # keep retrying: without a limit one stuck task holds a worker indefinitely.
    celery_task_time_limit_seconds: int = Field(default=600, gt=0)
    # Runs tasks inline instead of dispatching them. Used by tests, never in
    # production -- see the note in app/worker.py.
    celery_task_always_eager: bool = False

    # --- Recovery sweep ---
    # How often the reaper looks for work that fell through the cracks: a task
    # lost because the broker was restarted, or a worker killed mid-document.
    reaper_interval_seconds: int = Field(default=300, gt=0)
    # How long a document may sit in PENDING or PROCESSING before it counts as
    # stuck. Must exceed celery_task_time_limit_seconds, or the reaper would
    # re-queue documents that are simply still being processed -- doubling the
    # work and the embedding bill. Enforced in app/core/startup.py.
    stuck_document_threshold_seconds: int = Field(default=900, gt=0)
    # A staged file older than this is removed even if its document still
    # exists. Failed documents keep their file so they can be reprocessed, but
    # not indefinitely -- otherwise the directory only ever grows.
    staged_file_ttl_hours: int = Field(default=48, gt=0)
    # A document that keeps failing must not be re-queued for ever: each attempt
    # costs embedding calls. After this many sweeps it is left FAILED.
    max_reaper_requeues: int = Field(default=3, ge=0)

    # --- AWS Kinesis ---
    # `none` discards events (counted, and announced at startup), so the API
    # runs without LocalStack the way LLM_PROVIDER=fake runs without OpenAI.
    event_publisher: EventPublisherKind = EventPublisherKind.NONE
    aws_region: str = "eu-central-1"
    kinesis_stream_name: str = "rag-application-events"
    # Empty means real AWS; LocalStack sets this to http://localhost:4566
    kinesis_endpoint_url: str = ""
    # Empty means the standard AWS credential chain (environment, profile,
    # instance role) -- the normal way to authenticate on real infrastructure.
    aws_access_key_id: SecretStr = SecretStr("")
    aws_secret_access_key: SecretStr = SecretStr("")
    # Short on purpose: these bound a background sender and a health probe,
    # never a user request, and a hung stream should be noticed quickly.
    kinesis_connect_timeout_seconds: float = Field(default=2.0, gt=0)
    kinesis_read_timeout_seconds: float = Field(default=5.0, gt=0)

    # --- Event producer (API side) ---
    # Bounded so an outage drops events instead of growing memory until the API
    # itself falls over. Drops are counted and logged.
    event_buffer_size: int = Field(default=1000, gt=0)
    # PutRecords accepts at most 500 records per call.
    event_batch_size: int = Field(default=100, gt=0, le=500)
    # Longest an event waits in the buffer for companions before being sent.
    event_flush_interval_seconds: float = Field(default=1.0, gt=0)
    event_max_attempts: int = Field(default=3, gt=0)
    event_shutdown_timeout_seconds: float = Field(default=5.0, gt=0)

    # --- Event consumer ---
    # Records requested per GetRecords call (the API allows up to 10000).
    kinesis_batch_size: int = Field(default=100, gt=0, le=10000)
    # Kinesis allows five GetRecords calls per second per shard, shared by every
    # consumer of that shard; one per second leaves room for others.
    consumer_poll_interval_seconds: float = Field(default=1.0, gt=0)
    # A Parquet file per poll would be thousands of tiny files a day, which is
    # what slows every scan_parquet in step 7. Events are buffered until either
    # limit is reached.
    consumer_flush_interval_seconds: float = Field(default=10.0, gt=0)
    consumer_flush_max_events: int = Field(default=1000, gt=0)
    # Where the consumer records how far it has read each shard. Without it,
    # every restart re-reads the whole retention window.
    consumer_checkpoint_path: str = "data/consumer/checkpoints.json"

    # --- Upload storage ---
    # Where the API puts an uploaded file for the worker to pick up. Sending the
    # bytes through the broker instead would abuse Redis as a data store; a real
    # deployment would use object storage, and this directory stands in for it.
    upload_storage_path: str = "data/uploads"

    # --- Analytics ---
    events_data_path: str = "data/events"

    # --- Observability ---
    # Off by default: tests and a bare checkout export nothing. When on, every
    # process sends traces and metrics over OTLP/gRPC to the Collector.
    otel_enabled: bool = False
    otlp_endpoint: str = "http://localhost:4317"
    otel_service_name: str = "policy-assistant-api"
    # Bounds one export attempt, and the flush on shutdown. Exports run on
    # background threads, so this never adds to a request's latency; it only
    # decides how long an unreachable Collector holds an export thread.
    otel_export_timeout_seconds: float = Field(5.0, gt=0)
    # How often metrics are pushed to the Collector.
    otel_metric_export_interval_seconds: float = Field(15.0, gt=0)

    # --- LangSmith: not wired to anything; skipped on purpose (CLAUDE.md, Decisions) ---
    langsmith_tracing: bool = False
    langsmith_api_key: SecretStr = SecretStr("")
    langsmith_project: str = "company-policy-assistant"

    @field_validator("embedding_dimensions")
    @classmethod
    def _dimensions_must_be_indexable(cls, value: int) -> int:
        """Reject widths pgvector cannot index.

        A plain numeric bound would report "input should be less than or equal
        to 2000", which says nothing about the cause or the fix. This is a
        configuration people hit precisely when they deploy the better model, so
        the message explains what to do instead.
        """
        if value > MAX_INDEXABLE_DIMENSIONS:
            raise ValueError(
                f"EMBEDDING_DIMENSIONS={value} cannot be indexed: pgvector builds "
                f"HNSW indexes on at most {MAX_INDEXABLE_DIMENSIONS} dimensions, so "
                "such vectors would be stored but every search would scan the whole "
                "table. Keep EMBEDDING_DIMENSIONS=1536 -- text-embedding-3-large is "
                "asked to truncate to that width and still outperforms 3-small there."
            )
        return value

    # A plain property, NOT a computed_field: computed_field values appear in
    # repr() and model_dump(), which would put the database password into every
    # log line that serialises the settings object. A plain property is only
    # evaluated when explicitly accessed.
    @property
    def database_url(self) -> str:
        """Async SQLAlchemy connection string.

        Assembled from individual fields rather than stored whole, so the
        password never sits in the environment as part of a URL that could be
        logged in one piece.
        """
        password = self.postgres_password.get_secret_value()
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def celery_broker_url(self) -> str:
        """Redis URL for the task queue."""
        return f"redis://{self.redis_host}:{self.redis_port}/{self.redis_broker_db}"

    @property
    def celery_result_backend(self) -> str:
        """Redis URL for task results."""
        return f"redis://{self.redis_host}:{self.redis_port}/{self.redis_result_db}"

    # Also a plain property. The value is only a boolean, so it leaks nothing by
    # itself, but it is derived from a secret and the "no computed_field on
    # anything secret-derived" rule is kept absolute: a rule with exceptions is
    # one nobody applies consistently. Where this state is worth seeing, it is
    # logged explicitly at startup rather than riding along in every dump.
    @property
    def is_langsmith_enabled(self) -> bool:
        """LangSmith is active only when explicitly requested AND a key is set."""
        return self.langsmith_tracing and bool(self.langsmith_api_key.get_secret_value())


@lru_cache
def get_settings() -> Settings:
    """Return the settings, reading the environment only on the first call.

    The cache serves both speed and predictability: every part of the
    application sees the same settings object.
    """
    return Settings()
