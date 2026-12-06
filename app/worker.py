"""Celery application and background tasks.

Started with:

    celery --app=app.worker.celery_app worker --loglevel=info

Celery is synchronous while everything below it here is async, so each task
opens its own event loop with `asyncio.run`. That is correct for a prefork
worker -- each task runs in its own process and owns its loop -- but it means a
task must never reuse a resource created in another loop. Hence the engine,
embedding client and session factory are built per task rather than shared:
correctness first, and the cost is negligible next to the embedding calls.

`acks_late` is on, so a task is acknowledged only after it finishes. If a worker
is killed mid-document the task is redelivered rather than lost. The tradeoff is
that a task must tolerate being run twice, which here means re-processing a
document -- wasteful but not corrupting, since the second run overwrites the
same row and replaces its chunks.
"""

import asyncio
import uuid
from pathlib import Path
from typing import Any

from celery import Celery
from celery.signals import beat_init, worker_process_init, worker_process_shutdown
from celery.signals import setup_logging as celery_setup_logging
from sqlalchemy.exc import OperationalError

from app.core.config import Settings, get_settings
from app.core.exceptions import (
    AppError,
    IngestionError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from app.core.logging import get_logger, setup_logging
from app.core.metrics import prime_worker_series, record_ingestion, record_sweep
from app.core.telemetry import TelemetryHandle, setup_telemetry
from app.core.tracing import span
from app.db.models import DocumentStatus
from app.db.session import create_engine, create_session_factory, dispose_engine
from app.integrations.embeddings.base import EmbeddingClient
from app.integrations.embeddings.factory import create_embedding_client
from app.integrations.tasks.base import TaskQueue
from app.integrations.tasks.celery_queue import CeleryTaskQueue
from app.integrations.vector_store.pgvector_store import PgVectorStore
from app.pipelines.ingestion_pipeline import IngestionPipeline
from app.repositories.document_repository import DocumentRepository
from app.services.recovery_service import RecoveryService

logger = get_logger(__name__)

_settings = get_settings()

celery_app = Celery(
    "policy_assistant",
    broker=_settings.celery_broker_url,
    backend=_settings.celery_result_backend,
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    result_expires=_settings.celery_result_expires_seconds,
    # Hard ceiling on a single document. Without it one stuck task holds a
    # worker process forever, and with concurrency=2 that is half the capacity.
    task_time_limit=_settings.celery_task_time_limit_seconds,
    # Warn shortly before the hard kill so the reason is in the log.
    task_soft_time_limit=_settings.celery_task_time_limit_seconds - 30,
    task_acks_late=True,
    # One task at a time per process: ingestion is memory-hungry (the whole file
    # plus its vectors) and prefetching several would multiply that.
    worker_prefetch_multiplier=1,
    # Runs tasks inline in the caller. Tests use it; production must not, since
    # it would make uploads synchronous again while looking asynchronous.
    task_always_eager=_settings.celery_task_always_eager,
    task_eager_propagates=True,
)


@celery_setup_logging.connect
def _configure_logging(**_: object) -> None:
    """Give worker logs the same JSON shape as the API's.

    Celery installs its own handlers otherwise, so worker output would be
    formatted differently from everything else and stop being greppable.
    """
    setup_logging(get_settings())


_telemetry: TelemetryHandle | None = None


@worker_process_init.connect
def _start_worker_telemetry(**_: object) -> None:
    """Install telemetry in each pool process, after the fork.

    Not in the parent: the export threads would not survive the fork, and every
    child would hold providers that buffer spans forever and never send them.
    The prefork pool (the default, and what Compose runs) fires this signal; the
    solo and thread pools do not and run without telemetry.
    """
    global _telemetry
    _telemetry = setup_telemetry(get_settings(), "policy-assistant-worker")
    if _telemetry.enabled:
        prime_worker_series()


@worker_process_shutdown.connect
def _stop_worker_telemetry(**_: object) -> None:
    if _telemetry is not None:
        _telemetry.shutdown(get_settings().otel_export_timeout_seconds)


@beat_init.connect
def _start_beat_telemetry(**_: object) -> None:
    """Beat publishes the sweep, so the sweep's trace starts in Beat.

    The handle's exit hook flushes on interpreter exit, which is how Beat stops.
    """
    setup_telemetry(get_settings(), "policy-assistant-beat")


celery_app.conf.beat_schedule = {
    # Sweeps for work that fell through the cracks: a task lost to a broker
    # restart, a worker killed mid-document, staged files nobody will read.
    "recover-stranded-documents": {
        "task": "recover_stranded_documents",
        "schedule": float(_settings.reaper_interval_seconds),
    },
}


MAX_TASK_RETRIES = 3

# Failures worth another attempt at *task* level, on top of the per-call retries
# inside the embedding client. Named by the types this code actually raises:
# an earlier version listed the builtin ConnectionError and TimeoutError, which
# nothing here produces -- the embedding client normalises rate limits into
# LLMRateLimitError, and SQLAlchemy raises OperationalError. The retry was
# configured, documented, and could never fire.
RETRYABLE_TASK_ERRORS = (
    LLMRateLimitError,
    LLMTimeoutError,
    # The database went away between transactions: worth one more attempt.
    OperationalError,
)


@celery_app.task(
    name="ingest_document",
    bind=True,
    autoretry_for=RETRYABLE_TASK_ERRORS,
    retry_backoff=True,
    retry_backoff_max=60,
    retry_jitter=True,
    max_retries=MAX_TASK_RETRIES,
)
def ingest_document(self: Any, document_id: str, stored_path: str) -> dict[str, Any]:
    """Extract, embed and index a previously uploaded file.

    Args:
        document_id: Row created by the API when it accepted the upload.
        stored_path: Where the API put the bytes.

    Returns:
        A small summary; the authoritative state is the document row, which the
        client polls. The result backend is for debugging, not for the client.
    """
    # A retry is still coming, so the document must not be marked FAILED yet: a
    # polling client would otherwise watch it flicker FAILED -> PROCESSING ->
    # READY and reasonably conclude something is broken.
    attempts_left = MAX_TASK_RETRIES - self.request.retries

    return asyncio.run(
        _ingest(
            uuid.UUID(document_id),
            Path(stored_path),
            attempts_left=attempts_left,
        )
    )


async def _ingest(
    document_id: uuid.UUID,
    stored_path: Path,
    embedding_client: EmbeddingClient | None = None,
    *,
    attempts_left: int = 0,
) -> dict[str, Any]:
    """Async body of the task.

    Args:
        document_id: Row to fill in.
        stored_path: Where the API staged the bytes.
        embedding_client: Override for tests. The worker builds its own from
            configuration; without this seam a test run with LLM_PROVIDER=openai
            would call the paid service, which the specification forbids and
            which the API's dependency overrides cannot reach -- they apply to
            requests, and this code runs outside one.
        attempts_left: Task retries still available. Used to decide whether a
            failure is final: recording FAILED while another attempt is coming
            would make the status flicker for a polling client.
    """
    settings = get_settings()
    engine = create_engine(settings)
    factory = create_session_factory(engine)

    try:
        try:
            content = _read_upload(stored_path)
        except IngestionError:
            record_ingestion("failed")
            raise

        # Claim the document. A short transaction of its own, committed before
        # any slow work starts, so the status is visible to a polling client
        # while the document is being processed.
        try:
            with span("ingestion.claim"):
                claimed = await _claim(factory, document_id)
        except Exception as exc:
            # Usually the database is away; counted so a run that never got
            # as far as processing does not vanish from the outcome metric.
            record_ingestion("retry" if _will_be_retried(exc, attempts_left) else "failed")
            raise
        if claimed is None:
            record_ingestion("missing")
            _discard_upload(stored_path)
            return {"document_id": str(document_id), "status": "missing"}
        filename, declared_type = claimed

        client = embedding_client or create_embedding_client(settings)

        try:
            async with factory() as session:
                pipeline = IngestionPipeline(
                    session=session,
                    embedding_client=client,
                    repository=DocumentRepository(session),
                    vector_store=PgVectorStore(session),
                )
                result = await pipeline.ingest_into(
                    document_id=document_id,
                    content=content,
                    filename=filename,
                    declared_content_type=declared_type,
                )
                await session.commit()

        except Exception as exc:
            if _will_be_retried(exc, attempts_left):
                logger.warning(
                    "Processing failed; the task will be retried",
                    extra={
                        "document_id": str(document_id),
                        "attempts_left": attempts_left,
                        "detail": type(exc).__name__,
                    },
                )
                record_ingestion("retry")
                raise

            # Final failure, recorded in a separate committed transaction --
            # the whole reason a FAILED status is meaningful now that a worker
            # owns it rather than the rolled-back request.
            await _record_failure(factory, document_id, exc)
            record_ingestion("failed")
            raise

        _discard_upload(stored_path)
        record_ingestion("ready", chunks=result.chunk_count)

        logger.info(
            "Document processed",
            extra={
                "document_id": str(document_id),
                "chunk_count": result.chunk_count,
            },
        )
        return {
            "document_id": str(document_id),
            "status": DocumentStatus.READY.value,
            "chunk_count": result.chunk_count,
        }

    finally:
        await dispose_engine(engine)


async def _claim(factory: Any, document_id: uuid.UUID) -> tuple[str, str | None] | None:
    """Mark the document PROCESSING; returns its name and declared type.

    None means the row was deleted between accepting the upload and running
    the task: nothing to do, and nothing to report to.
    """
    async with factory() as session:
        repository = DocumentRepository(session)
        document = await repository.get(document_id)
        if document is None:
            logger.warning(
                "Document no longer exists; dropping the task",
                extra={"document_id": str(document_id)},
            )
            return None

        filename = document.filename
        declared_type = document.content_type
        await repository.mark_processing(document)
        await session.commit()
    return filename, declared_type


def _will_be_retried(error: Exception, attempts_left: int) -> bool:
    """Whether Celery will hand this task back for another attempt.

    Mirrors `autoretry_for` deliberately: the decision has to be made here,
    before the exception leaves the function, and Celery cannot be asked.
    """
    return attempts_left > 0 and isinstance(error, RETRYABLE_TASK_ERRORS)


def _read_upload(stored_path: Path) -> bytes:
    """Read the staged file.

    Raises:
        IngestionError: The file is gone. Treated as a permanent failure: a
            retry would look for the same missing path.
    """
    try:
        return stored_path.read_bytes()
    except OSError as exc:
        raise IngestionError(
            "The uploaded file is no longer available for processing.",
            detail=f"{type(exc).__name__} reading {stored_path.name}",
        ) from exc


def _discard_upload(stored_path: Path) -> None:
    """Delete the staged file once it is no longer needed.

    Failure to delete is logged, never raised: the document is already indexed,
    and losing that over a leftover temporary file would be absurd.
    """
    try:
        stored_path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning(
            "Could not remove the staged upload",
            extra={"detail": f"{type(exc).__name__}: {stored_path.name}"},
        )


async def _record_failure(factory: Any, document_id: uuid.UUID, error: Exception) -> None:
    """Mark the document failed, in a transaction of its own.

    The staged file is deliberately *not* deleted: a failed document may be
    worth reprocessing once the cause is fixed.
    """
    reason = error.message if isinstance(error, AppError) else "unexpected processing error"
    detail = error.detail if isinstance(error, AppError) else type(error).__name__

    try:
        async with factory() as session:
            repository = DocumentRepository(session)
            document = await repository.get(document_id)
            if document is not None:
                await repository.mark_failed(document, reason)
                await session.commit()
    except Exception as exc:
        # Nothing further to do: the task is failing anyway, and this must not
        # replace the original error with a bookkeeping one.
        logger.exception(
            "Could not record the failure",
            extra={"document_id": str(document_id)},
            exc_info=exc,
        )
        return

    logger.warning(
        "Document processing failed",
        extra={"document_id": str(document_id), "reason": reason, "detail": detail},
    )


def upload_directory(settings: Settings | None = None) -> Path:
    """Directory where uploads are staged for the worker."""
    resolved = settings or get_settings()
    path = Path(resolved.upload_storage_path)
    path.mkdir(parents=True, exist_ok=True)
    return path


@celery_app.task(name="recover_stranded_documents")
def recover_stranded_documents() -> dict[str, int]:
    """Re-queue stranded documents and delete staged files nobody needs.

    Runs on a schedule from Celery Beat. Deliberately not retried: the next
    sweep is a few minutes away and will find anything this one missed, so a
    failed sweep is not worth compounding with retries.
    """
    return asyncio.run(_sweep())


async def _sweep(task_queue: TaskQueue | None = None) -> dict[str, int]:
    """Async body of the recovery sweep.

    Args:
        task_queue: Override for tests, which must not need a broker.
    """
    settings = get_settings()
    engine = create_engine(settings)
    factory = create_session_factory(engine)

    try:
        with span("recovery.sweep") as current:
            async with factory() as session:
                service = RecoveryService(
                    session=session,
                    task_queue=task_queue or CeleryTaskQueue(celery_app),
                    settings=settings,
                )
                result = await service.sweep()
            record_sweep(
                requeued=result.requeued,
                abandoned=result.abandoned,
                files_removed=result.files_removed,
            )
            current.set_attributes(
                {
                    "recovery.requeued": result.requeued,
                    "recovery.abandoned": result.abandoned,
                    "recovery.files_removed": result.files_removed,
                }
            )

        return {
            "requeued": result.requeued,
            "abandoned": result.abandoned,
            "files_removed": result.files_removed,
        }
    finally:
        await dispose_engine(engine)
