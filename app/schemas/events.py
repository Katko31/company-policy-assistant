"""Analytics events published to the stream.

This module is the contract between two processes that never import each
other's code paths: the API, which publishes, and the consumer, which validates
and stores. Both import this file, so the schema cannot drift between them the
way two hand-written copies would.

What an event carries is chosen for the step 7 report and nothing more. It
never holds the question, the answer, or any passage text: an analytics store
outlives the conversation table, is read by people who were never meant to see
employees' questions, and is exactly where a leak would go unnoticed.

Evolving the schema: add optional fields with defaults, and bump
`schema_version` when meaning changes. The consumer accepts unknown fields
(`extra="ignore"`) so a newer producer does not take an older consumer down;
rejecting them would turn every deployment order into an outage.
"""

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

import polars as pl
from pydantic import BaseModel, ConfigDict, Field, field_validator

SCHEMA_VERSION = 1


class EventType(StrEnum):
    """What happened to a chat request."""

    COMPLETED = "rag_request_completed"
    FAILED = "rag_request_failed"


class RequestStatus(StrEnum):
    """How a chat request ended.

    `REJECTED` is kept apart from `ERROR` on purpose. A question refused by the
    input guardrails is the system working as designed; counting it as a
    failure would make an injection probe look like an outage in the success
    rate, and hide a real outage behind a wave of probes.
    """

    SUCCESS = "success"
    REJECTED = "rejected"
    ERROR = "error"


class BaseEvent(BaseModel):
    """Fields every event carries, whatever its type.

    `event_id` is what makes duplicates detectable. Kinesis delivers at least
    once -- a producer retry after a lost acknowledgement, or a consumer
    restarting before its checkpoint, both replay records -- so the consumer
    deduplicates on this field rather than trusting the stream.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    event_id: uuid.UUID = Field(default_factory=uuid.uuid4)
    schema_version: int = SCHEMA_VERSION
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("timestamp")
    @classmethod
    def _must_be_timezone_aware(cls, value: datetime) -> datetime:
        """Reject naive timestamps and normalise to UTC.

        Events are partitioned by date. A naive timestamp would be read as local
        time by one process and UTC by another, and an event near midnight would
        land in a different day's partition depending on who wrote it.
        """
        if value.tzinfo is None:
            raise ValueError("timestamp must include a timezone")
        return value.astimezone(UTC)

    def partition_key(self) -> str:
        """Kinesis partition key: which shard the record goes to."""
        return str(self.event_id)


class RagRequestEvent(BaseEvent):
    """One chat request, successful or not."""

    event_type: Literal[EventType.COMPLETED, EventType.FAILED]
    status: RequestStatus
    request_id: uuid.UUID
    # Absent when the request failed before a conversation was established, for
    # example a question rejected by the input guardrails in a new conversation.
    conversation_id: uuid.UUID | None = None

    provider: str
    model: str

    latency_ms: int = Field(ge=0)
    llm_latency_ms: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)

    retrieved_chunks: int = Field(default=0, ge=0)
    rejected_by_threshold: int = Field(default=0, ge=0)
    sufficient_context: bool = False

    retry_count: int = Field(default=0, ge=0)
    # 429s seen while producing this request, including the ones a retry
    # absorbed. Counting only requests that *failed* with 429 would report zero
    # for a provider that throttles every other call, as long as retries win.
    rate_limit_count: int = Field(default=0, ge=0)

    # Use stable error codes only. Never include exception messages: they can
    # carry vendor text, and codes are what an aggregation groups by. The type
    # accepts any string, so `str(exc)` would pass unnoticed. A completed answer
    # may carry conversation_storage_error if its best-effort history write
    # failed.
    error_code: str | None = None

    @property
    def empty_retrieval(self) -> bool:
        """Nothing survived the similarity threshold."""
        return self.status is RequestStatus.SUCCESS and self.retrieved_chunks == 0

    def partition_key(self) -> str:
        """Partition by conversation when there is one, by request otherwise.

        Per the specification. Keeping a conversation on one shard preserves the
        order of its events; requests without one have no ordering to preserve,
        and the request id spreads them evenly.
        """
        return str(self.conversation_id or self.request_id)


# Column types of the Parquet dataset the consumer writes and the analytics
# service reads. One definition for both sides: inferred types differ between
# batches (an all-null `error_code` infers Null in one file and String in the
# next), and a reader that guessed would disagree with the writer the first time
# a column was empty. Enums and UUIDs are stored as their string values.
# Keep in step with `RagRequestEvent`; `test_parquet_schema_covers_every_field`
# fails when a field is added to one and not the other.
EVENT_PARQUET_SCHEMA: dict[str, pl.DataType] = {
    "event_id": pl.String(),
    "schema_version": pl.Int32(),
    "timestamp": pl.Datetime("us", "UTC"),
    "event_type": pl.String(),
    "status": pl.String(),
    "request_id": pl.String(),
    "conversation_id": pl.String(),
    "provider": pl.String(),
    "model": pl.String(),
    "latency_ms": pl.Int64(),
    "llm_latency_ms": pl.Int64(),
    "input_tokens": pl.Int64(),
    "output_tokens": pl.Int64(),
    "retrieved_chunks": pl.Int32(),
    "rejected_by_threshold": pl.Int32(),
    "sufficient_context": pl.Boolean(),
    "retry_count": pl.Int32(),
    "rate_limit_count": pl.Int32(),
    "error_code": pl.String(),
}
