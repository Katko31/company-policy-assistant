"""The one shape every error response has.

Domain errors, request validation failures, unknown routes and unhandled
exceptions all answer with this body, so a client parses one format. It is
declared on every route (`app/api/responses.py`), which puts it in the OpenAPI
document and from there into the frontend's generated types.
"""

from pydantic import BaseModel, Field


class ErrorDetail(BaseModel):
    """What went wrong, in words safe to show to a caller."""

    code: str = Field(
        description="Stable machine-readable code, e.g. guardrail_violation or llm_timeout",
    )
    message: str = Field(
        description="Explanation written by the service; never a vendor error or the input",
    )


class ErrorResponse(BaseModel):
    """Body of every 4xx and 5xx response, except a failing /health."""

    error: ErrorDetail
