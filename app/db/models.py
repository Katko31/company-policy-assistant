"""SQLAlchemy models.

Written in the SQLAlchemy 2.0 typed style (`Mapped` / `mapped_column`), so mypy
checks column types and the ORM derives the schema from the annotations.

Two design points worth stating:

- The embedding lives on `DocumentChunk`, not on `Document`: retrieval works at
  passage granularity, which is what makes citations precise.
- Deletes cascade from a document down to its chunks. A chunk without its parent
  document is unusable -- it would surface in search results with no source to
  cite.
"""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any, ClassVar

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# Must match Settings.embedding_dimensions. pgvector needs the width at DDL
# time, so it cannot be read from configuration at runtime: changing it means
# writing a migration, which is the honest consequence of changing the schema.
EMBEDDING_DIMENSIONS = 1536


class Base(DeclarativeBase):
    """Declarative base for every model."""

    # ClassVar, because this is configuration shared by all subclasses rather
    # than a mapped column: without the annotation the ORM would try to map it.
    type_annotation_map: ClassVar[dict[Any, Any]] = {
        dict[str, Any]: JSONB,
    }


class TimestampMixin:
    """Adds a server-side creation timestamp.

    `server_default=func.now()` puts the clock in the database: rows written by
    a migration or by psql get a timestamp too, and all rows share one clock
    regardless of the timezone of the machine that inserted them.
    """

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class DocumentStatus(StrEnum):
    """Ingestion state of a document.

    Every state here is reachable, and each arrived with the code that produces
    it. While ingestion was synchronous the enum was narrowed to READY alone:
    the row was written only after the work succeeded, so PENDING and PROCESSING
    could not occur, and FAILED was worse than absent -- the API recorded it
    inside the request transaction, which was rolled back when the error
    propagated, so the row never survived. An unreachable state invites
    `if status == FAILED` checks that can never fire.

    The Celery worker changes both facts. It owns its own transaction, so a
    failure is committed independently of whatever request queued the work.
    """

    PENDING = "pending"
    """Accepted and queued. No work has started."""

    PROCESSING = "processing"
    """A worker has claimed it."""

    READY = "ready"
    """Indexed and searchable."""

    FAILED = "failed"
    """Processing failed; `doc_metadata["failure_reason"]` records why."""


class Document(TimestampMixin, Base):
    """An uploaded policy document."""

    __tablename__ = "documents"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    content_type: Mapped[str] = mapped_column(String(128), nullable=False)
    # No default: the status is always stated explicitly at insert time, so a
    # row cannot quietly acquire a state nobody chose.
    status: Mapped[str] = mapped_column(String(32), nullable=False)

    # When the status last changed. The recovery sweep measures "stuck" from
    # here, not from created_at, and the difference is not academic:
    #
    #   - a document uploaded during a worker outage is already old by the time
    #     a worker claims it, so created_at would have the sweep re-queue it
    #     while it is actively being embedded;
    #   - after a re-queue, created_at is unchanged, so every subsequent sweep
    #     would queue it again -- burning the retry budget in minutes and
    #     multiplying the embedding bill.
    #
    # Both were reproduced before this column existed.
    status_changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Free-form provenance: source path, page count, ingestion parameters.
    doc_metadata: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)

    chunks: Mapped[list["DocumentChunk"]] = relationship(
        back_populates="document",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class DocumentChunk(TimestampMixin, Base):
    """A passage of a document together with its embedding.

    This is the unit of retrieval: search returns chunks, and the answer cites
    them by id.
    """

    __tablename__ = "document_chunks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        # ondelete is enforced by the database, so chunks are removed even when
        # the parent is deleted by SQL that never passes through the ORM.
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBEDDING_DIMENSIONS), nullable=False)
    # Null for formats without pagination, such as TXT and CSV.
    page: Mapped[int | None] = mapped_column(Integer, nullable=True)
    chunk_metadata: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)

    document: Mapped[Document] = relationship(back_populates="chunks")

    __table_args__ = (
        # Retrieval always filters or orders within a document's chunks.
        Index("ix_document_chunks_document_id", "document_id"),
        # HNSW with cosine distance: the fake and OpenAI embedders both produce
        # normalised vectors, so cosine is the metric that matches them.
        # The index is created in the migration rather than here, because its
        # build parameters are tuning decisions that belong in DDL.
    )


class Conversation(TimestampMixin, Base):
    """A chat session, grouping related questions together."""

    __tablename__ = "conversations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)

    messages: Mapped[list["ChatMessage"]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="ChatMessage.created_at",
    )


class MessageRole(StrEnum):
    """Author of a chat message."""

    USER = "user"
    ASSISTANT = "assistant"


class ChatMessage(TimestampMixin, Base):
    """A single message within a conversation."""

    __tablename__ = "chat_messages"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # Citations, latency, token counts. Kept as JSONB because the shape evolves
    # with the pipeline, and this is diagnostic data rather than queried state.
    message_metadata: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)

    conversation: Mapped[Conversation] = relationship(back_populates="messages")

    __table_args__ = (Index("ix_chat_messages_conversation_id", "conversation_id"),)
