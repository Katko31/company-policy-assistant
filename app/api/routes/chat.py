"""Chat endpoint.

Thin: validate the HTTP payload, call the service, shape the response. Every
policy decision -- what counts as a valid question, what may enter the prompt,
what makes an answer acceptable -- lives in the guardrails.
"""

from fastapi import APIRouter, status

from app.api.dependencies import RagServiceDep
from app.api.responses import INVALID_REQUEST, MALFORMED_BODY, error_responses
from app.core.logging import get_logger
from app.schemas.chat import ChatRequest, ChatResponse, Source

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1", tags=["chat"])


@router.post(
    "/chat",
    response_model=ChatResponse,
    status_code=status.HTTP_200_OK,
    summary="Ask a question about company policy",
    responses=error_responses(
        {
            400: MALFORMED_BODY,
            422: f"The question was rejected by the input guardrails. {INVALID_REQUEST}",
            429: "The language model is rate limiting this service; retry later",
            502: "The language model is unavailable",
            504: "The language model did not respond in time",
        }
    ),
)
async def chat(request: ChatRequest, service: RagServiceDep) -> ChatResponse:
    """Answer a policy question from the indexed documents.

    Returns 200 with `sufficient_context: false` when the documents do not cover
    the question. That is a successful outcome, not an error: the service
    correctly established it cannot answer, which is exactly the behaviour
    wanted from a policy assistant.
    """
    result = await service.ask(request.question, conversation_id=request.conversation_id)

    return ChatResponse(
        answer=result.answer,
        sources=[
            Source(
                document=passage.document_filename,
                chunk_id=passage.chunk_id,
                context_ref=passage.source_id,
                page=passage.page,
                similarity=round(passage.similarity, 4),
            )
            for passage in result.passages
        ],
        conversation_id=result.conversation_id,
        request_id=result.request_id,
        sufficient_context=result.sufficient_context,
    )
