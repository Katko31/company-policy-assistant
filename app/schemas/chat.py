"""Request and response schemas for the chat endpoint."""

import uuid

from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    """A question about company policy."""

    question: str = Field(
        min_length=1,
        max_length=10_000,
        description="The question to answer.",
        examples=["Can I book a €240 hotel in Paris?"],
    )
    conversation_id: uuid.UUID | None = Field(
        default=None,
        description="Groups related questions. A new id is generated when omitted.",
    )


class Source(BaseModel):
    """A passage the answer relies on."""

    document: str = Field(description="File the passage came from")
    chunk_id: uuid.UUID = Field(
        description="Stable identifier of the passage, usable across requests"
    )
    context_ref: str = Field(
        description=(
            "Label the model cited within this request, such as 'chunk-1'. "
            "Positional and not stable between requests; use chunk_id to refer "
            "to the passage itself."
        )
    )
    page: int | None = Field(default=None, description="Page, when the format has pages")
    similarity: float = Field(description="Cosine similarity to the question")


class ChatResponse(BaseModel):
    """An answer with its sources."""

    answer: str
    sources: list[Source] = Field(
        default_factory=list,
        description=(
            "Passages supporting the answer. Empty when the policy documents "
            "did not contain enough information."
        ),
    )
    conversation_id: uuid.UUID
    request_id: uuid.UUID = Field(description="Identifies this request in logs and analytics")
    sufficient_context: bool = Field(
        description="False when the answer could not be grounded in the documents"
    )
