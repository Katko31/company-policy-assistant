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

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Environment(StrEnum):
    """Environment the application runs in."""

    LOCAL = "local"
    TEST = "test"
    PRODUCTION = "production"


class LLMProvider(StrEnum):
    """Provider for chat completions and embeddings.

    FAKE is a deterministic local implementation that needs neither network
    access nor credentials. AZURE is the real Azure OpenAI service.
    """

    FAKE = "fake"
    AZURE = "azure"


class Settings(BaseSettings):
    """Application settings assembled from the environment."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # Nested settings can be provided as AZURE__API_KEY if groups are needed.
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

    # --- Azure OpenAI ---
    # Empty defaults: these are not needed with the FAKE provider.
    azure_openai_endpoint: str = ""
    azure_openai_api_key: SecretStr = SecretStr("")
    azure_openai_api_version: str = "2024-10-21"
    azure_chat_deployment: str = ""
    azure_embedding_deployment: str = ""

    # --- Embeddings ---
    # 1536 matches text-embedding-3-small. The fake provider uses the same
    # dimensionality so the database schema survives a switch to Azure.
    embedding_dimensions: int = Field(default=1536, gt=0)

    # --- External call behaviour ---
    llm_request_timeout_seconds: float = Field(default=30.0, gt=0)
    llm_connect_timeout_seconds: float = Field(default=5.0, gt=0)
    llm_max_retries: int = Field(default=3, ge=0)
    llm_max_concurrency: int = Field(default=8, gt=0)

    # --- Retrieval ---
    retrieval_top_k: int = Field(default=4, gt=0)
    # Tuned for the fake embedder, which measures lexical overlap and so scores
    # a genuine match around 0.2-0.4 -- far below a neural model, where 0.3
    # would be a reasonable floor. Keeping the neural default here would reject
    # every retrieved chunk and make the assistant answer "insufficient
    # information" to everything, which looks like a pipeline bug rather than a
    # threshold that is set too high. Raise this when switching to Azure.
    similarity_threshold: float = Field(default=0.12, ge=0.0, le=1.0)
    max_context_chars: int = Field(default=8000, gt=0)

    # --- Guardrails ---
    max_question_length: int = Field(default=2000, gt=0)

    # --- AWS Kinesis ---
    aws_region: str = "eu-central-1"
    kinesis_stream_name: str = "rag-application-events"
    # Empty means real AWS; LocalStack sets this to http://localhost:4566
    kinesis_endpoint_url: str = ""
    aws_access_key_id: SecretStr = SecretStr("")
    aws_secret_access_key: SecretStr = SecretStr("")

    # --- Analytics ---
    events_data_path: str = "data/events"

    # --- Observability ---
    otlp_endpoint: str = "http://localhost:4317"
    otel_enabled: bool = False
    otel_service_name: str = "policy-assistant-api"

    # --- LangSmith (optional) ---
    langsmith_tracing: bool = False
    langsmith_api_key: SecretStr = SecretStr("")
    langsmith_project: str = "company-policy-assistant"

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
