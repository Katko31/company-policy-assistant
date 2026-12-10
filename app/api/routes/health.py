"""Health check endpoint.

Reports the state of each dependency the application needs.

The endpoint answers 200 while the application is serving and 503 once a
dependency it cannot work without is down, so an orchestrator can act on the
status code alone without parsing the body.

The event stream is not such a dependency. Answers do not depend on it, so an
unreachable stream makes the service `degraded` with a 200: returning 503 would
let an orchestrator restart a working API over lost analytics, which a restart
cannot fix anyway.
"""

import asyncio

from fastapi import APIRouter, Response, status
from sqlalchemy.ext.asyncio import AsyncEngine

from app.api.dependencies import DbEngineDep, EventPublisherDep, SettingsDep
from app.core.config import EventPublisherKind
from app.core.logging import get_logger
from app.core.tracing import untraced
from app.db.session import check_database
from app.schemas.health import ComponentStatus, HealthResponse

logger = get_logger(__name__)

router = APIRouter(tags=["health"])

# A health check must answer quickly even when the database hangs: without a
# bound, a stuck connection would hold the request until the client gives up,
# and the probe would report nothing at all.
_DB_CHECK_TIMEOUT_SECONDS = 3.0
_STREAM_CHECK_TIMEOUT_SECONDS = 3.0


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="Health check",
    # The one failure that is not an ErrorResponse: a 503 still reports every
    # component, so a probe can see which dependency is down.
    responses={
        503: {"model": HealthResponse, "description": "A required dependency is unavailable"}
    },
)
async def health(
    settings: SettingsDep,
    engine: DbEngineDep,
    publisher: EventPublisherDep,
    response: Response,
) -> HealthResponse:
    """Report the state of the application and its dependencies."""
    # The route is excluded from tracing; this keeps its probes out as well.
    with untraced():
        db_healthy = await _check_database(engine)
        stream_status = await _check_event_stream(settings.event_publisher, publisher)

    db_status = ComponentStatus.OK if db_healthy else ComponentStatus.UNAVAILABLE

    if not db_healthy:
        overall = ComponentStatus.UNAVAILABLE
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    elif stream_status is ComponentStatus.UNAVAILABLE:
        overall = ComponentStatus.DEGRADED
    else:
        overall = ComponentStatus.OK

    return HealthResponse(
        status=overall,
        app_name=settings.app_name,
        environment=settings.environment.value,
        components={"database": db_status, "event_stream": stream_status},
    )


async def _check_database(engine: AsyncEngine) -> bool:
    try:
        async with asyncio.timeout(_DB_CHECK_TIMEOUT_SECONDS):
            return await check_database(engine)
    except TimeoutError:
        logger.warning("Database health check timed out")
        return False


async def _check_event_stream(
    kind: EventPublisherKind, publisher: EventPublisherDep
) -> ComponentStatus:
    """Probe the event stream, bounded in time like the database probe."""
    if kind is EventPublisherKind.NONE:
        return ComponentStatus.NOT_CONFIGURED
    try:
        async with asyncio.timeout(_STREAM_CHECK_TIMEOUT_SECONDS):
            reachable = await publisher.ping()
    except TimeoutError:
        logger.warning("Event stream health check timed out")
        reachable = False
    return ComponentStatus.OK if reachable else ComponentStatus.UNAVAILABLE
