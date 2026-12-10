"""OpenAPI declarations for error responses.

Every status a route can fail with is declared with the `ErrorResponse` model,
so the OpenAPI document -- and the frontend types generated from it -- know
the error body. A route with parameters or a body must declare 422 itself:
otherwise FastAPI documents its built-in `HTTPValidationError` body, which the
application never sends (`register_exception_handlers` replaces it). A route
with a body must also declare 400: FastAPI answers a body it cannot decode
with 400 before validation runs.
`tests/unit/test_openapi_errors.py` fails when a route misses either.
"""

from collections.abc import Mapping
from typing import Any

from app.schemas.errors import ErrorResponse

INVALID_REQUEST = "The request does not match the schema (missing or malformed field)"
MALFORMED_BODY = "The body could not be decoded (code malformed_body)"


def error_responses(descriptions: Mapping[int, str]) -> dict[int | str, dict[str, Any]]:
    """Declare each status with its description and the shared error body."""
    return {
        status_code: {"model": ErrorResponse, "description": description}
        for status_code, description in descriptions.items()
    }
