"""Analytics endpoint over the stored chat events.

Thin: read the window from the query string, call the service, return its
summary. Defaults, bounds and every metric definition live in the service.
"""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query

from app.api.dependencies import AnalyticsServiceDep
from app.api.responses import INVALID_REQUEST, error_responses
from app.schemas.analytics import AnalyticsSummaryResponse

router = APIRouter(prefix="/api/v1/analytics", tags=["analytics"])


@router.get(
    "/summary",
    response_model=AnalyticsSummaryResponse,
    summary="Summarise chat requests over a window of days",
    responses=error_responses(
        {
            422: f"The window is inverted or longer than 90 days. {INVALID_REQUEST}",
            503: "The event dataset could not be read",
        }
    ),
)
async def summary(
    service: AnalyticsServiceDep,
    from_: Annotated[
        date | None,
        Query(alias="from", description="First UTC day, inclusive. Default: 6 days before 'to'"),
    ] = None,
    to: Annotated[date | None, Query(description="Last UTC day, inclusive. Default: today")] = None,
) -> AnalyticsSummaryResponse:
    """Counts, success rate, latency, tokens, retries, 429s and empty retrieval.

    Events reach the dataset when the consumer flushes a batch, so the most
    recent requests may be missing for a few seconds.
    """
    return await service.summarize(from_, to)
