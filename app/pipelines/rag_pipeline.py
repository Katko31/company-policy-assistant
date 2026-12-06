"""The retrieval-augmented generation pipeline.

    input guardrails -> embed question -> vector search -> context guardrails
    -> prompt -> LLM -> output guardrails -> answer with citations

Each stage can end the request. That is the design: an empty retrieval or an
ungrounded answer must produce an honest "I don't know", never a plausible
invention. For a policy assistant a confident wrong answer is the worst possible
output -- worse than an error, because nobody investigates it.

No database transaction is held across the model call, but achieving that takes
more care than in ingestion. There the fix was ordering -- all remote work
first, then a short write. Here retrieval *must* precede the model, so the
request necessarily touches the database on both sides of it.

The shape is therefore three phases rather than two:

    short read transaction -> commit -> model call (no transaction)
    -> short write transaction

The commit after retrieval is the load-bearing line. Without it the SELECT's
transaction stays open through the whole generation -- `idle in transaction`
for seconds, or tens of seconds under retries -- which trips the
`idle_in_transaction_session_timeout` from step 2 and holds one of fifteen
pooled connections while the database does nothing. Fifteen concurrent chats
would then exhaust the pool against a completely idle database.
"""

import time
import uuid
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import LLMError
from app.core.logging import get_logger
from app.core.tracing import span
from app.guardrails.context_guardrails import ContextPassage, build_context
from app.guardrails.input_guardrails import check_question
from app.guardrails.output_guardrails import validate_answer
from app.integrations.embeddings.base import EmbeddingClient
from app.integrations.llm.base import LLMClient
from app.integrations.vector_store.base import RetrievedChunk, VectorStore
from app.prompts.answer_prompt import PromptBuilder

logger = get_logger(__name__)

# Enough for a policy answer with its conditions; low enough that a model
# looping on itself is cut off rather than billed for.
MAX_ANSWER_TOKENS = 700


@dataclass(frozen=True, slots=True)
class RagResult:
    """The outcome of one question, including what it took to produce."""

    answer: str
    passages: list[ContextPassage]
    sufficient_context: bool
    conversation_id: uuid.UUID
    request_id: uuid.UUID

    model: str
    # retry_count and rate_limit_count cover the whole request: the query
    # embedding and the model call. A 429 on either delays the same answer.
    input_tokens: int = 0
    output_tokens: int = 0
    retrieved_count: int = 0
    rejected_by_threshold: int = 0
    latency_ms: int = 0
    llm_latency_ms: int = 0
    retry_count: int = 0
    rate_limit_count: int = 0
    invented_sources: list[str] = field(default_factory=list)

    @property
    def empty_retrieval(self) -> bool:
        """Nothing survived the similarity threshold.

        Tracked separately from `sufficient_context`: this one means retrieval
        found nothing, which points at the index or the threshold, while the
        other can also mean the model judged the passages unhelpful.
        """
        return self.retrieved_count == 0


class RagPipeline:
    """Answers questions from indexed policy documents."""

    def __init__(
        self,
        *,
        settings: Settings,
        embedding_client: EmbeddingClient,
        llm_client: LLMClient,
        vector_store: VectorStore,
        session: AsyncSession | None = None,
        prompt_builder: PromptBuilder | None = None,
    ) -> None:
        self._settings = settings
        self._embeddings = embedding_client
        self._llm = llm_client
        self._store = vector_store
        # Needed only to end the read transaction before the model call. The
        # pipeline performs no writes of its own; persistence belongs to
        # RagService. Optional so tests can drive the pipeline with a stub
        # store and no database at all.
        self._session = session
        self._prompts = prompt_builder or PromptBuilder()

    async def _search(self, vector: list[float]) -> list[RetrievedChunk]:
        """Fetch the top_k nearest chunks with no similarity floor."""
        return await self._store.search(
            vector,
            limit=self._settings.retrieval_top_k,
            # No floor here: the threshold has one owner, `build_context`. The
            # store applies `min_similarity` in Python *after* the LIMIT, so
            # filtering there saves no database work at all -- it only hides
            # what was cut, and the guardrail then reported 0 rejections for
            # every request. The top_k rows are fetched either way.
            # Negative infinity, not 0.0: cosine similarity ranges over
            # [-1, 1], so 0.0 would still drop passages pointing away from the
            # query, and -1.0 can miss an exactly opposite vector to rounding.
            min_similarity=float("-inf"),
        )

    @property
    def model_name(self) -> str:
        """The configured chat model, for reporting requests that never reached it."""
        return self._llm.model_name

    async def answer(
        self,
        question: str,
        *,
        conversation_id: uuid.UUID | None = None,
        request_id: uuid.UUID | None = None,
    ) -> RagResult:
        """Answer one question.

        `request_id` is accepted from the caller so that a failure can be
        reported under the same id the request would have succeeded with: the
        pipeline raises before it can return one.

        Raises:
            GuardrailViolation: The question was rejected before any work.
            LLMError: The model could not be reached.
        """
        started = time.perf_counter()
        request_id = request_id or uuid.uuid4()
        conversation = conversation_id or uuid.uuid4()

        # One span per step, in the order the steps run: read -> commit ->
        # model. The spans mirror the transaction boundaries; they never move
        # them. Attributes are counts and scores only, never text.
        with span("guardrails.input"):
            checked = check_question(question, max_length=self._settings.max_question_length)

        with span("embedding.query", {"embedding.model": self._embeddings.model_name}) as current:
            query = await self._embeddings.embed_query(checked.question)
            current.set_attributes(
                {"retry.count": query.retry_count, "retry.rate_limited": query.rate_limit_count}
            )

        with span(
            "retrieval.search", {"retrieval.top_k": self._settings.retrieval_top_k}
        ) as current:
            chunks = await self._search(query.vector)
            current.set_attribute("retrieval.hits", len(chunks))
            if chunks:
                current.set_attribute(
                    "retrieval.best_similarity", max(c.similarity for c in chunks)
                )

        # End the read transaction before any network work. A SELECT opens one
        # implicitly, and leaving it open across the model call is precisely the
        # failure this pipeline's docstring describes. Committing a read-only
        # transaction costs one round trip and returns the connection to the
        # pool; the write below simply starts a new one.
        if self._session is not None:
            with span("db.commit_read"):
                await self._session.commit()

        with span("guardrails.context") as current:
            context = build_context(
                chunks,
                min_similarity=self._settings.similarity_threshold,
                max_chars=self._settings.max_context_chars,
            )
            current.set_attributes(
                {
                    "retrieval.passages": len(context.passages),
                    "retrieval.rejected_by_threshold": context.rejected_by_threshold,
                }
            )

        if context.is_empty:
            # No model call at all: there is nothing to ground an answer in, so
            # asking would only invite an invention and cost money.
            logger.info(
                "Empty retrieval; skipping generation",
                extra={
                    "request_id": str(request_id),
                    "rag_rejected_by_threshold": context.rejected_by_threshold,
                },
            )
            validated = validate_answer("", [], context_was_empty=True)
            return RagResult(
                answer=validated.answer,
                passages=[],
                sufficient_context=False,
                conversation_id=conversation,
                request_id=request_id,
                model=self._llm.model_name,
                retrieved_count=0,
                rejected_by_threshold=context.rejected_by_threshold,
                latency_ms=int((time.perf_counter() - started) * 1000),
                retry_count=query.retry_count,
                rate_limit_count=query.rate_limit_count,
            )

        with span("prompt.build"):
            messages = self._prompts.build(checked.question, context.passages)

        with span("llm.generate", {"gen_ai.request.model": self._llm.model_name}) as current:
            try:
                response = await self._llm.generate(
                    messages,
                    temperature=0.0,
                    max_output_tokens=MAX_ANSWER_TOKENS,
                    json_mode=True,
                )
            except LLMError as exc:
                current.set_attributes(
                    {"retry.count": exc.retry_count, "retry.rate_limited": exc.rate_limit_count}
                )
                # The model's error knows only its own retries. The embedding
                # call before it may already have been throttled for the same
                # request.
                exc.retry_count += query.retry_count
                exc.rate_limit_count += query.rate_limit_count
                raise
            current.set_attributes(
                {
                    "gen_ai.response.model": response.model,
                    "gen_ai.usage.input_tokens": response.input_tokens,
                    "gen_ai.usage.output_tokens": response.output_tokens,
                    "gen_ai.response.finish_reasons": [response.finish_reason],
                    "retry.count": response.retry_count,
                    "retry.rate_limited": response.rate_limit_count,
                }
            )

        if response.was_truncated:
            # Worth naming: a truncated reply is usually invalid JSON, and
            # "could not be parsed" would point at the wrong cause.
            logger.warning(
                "Model output was truncated by the token limit",
                extra={"request_id": str(request_id)},
            )

        with span("guardrails.output") as current:
            validated = validate_answer(response.text, context.passages, context_was_empty=False)
            current.set_attributes(
                {
                    "rag.sufficient_context": validated.sufficient_context,
                    "rag.cited_sources": len(validated.cited_passages),
                    "rag.invented_sources": len(validated.invented_sources),
                }
            )

        total_ms = int((time.perf_counter() - started) * 1000)
        logger.info(
            "RAG request completed",
            extra={
                "request_id": str(request_id),
                "rag_retrieved_chunks": len(context.passages),
                "rag_rejected_by_threshold": context.rejected_by_threshold,
                "rag_sufficient_context": validated.sufficient_context,
                "rag_cited_sources": len(validated.cited_passages),
                "llm_input_tokens": response.input_tokens,
                "llm_output_tokens": response.output_tokens,
                "llm_retry_count": response.retry_count,
                "latency_ms": total_ms,
            },
        )

        return RagResult(
            answer=validated.answer,
            passages=validated.cited_passages,
            sufficient_context=validated.sufficient_context,
            conversation_id=conversation,
            request_id=request_id,
            model=response.model,
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            retrieved_count=len(context.passages),
            rejected_by_threshold=context.rejected_by_threshold,
            latency_ms=total_ms,
            llm_latency_ms=response.latency_ms,
            retry_count=query.retry_count + response.retry_count,
            rate_limit_count=query.rate_limit_count + response.rate_limit_count,
            invented_sources=validated.invented_sources,
        )
