"""Recovering work that fell through the cracks.

Even with the enqueue compensation in `IngestionService`, a document can still
end up stranded:

  - the broker was restarted and dropped a queued task (Redis runs without
    persistence here on purpose);
  - a worker was killed after claiming a document but before finishing it;
  - the API process died between committing the row and queueing the task.

None of these is exotic, and none of them repairs itself. This is the sweep that
notices and re-queues -- the standard "reaper" pattern, and the reason ingestion
was made idempotent in the first place.

Staged files are cleaned up in the same pass, because they leak in more
situations than documents do: a failed enqueue that could not be compensated, or
a document deleted while its file remained.

The threshold is the load-bearing parameter. It must exceed the task time limit,
or the sweep will re-queue documents that are merely still being processed --
doubling the work and, with a paid provider, the bill. `app/core/startup.py`
refuses to start if the two disagree.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.db.models import Document, DocumentStatus
from app.integrations.tasks.base import TaskQueue

logger = get_logger(__name__)

# Recorded in the document's metadata so a permanently broken document is not
# re-queued for ever. Each sweep that re-queues it increments the count.
REQUEUE_COUNT_KEY = "reaper_requeues"


@dataclass(frozen=True, slots=True)
class SweepResult:
    """What one sweep did. Returned for logging and, from step 7, metrics."""

    requeued: int
    abandoned: int
    files_removed: int

    @property
    def did_nothing(self) -> bool:
        """True when the sweep found nothing to do, which is the normal case."""
        return self.requeued == 0 and self.abandoned == 0 and self.files_removed == 0


class RecoveryService:
    """Finds stranded documents and orphaned files, and puts things right."""

    def __init__(
        self,
        *,
        session: AsyncSession,
        task_queue: TaskQueue,
        settings: Settings,
    ) -> None:
        self._session = session
        self._queue = task_queue
        self._settings = settings

    async def sweep(self) -> SweepResult:
        """Run one recovery pass."""
        requeued, abandoned = await self._recover_stuck_documents()
        files_removed = await self._remove_orphaned_files()

        result = SweepResult(requeued=requeued, abandoned=abandoned, files_removed=files_removed)

        # Logged only when something happened: a sweep every five minutes that
        # always logs would bury the times it actually did something.
        if not result.did_nothing:
            logger.warning(
                "Recovery sweep repaired stranded work",
                extra={
                    "reaper_requeued": requeued,
                    "reaper_abandoned": abandoned,
                    "reaper_files_removed": files_removed,
                },
            )

        return result

    async def _recover_stuck_documents(self) -> tuple[int, int]:
        """Re-queue documents stuck in PENDING or PROCESSING."""
        cutoff = datetime.now(UTC) - timedelta(
            seconds=self._settings.stuck_document_threshold_seconds
        )

        result = await self._session.execute(
            select(Document).where(
                Document.status.in_(
                    [DocumentStatus.PENDING.value, DocumentStatus.PROCESSING.value]
                ),
                # Measured from the last transition, never from created_at: a
                # document uploaded during a worker outage is already old when
                # a worker finally claims it, and a re-queued one keeps its
                # original created_at for ever. Both make the sweep re-queue
                # work that is actively in progress.
                Document.status_changed_at < cutoff,
            )
        )
        stuck = list(result.scalars())

        requeued = 0
        abandoned = 0
        to_enqueue: list[tuple[uuid.UUID, Path]] = []

        for document in stuck:
            stored_path = self._staged_path(document.id)
            attempts = int(document.doc_metadata.get(REQUEUE_COUNT_KEY, 0))

            if not stored_path.exists():
                # Nothing to reprocess from. Marking it FAILED is the honest
                # outcome: leaving it PENDING would have the sweep pick it up
                # again on every run, for ever.
                await self._abandon(document, "The staged upload is no longer available.")
                abandoned += 1
                continue

            if attempts >= self._settings.max_reaper_requeues:
                # Something about this document fails repeatedly. Each attempt
                # costs embedding calls, so it stops here rather than becoming
                # a permanent background expense.
                await self._abandon(
                    document,
                    "Processing did not complete after repeated attempts.",
                )
                abandoned += 1
                continue

            document.doc_metadata = {
                **document.doc_metadata,
                REQUEUE_COUNT_KEY: attempts + 1,
            }
            document.status = DocumentStatus.PENDING
            document.status_changed_at = datetime.now(UTC)
            await self._session.flush()

            to_enqueue.append((document.id, stored_path))
            requeued += 1

            logger.info(
                "Re-queued a stranded document",
                extra={
                    "document_id": str(document.id),
                    "reaper_attempt": attempts + 1,
                },
            )

        # Committed before any task is dispatched, for two reasons. The project
        # rule against holding a transaction across a network call applies here
        # as much as anywhere; and enqueueing first risks the commit failing
        # afterwards, which would roll back the attempt counter while the task
        # is already queued -- quietly weakening the max_reaper_requeues bound.
        await self._session.commit()

        for document_id, stored_path in to_enqueue:
            self._queue.enqueue("ingest_document", str(document_id), str(stored_path))

        return requeued, abandoned

    async def _abandon(self, document: Document, reason: str) -> None:
        """Give up on a document, recording why."""
        document.status = DocumentStatus.FAILED
        document.doc_metadata = {**document.doc_metadata, "failure_reason": reason}
        await self._session.flush()

        logger.warning(
            "Abandoned a stranded document",
            extra={"document_id": str(document.id), "reason": reason},
        )

    async def _remove_orphaned_files(self) -> int:
        """Delete staged files that no longer serve a purpose.

        Two categories, and both accumulate silently:

          - files whose document no longer exists, which nothing will ever read;
          - files older than the TTL, which covers failed documents nobody came
            back to reprocess.
        """
        known_ids = await self._known_document_ids()

        return _purge_staged_files(
            directory=Path(self._settings.upload_storage_path),
            known_ids=known_ids,
            cutoff=datetime.now(UTC) - timedelta(hours=self._settings.staged_file_ttl_hours),
        )

    async def _known_document_ids(self) -> set[uuid.UUID]:
        result = await self._session.execute(select(Document.id))
        return set(result.scalars())

    def _staged_path(self, document_id: uuid.UUID) -> Path:
        return Path(self._settings.upload_storage_path) / f"{document_id}.upload"


def _purge_staged_files(*, directory: Path, known_ids: set[uuid.UUID], cutoff: datetime) -> int:
    """Delete staged files that no longer serve a purpose.

    Synchronous because filesystem work is blocking; keeping it out of the async
    method makes that explicit rather than hidden behind an await-free coroutine.
    """
    if not directory.exists():
        return 0

    removed = 0

    for path in directory.glob("*.upload"):
        document_id = _document_id_from(path)

        # An unparseable name is not ours. Leaving it alone is safer than
        # deleting a file this code did not create.
        if document_id is None:
            continue

        too_old = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC) < cutoff
        if document_id in known_ids and not too_old:
            continue

        try:
            path.unlink(missing_ok=True)
            removed += 1
        except OSError as exc:
            logger.warning(
                "Could not remove a staged file",
                extra={"detail": f"{type(exc).__name__}: {path.name}"},
            )

    return removed


def _document_id_from(path: Path) -> uuid.UUID | None:
    """Read the document id out of a staged file's name."""
    try:
        return uuid.UUID(path.stem)
    except ValueError:
        return None
