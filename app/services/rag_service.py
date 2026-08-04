"""Chat orchestration around the RAG pipeline.

Separate from the pipeline because persistence is not part of answering: the
pipeline stays a pure question-to-answer transformation that can be tested with
no database, while this layer adds conversation history around it.

Recording history must never lose an answer that was already produced and paid
for, so a failure to persist is logged and swallowed rather than raised.
"""

import uuid

from app.core.logging import get_logger
from app.pipelines.rag_pipeline import RagPipeline, RagResult
from app.repositories.conversation_repository import ConversationRepository

logger = get_logger(__name__)


class RagService:
    """Answers questions and records the exchange."""

    def __init__(
        self,
        *,
        pipeline: RagPipeline,
        conversations: ConversationRepository,
    ) -> None:
        self._pipeline = pipeline
        self._conversations = conversations

    async def ask(
        self,
        question: str,
        *,
        conversation_id: uuid.UUID | None = None,
    ) -> RagResult:
        """Answer a question and store it in the conversation."""
        result = await self._pipeline.answer(question, conversation_id=conversation_id)

        try:
            conversation = await self._conversations.get_or_create(result.conversation_id)
            await self._conversations.add_exchange(
                conversation,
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
            # The answer exists and the model call is already billed. Failing
            # the request now would discard a correct result over bookkeeping.
            logger.exception(
                "Failed to record the conversation; returning the answer anyway",
                extra={"request_id": str(result.request_id)},
                exc_info=exc,
            )

        return result
