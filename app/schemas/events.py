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

    # A stable code from app/core/exceptions.py, never the exception message:
    # messages can carry vendor text, and codes are what an aggregation groups by.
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
