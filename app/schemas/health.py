"""Health check response schemas."""

from enum import StrEnum

from pydantic import BaseModel, Field


class ComponentStatus(StrEnum):
    """State of a single dependency."""

    OK = "ok"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"
    NOT_CONFIGURED = "not_configured"


class HealthResponse(BaseModel):
    """Response of the /health endpoint.

    Deliberately carries no connection strings, hostnames, or external service
    versions: /health is usually reachable without authentication and must not
    double as a guide to the infrastructure.
    """

    status: ComponentStatus = Field(description="Overall application state")
    app_name: str
    environment: str
    components: dict[str, ComponentStatus] = Field(
        default_factory=dict,
        description="State of dependencies: database, event stream, and so on.",
    )
