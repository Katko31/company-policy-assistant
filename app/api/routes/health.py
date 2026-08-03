"""Health check endpoint.

There are no external dependencies yet in step 1, so this only confirms that the
application started and settings were loaded. PostgreSQL (step 2) and Kinesis
(step 5) add their own components as they arrive.
"""

from fastapi import APIRouter

from app.api.dependencies import SettingsDep
from app.schemas.health import ComponentStatus, HealthResponse

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthResponse, summary="Health check")
async def health(settings: SettingsDep) -> HealthResponse:
    """Report the state of the application and its dependencies."""
    return HealthResponse(
        status=ComponentStatus.OK,
        app_name=settings.app_name,
        environment=settings.environment.value,
        components={},
    )
