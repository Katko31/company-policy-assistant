"""Recovery of stranded work, against a real database.

These cover the failure modes that motivated the reaper. Before it existed, a
document stuck in PENDING stayed there for ever and its staged file was never
removed -- and the audit that found this also found 63 orphaned files already
sitting on disk, left by earlier test runs.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.core.config import Settings
from app.db.models import Document, DocumentStatus
from app.db.session import check_database, create_engine, create_session_factory
from app.services.recovery_service import REQUEUE_COUNT_KEY, RecoveryService
from tests.conftest import skip_or_fail_without_database
from tests.integration.conftest import RecordingQueue

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def session(request: pytest.FixtureRequest) -> AsyncIterator[object]:
    """A database session, skipping when PostgreSQL is unavailable."""
    engine = create_engine(Settings())

    if not await check_database(engine):
        await engine.dispose()
        skip_or_fail_without_database(
            request.config, "PostgreSQL is not available; run 'make up && make migrate'"
        )

    factory = create_session_factory(engine)
    async with factory() as db_session:
        yield db_session
    await engine.dispose()


@pytest.fixture
def staging(tmp_path: Path) -> Path:
    """An isolated staging directory, so tests never touch real uploads."""
    directory = tmp_path / "uploads"
    directory.mkdir()
    return directory


def _settings(staging: Path, **overrides: object) -> Settings:
    base: dict[str, object] = {
        "upload_storage_path": str(staging),
        "stuck_document_threshold_seconds": 900,
        "celery_task_time_limit_seconds": 600,
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def _service(
    session: object, staging: Path, **overrides: object
) -> tuple[RecoveryService, RecordingQueue]:
    queue = RecordingQueue()
    service = RecoveryService(
        session=session,  # type: ignore[arg-type]
        task_queue=queue,
        settings=_settings(staging, **overrides),
    )
    return service, queue


async def _make_document(
    session: object,
    *,
    status: DocumentStatus,
    age: timedelta,
    since_transition: timedelta | None = None,
    metadata: dict[str, object] | None = None,
) -> Document:
    """Insert a document with a chosen age and time-since-transition.

    Both timestamps have server defaults, so they are set explicitly afterwards.
    `since_transition` defaults to `age`, which is the ordinary case: a document
    nobody has touched since it was uploaded. Passing them separately is what
    makes the backlog scenario expressible -- old upload, recent claim.
    """
    document = Document(
        filename="stranded.txt",
        content_type="text/plain",
        status=status,
        chunk_count=0,
        doc_metadata=metadata or {},
    )
    session.add(document)  # type: ignore[attr-defined]
    await session.flush()  # type: ignore[attr-defined]

    now = datetime.now(UTC)
    await session.execute(  # type: ignore[attr-defined]
        text(
            "UPDATE documents SET created_at = :created, "
            "status_changed_at = :changed WHERE id = :id"
        ),
        {
            "created": now - age,
            "changed": now - (since_transition if since_transition is not None else age),
            "id": document.id,
        },
    )
    await session.commit()  # type: ignore[attr-defined]
    await session.refresh(document)  # type: ignore[attr-defined]
    return document


def _stage(staging: Path, document_id: uuid.UUID, *, age: timedelta = timedelta()) -> Path:
    path = staging / f"{document_id}.upload"
    path.write_bytes(b"Hotel bookings are limited to 220 EUR per night.")
    if age:
        stamp = (datetime.now(UTC) - age).timestamp()
        import os

        os.utime(path, (stamp, stamp))
    return path


async def test_stuck_document_is_requeued(session: object, staging: Path) -> None:
    """A document stranded past the threshold is queued again.

    This is the case a lost task leaves behind: the row says PENDING, no worker
    holds it, and without the sweep nothing ever will.
    """
    document = await _make_document(session, status=DocumentStatus.PENDING, age=timedelta(hours=1))
    _stage(staging, document.id)
    service, queue = _service(session, staging)

    result = await service.sweep()

    assert result.requeued == 1
    assert [name for name, _ in queue.queued] == ["ingest_document"]
    await session.refresh(document)  # type: ignore[attr-defined]
    assert document.doc_metadata[REQUEUE_COUNT_KEY] == 1


async def test_recent_document_is_left_alone(session: object, staging: Path) -> None:
    """A document still within the threshold must not be touched.

    Re-queueing something a worker is actively processing duplicates the work
    and the embedding bill, which is why the threshold exceeds the task time
    limit rather than merely being "a few minutes".
    """
    document = await _make_document(
        session, status=DocumentStatus.PROCESSING, age=timedelta(minutes=2)
    )
    _stage(staging, document.id)
    service, queue = _service(session, staging)

    result = await service.sweep()

    assert result.requeued == 0
    assert queue.queued == []


async def test_document_without_its_file_is_abandoned(session: object, staging: Path) -> None:
    """With nothing left to process, the document is failed rather than retried.

    Leaving it PENDING would have every future sweep pick it up again, for ever.
    """
    document = await _make_document(session, status=DocumentStatus.PENDING, age=timedelta(hours=1))
    service, queue = _service(session, staging)

    result = await service.sweep()

    assert result.abandoned == 1
    assert queue.queued == []
    await session.refresh(document)  # type: ignore[attr-defined]
    assert document.status == DocumentStatus.FAILED
    assert "no longer available" in document.doc_metadata["failure_reason"]


async def test_repeatedly_failing_document_stops_being_requeued(
    session: object, staging: Path
) -> None:
    """Re-queueing is bounded: each attempt costs embedding calls."""
    document = await _make_document(
        session,
        status=DocumentStatus.PENDING,
        age=timedelta(hours=1),
        metadata={REQUEUE_COUNT_KEY: 3},
    )
    _stage(staging, document.id)
    service, queue = _service(session, staging, max_reaper_requeues=3)

    result = await service.sweep()

    assert result.abandoned == 1
    assert queue.queued == []
    await session.refresh(document)  # type: ignore[attr-defined]
    assert document.status == DocumentStatus.FAILED


async def test_orphaned_file_is_removed(session: object, staging: Path) -> None:
    """A staged file with no document is deleted.

    This is what accumulated 63 files before the sweep existed.
    """
    orphan = _stage(staging, uuid.uuid4())
    service, _ = _service(session, staging)

    result = await service.sweep()

    assert result.files_removed == 1
    assert not orphan.exists()


async def test_expired_file_is_removed_even_with_a_document(session: object, staging: Path) -> None:
    """A failed document keeps its file for reprocessing -- but not for ever."""
    document = await _make_document(session, status=DocumentStatus.FAILED, age=timedelta(days=5))
    stale = _stage(staging, document.id, age=timedelta(days=5))
    service, _ = _service(session, staging, staged_file_ttl_hours=48)

    result = await service.sweep()

    assert result.files_removed == 1
    assert not stale.exists()


async def test_live_file_is_kept(session: object, staging: Path) -> None:
    """A recent file belonging to a real document must survive the sweep."""
    document = await _make_document(
        session, status=DocumentStatus.PENDING, age=timedelta(minutes=1)
    )
    live = _stage(staging, document.id)
    service, _ = _service(session, staging)

    result = await service.sweep()

    assert result.files_removed == 0
    assert live.exists()


async def test_unrelated_files_are_not_touched(session: object, staging: Path) -> None:
    """Files this code did not create are left alone.

    Deleting by pattern in a shared directory is how a cleanup job turns into
    an incident.
    """
    foreign = staging / "notes.txt"
    foreign.write_text("not ours")
    unparseable = staging / "not-a-uuid.upload"
    unparseable.write_text("also not ours")
    service, _ = _service(session, staging)

    await service.sweep()

    assert foreign.exists()
    assert unparseable.exists()


async def test_document_claimed_recently_is_left_alone(session: object, staging: Path) -> None:
    """A document claimed moments ago is safe, however old the upload is.

    The backlog case, and the reason "stuck" is measured from the last
    transition rather than from created_at: a worker that was down for twenty
    minutes comes back to documents that are already older than the threshold.
    Measuring from the upload would re-queue each one the instant a worker
    started embedding it -- doubling the work and the provider bill precisely
    when the system is catching up and least able to afford it.
    """
    document = await _make_document(
        session,
        status=DocumentStatus.PROCESSING,
        age=timedelta(minutes=20),
        since_transition=timedelta(seconds=30),
    )
    _stage(staging, document.id)
    service, queue = _service(session, staging)

    result = await service.sweep()

    assert result.requeued == 0
    assert queue.queued == []


async def test_a_requeued_document_is_not_queued_again_immediately(
    session: object, staging: Path
) -> None:
    """Re-queueing resets the clock, so the next sweep leaves it alone.

    Without this every sweep queued the same document again -- three passes,
    three tasks -- because created_at never changes. The retry budget would be
    spent within minutes and the work multiplied by however often the sweep
    runs.
    """
    document = await _make_document(session, status=DocumentStatus.PENDING, age=timedelta(hours=1))
    _stage(staging, document.id)
    service, queue = _service(session, staging)

    first = await service.sweep()
    second = await service.sweep()
    third = await service.sweep()

    assert (first.requeued, second.requeued, third.requeued) == (1, 0, 0)
    assert len(queue.queued) == 1


async def test_a_genuinely_hung_document_is_still_recovered(session: object, staging: Path) -> None:
    """Measuring from the transition must not blind the sweep to real hangs.

    A worker killed mid-document leaves PROCESSING untouched for ever; that is
    the case the sweep exists for, and narrowing the window must not lose it.
    """
    document = await _make_document(
        session,
        status=DocumentStatus.PROCESSING,
        age=timedelta(hours=2),
        since_transition=timedelta(minutes=30),
    )
    _stage(staging, document.id)
    service, queue = _service(session, staging)

    result = await service.sweep()

    assert result.requeued == 1
    assert len(queue.queued) == 1


async def test_tasks_are_dispatched_after_the_commit(session: object, staging: Path) -> None:
    """Nothing is queued while the transaction is still open.

    Two reasons, and the project already follows both elsewhere: a transaction
    must not span a network call, and a commit failing after the dispatch would
    roll back the attempt counter while the task is already on its way --
    quietly weakening the re-queue limit.
    """
    document = await _make_document(session, status=DocumentStatus.PENDING, age=timedelta(hours=1))
    _stage(staging, document.id)

    dispatched_while_dirty: list[bool] = []

    class _ObservingQueue(RecordingQueue):
        def enqueue(self, task_name: str, *args: object) -> None:
            dispatched_while_dirty.append(bool(session.dirty))  # type: ignore[attr-defined]
            super().enqueue(task_name, *args)

    service = RecoveryService(
        session=session,  # type: ignore[arg-type]
        task_queue=_ObservingQueue(),
        settings=_settings(staging),
    )

    await service.sweep()

    assert dispatched_while_dirty == [False]
