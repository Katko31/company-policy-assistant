"""Chat orchestration around the RAG pipeline.

Separate from the pipeline because neither persistence nor analytics is part of
answering: the pipeline stays a pure question-to-answer transformation that can
be tested with no database and no stream, while this layer records what
happened around it.

Two kinds of bookkeeping happen here, and neither may cost the user an answer:

  - conversation history -- a failure to store it is logged and swallowed;
  - the analytics event -- handed to a publisher whose contract is never to
    block and never to raise, and guarded here anyway, because "the
    implementation promises not to" is not a guarantee this layer can verify.

Every request produces exactly one event: `rag_request_completed` on success,
`rag_request_failed` on any exception, after which the exception continues to
the client unchanged. Reporting failures is the point -- an analytics stream
that only sees successes reports a 100% success rate during an outage.
"""

import time
import uuid
from collections.abc import Callable

from app.core.exceptions import AppError, GuardrailViolation, LLMError
from app.core.logging import get_logger
from app.core.metrics import record_chat_request, record_llm_tokens
from app.core.tracing import mark_error, span
from app.integrations.streaming.base import EventPublisher
from app.pipelines.rag_pipeline import RagPipeline, RagResult
from app.repositories.conversation_repository import ConversationRepository
from app.schemas.events import EventType, RagRequestEvent, RequestStatus

logger = get_logger(__name__)


class RagService:
    """Answers questions, records the exchange, and reports the outcome."""

    def __init__(
        self,
        *,
        pipeline: RagPipeline,
        conversations: ConversationRepository,
        publisher: EventPublisher,
        provider: str,
    ) -> None:
        self._pipeline = pipeline
        self._conversations = conversations
        self._publisher = publisher
        self._provider = provider

    async def ask(
        self,
        question: str,
        *,
        conversation_id: uuid.UUID | None = None,
    ) -> RagResult:
        """Answer a question, store it in the conversation, and publish an event."""
        request_id = uuid.uuid4()
        started = time.perf_counter()

        # The span's outcome attributes use the event's vocabulary (status,
        # error_code), so a trace and its analytics event say the same thing.
        with span("rag.request", {"rag.request_id": str(request_id)}) as current:
            try:
                result = await self._pipeline.answer(
                    question, conversation_id=conversation_id, request_id=request_id
                )
            except Exception as exc:
                latency_ms = int((time.perf_counter() - started) * 1000)
                status, error_code = self._publish_failure(
                    exc,
                    request_id=request_id,
                    conversation_id=conversation_id,
                    latency_ms=latency_ms,
                )
                current.set_attribute("rag.status", status.value)
                # Recorded inside the span, so the histogram's exemplars link
                # to this trace.
                record_chat_request(
                    status=status.value,
                    error_code=error_code,
                    duration_seconds=latency_ms / 1000,
                )
                raise

            stored = await self._record_exchange(question, result)
            # One latency for the event and the metric, so they cannot differ.
            latency_ms = int((time.perf_counter() - started) * 1000)
            self._publish_success(result, latency_ms=latency_ms, stored=stored)
            self._record_success_metrics(result, latency_ms=latency_ms, stored=stored)
            current.set_attributes(
                {
                    "rag.status": RequestStatus.SUCCESS.value,
                    "rag.retrieved_chunks": result.retrieved_count,
                    "rag.sufficient_context": result.sufficient_context,
                    "rag.conversation_stored": stored,
                }
            )
            if not stored:
                # Not an error status: the user got the answer. The attribute
                # is what makes these requests findable in Tempo.
                current.set_attribute("error.type", "conversation_storage_error")
        return result

    @staticmethod
    def _record_success_metrics(result: RagResult, *, latency_ms: int, stored: bool) -> None:
        called_model = result.retrieved_count > 0
        record_chat_request(
            status=RequestStatus.SUCCESS.value,
            error_code=None if stored else "conversation_storage_error",
            duration_seconds=latency_ms / 1000,
            retrieved_chunks=result.retrieved_count,
            # Same rule as the event's llm_latency: only requests that reached
            # the model, judged by retrieval, not by a non-zero latency.
            llm_duration_seconds=result.llm_latency_ms / 1000 if called_model else None,
            stored=stored,
        )
        if called_model:
            record_llm_tokens(
                model=result.model,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
            )

    async def _record_exchange(self, question: str, result: RagResult) -> bool:
        with span("conversation.store") as current:
            try:
                await self._conversations.store_exchange(
                    result.conversation_id,
                    question=question,
                    answer=result.answer,
                    metadata={
                        "request_id": str(result.request_id),
                        "model": result.model,
                        "sources": [passage.source_id for passage in result.passages],
                        "input_tokens": result.input_tokens,
                        "output_tokens": result.output_tokens,
                        "latency_ms": result.latency_ms,
                        "retry_count": result.retry_count,
                        "sufficient_context": result.sufficient_context,
                    },
                )
            except Exception as exc:
                # The answer exists and the model call is already billed.
                # Failing the request now would discard a correct result over
                # bookkeeping.
                logger.exception(
                    "Failed to record the conversation; returning the answer anyway",
                    extra={"request_id": str(result.request_id)},
                    exc_info=exc,
                )
                mark_error(current, exc)
                return False
            return True

    def _publish_success(self, result: RagResult, *, latency_ms: int, stored: bool) -> None:
        self._publish(
            lambda: RagRequestEvent(
                event_type=EventType.COMPLETED,
                status=RequestStatus.SUCCESS,
                error_code=None if stored else "conversation_storage_error",
                request_id=result.request_id,
                conversation_id=result.conversation_id,
                provider=self._provider,
                model=result.model,
                latency_ms=latency_ms,
                llm_latency_ms=result.llm_latency_ms,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                retrieved_chunks=result.retrieved_count,
                rejected_by_threshold=result.rejected_by_threshold,
                sufficient_context=result.sufficient_context,
                retry_count=result.retry_count,
                rate_limit_count=result.rate_limit_count,
            ),
            request_id=result.request_id,
        )

    def _publish_failure(
        self,
        error: Exception,
        *,
        request_id: uuid.UUID,
        conversation_id: uuid.UUID | None,
        latency_ms: int,
    ) -> tuple[RequestStatus, str]:
        if isinstance(error, GuardrailViolation):
            status = RequestStatus.REJECTED
        else:
            status = RequestStatus.ERROR
        # A stable code, never the message: the stream is not a place for text
        # that may have come from a vendor.
        error_code = error.error_code if isinstance(error, AppError) else "internal_error"
        retry_count = error.retry_count if isinstance(error, LLMError) else 0
        rate_limit_count = error.rate_limit_count if isinstance(error, LLMError) else 0

        self._publish(
            lambda: RagRequestEvent(
                event_type=EventType.FAILED,
                status=status,
                request_id=request_id,
                conversation_id=conversation_id,
                provider=self._provider,
                model=self._pipeline.model_name,
                latency_ms=latency_ms,
                retry_count=retry_count,
                rate_limit_count=rate_limit_count,
                error_code=error_code,
            ),
            request_id=request_id,
        )
        return status, error_code

    def _publish(self, build: Callable[[], RagRequestEvent], *, request_id: uuid.UUID) -> None:
        """Build and hand over an event; nothing that goes wrong here propagates.

        Building is inside the guard too: a validation error in the event (a
        negative latency from a clock adjustment, say) is an analytics bug, and
        must not turn into a user-facing 500 -- least of all on the failure
        path, where it would replace the real error the client should see.
        """
        try:
            self._publisher.publish(build())
        except Exception as exc:
            logger.exception(
                "Failed to publish the analytics event; the request is unaffected",
                extra={"request_id": str(request_id)},
                exc_info=exc,
            )
