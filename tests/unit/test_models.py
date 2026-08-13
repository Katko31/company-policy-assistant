"""Tests for the database models.

These check the schema contract rather than the ORM itself: the things that
break quietly and only surface once real data is involved.
"""

import re
from pathlib import Path

from app.core.config import Settings
from app.db.models import (
    EMBEDDING_DIMENSIONS,
    Base,
    ChatMessage,
    Conversation,
    Document,
    DocumentChunk,
)

MIGRATION_PATH = Path("migrations/versions/9a484ab56902_initial_schema_with_pgvector.py")


def test_embedding_dimensions_agree_across_layers() -> None:
    """The vector width must match in the settings, the model and the migration.

    Three places hold this number and none of them can derive it from the
    others: pgvector needs it as fixed DDL. If they drift, inserts fail at
    runtime with a dimension mismatch rather than at import or migration time,
    so this test is the only thing that catches it early.
    """
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.embedding_dimensions == EMBEDDING_DIMENSIONS

    migration_source = MIGRATION_PATH.read_text(encoding="utf-8")
    declared = re.search(r"EMBEDDING_DIMENSIONS\s*=\s*(\d+)", migration_source)
    assert declared is not None, "migration must declare EMBEDDING_DIMENSIONS"
    assert int(declared.group(1)) == EMBEDDING_DIMENSIONS


def test_expected_tables_are_registered() -> None:
    """All four tables required by the specification exist in the metadata."""
    assert set(Base.metadata.tables) == {
        "documents",
        "document_chunks",
        "conversations",
        "chat_messages",
    }


def test_chunks_are_deleted_with_their_document() -> None:
    """Chunks must not outlive their document.

    An orphaned chunk would still be found by vector search but would have no
    document to cite, producing an answer with a dangling source.
    """
    fk = next(iter(DocumentChunk.__table__.c.document_id.foreign_keys))
    assert fk.ondelete == "CASCADE"

    relationship = Document.__mapper__.relationships["chunks"]
    assert relationship.cascade.delete_orphan


def test_messages_are_deleted_with_their_conversation() -> None:
    """The same applies to a conversation and its messages."""
    fk = next(iter(ChatMessage.__table__.c.conversation_id.foreign_keys))
    assert fk.ondelete == "CASCADE"

    relationship = Conversation.__mapper__.relationships["messages"]
    assert relationship.cascade.delete_orphan


def test_every_document_status_is_reachable() -> None:
    """No status may exist that the code cannot produce.

    All four are reachable now that ingestion runs in a worker: the API writes
    PENDING when it accepts an upload, the worker sets PROCESSING when it claims
    the document, and finishes at READY or FAILED. While ingestion was
    synchronous only READY existed, because a failure rolled back with the
    request transaction and the other states could never appear -- and an
    unreachable state invites `if status == FAILED` checks that never fire.
    """
    from app.db.models import DocumentStatus

    declared = {status.value for status in DocumentStatus}
    assert declared == {"pending", "processing", "ready", "failed"}

    # Each one must be written somewhere in the application, not merely declared.
    repository_source = Path("app/repositories/document_repository.py").read_text(encoding="utf-8")
    for status in ("PENDING", "PROCESSING", "READY", "FAILED"):
        assert f"DocumentStatus.{status}" in repository_source, (
            f"{status} is declared but never written by the repository"
        )


def test_status_has_no_default() -> None:
    """A row must not acquire a status nobody chose."""
    assert Document.__table__.c.status.default is None
    assert Document.__table__.c.status.nullable is False


def test_retrieval_columns_are_not_nullable() -> None:
    """A chunk without text or embedding is unusable for retrieval."""
    assert DocumentChunk.__table__.c.text.nullable is False
    assert DocumentChunk.__table__.c.embedding.nullable is False
    # Page is optional: TXT and CSV sources have no pagination.
    assert DocumentChunk.__table__.c.page.nullable is True
