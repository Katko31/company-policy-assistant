"""Analytics summary response schemas.

Every rate is an unrounded fraction in [0, 1] and is `null` when its
denominator is zero: "no successful requests" and "every request failed" are
different answers, and reporting both as 0 would hide the difference.
"""

from datetime import date

from pydantic import BaseModel, ConfigDict, Field


class AnalyticsWindow(BaseModel):
    """The days the summary covers, as UTC dates, both ends inclusive."""

    model_config = ConfigDict(populate_by_name=True)

    from_: date = Field(alias="from", serialization_alias="from", description="First day")
    to: date = Field(description="Last day")


class StatusCounts(BaseModel):
    """Requests by how they ended."""

    success: int = Field(description="Answered, including 'the documents do not cover this'")
    rejected: int = Field(description="Refused by the input guardrails")
    error: int = Field(description="Failed: model, vector store or internal error")


class LatencyStats(BaseModel):
    """A latency distribution, in milliseconds; which requests it covers is
    stated on the field that holds it."""

    avg_ms: float | None = Field(description="Mean; null when no request qualified")
    p95_ms: int | None = Field(
        description="95th percentile by nearest rank: the value at position "
        "ceil(0.95 * n) of the sorted sample, always an observed latency. Null when "
        "no request qualified"
    )


class TokenTotals(BaseModel):
    """Tokens billed by the chat model."""

    input: int
    output: int


class RetryStats(BaseModel):
    """Retries of model calls."""

    total: int = Field(description="Retries across all requests")
    requests_with_retries: int = Field(description="Requests that needed at least one")


class RateLimitStats(BaseModel):
    """HTTP 429 responses from the provider, including those a retry absorbed."""

    total: int = Field(description="429 responses across all requests")
    requests_with_rate_limits: int = Field(description="Requests that saw at least one")


class AnalyticsSummaryResponse(BaseModel):
    """Aggregate view of chat requests over a window of days."""

    window: AnalyticsWindow
    total_requests: int
    by_status: StatusCounts
    requests_by_model: dict[str, int] = Field(
        description="Requests by chat model, all statuses; sums to total_requests"
    )
    success_rate: float | None = Field(
        description="success / (success + error). Guardrail rejections are excluded: a "
        "refused injection is the system working, not failing."
    )
    rejection_rate: float | None = Field(description="rejected / total_requests")
    errors_by_code: dict[str, int] = Field(description="Failed requests by stable error code")
    latency: LatencyStats = Field(
        description="Time the chat service spent on a request, from receiving the "
        "question through the commit or rollback of its history write. Successful requests only: a "
        "rejection returns in microseconds and a failure stops wherever it broke, so "
        "mixing them in would make a struggling service look faster"
    )
    llm_latency: LatencyStats = Field(
        description="Duration of the chat-model call, over successful requests that "
        "called the model. Requests whose retrieval came back empty never reach it"
    )
    tokens: TokenTotals
    retries: RetryStats
    rate_limits: RateLimitStats
    empty_retrieval_rate: float | None = Field(
        description="Successful requests where no passage passed the similarity threshold, "
        "as a fraction of successful requests"
    )
