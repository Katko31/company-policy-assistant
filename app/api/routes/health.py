"""Health check endpoint.

Reports the state of each dependency the application needs. Kinesis joins the
component list in step 5.

The endpoint answers 200 while the application is serving and 503 once a
dependency it cannot work without is down, so an orchestrator can act on the
status code alone without parsing the body.
"""

import asyncio

from fastapi import APIRouter, Response, status

from app.api.dependencies import DbEngineDep, SettingsDep
from app.core.logging import get_logger
from app.db.session import check_database
from app.schemas.health import ComponentStatus, HealthResponse

logger = get_logger(__name__)

router = APIRouter(tags=["health"])

# A health check must answer quickly even when the database hangs: without a
# bound, a stuck connection would hold the request until the client gives up,
# and the probe would report nothing at all.
_DB_CHECK_TIMEOUT_SECONDS = 3.0


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="Health check",
    responses={503: {"description": "A required dependency is unavailable"}},
)
async def health(
    settings: SettingsDep,
    engine: DbEngineDep,
    response: Response,
) -> HealthResponse:
    """Report the state of the application and its dependencies."""
    try:
        async with asyncio.timeout(_DB_CHECK_TIMEOUT_SECONDS):
            db_healthy = await check_database(engine)
    except TimeoutError:
        logger.warning("Database health check timed out")
        db_healthy = False

    db_status = ComponentStatus.OK if db_healthy else ComponentStatus.UNAVAILABLE

    if db_healthy:
        overall = ComponentStatus.OK
    else:
        overall = ComponentStatus.UNAVAILABLE
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return HealthResponse(
        status=overall,
        app_name=settings.app_name,
        environment=settings.environment.value,
        components={"database": db_status},
    )
