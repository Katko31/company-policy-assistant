"""Every error the API can send is documented with the body it really has.

The frontend's error handling is typed from the OpenAPI document. A route that
forgets to declare its 422 gets FastAPI's `HTTPValidationError` documented, a
shape the application never sends since `request_validation_error_handler`
replaced it; a status without a model leaves the client guessing.
"""

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.dependencies import get_db_session, get_ingestion_service, get_rag_service
from app.main import create_app

ERROR_REF = "#/components/schemas/ErrorResponse"
HEALTH_REF = "#/components/schemas/HealthResponse"


@pytest.fixture(scope="module")
def openapi() -> dict[str, Any]:
    return create_app().openapi()


def _error_responses(openapi: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (f"{method.upper()} {path} {status}", status, response)
        for path, operations in openapi["paths"].items()
        for method, operation in operations.items()
        for status, response in operation["responses"].items()
        if int(status) >= 400
    ]


def test_every_error_status_declares_the_error_body(openapi: dict[str, Any]) -> None:
    undeclared = [
        name
        for name, _, response in _error_responses(openapi)
        if response.get("content", {}).get("application/json", {}).get("schema", {}).get("$ref")
        not in (ERROR_REF, HEALTH_REF)
    ]

    assert not undeclared, f"declare these with app.api.responses.error_responses: {undeclared}"


def test_every_route_with_a_body_declares_400_and_422(openapi: dict[str, Any]) -> None:
    # FastAPI answers an undecodable body with 400 and a schema violation with
    # 422; neither passes through the route, so nothing else reminds us.
    missing = [
        f"{method.upper()} {path}"
        for path, operations in openapi["paths"].items()
        for method, operation in operations.items()
        if "requestBody" in operation and not {"400", "422"} <= set(operation["responses"])
    ]

    assert not missing, f"declare 400 (MALFORMED_BODY) and 422 on: {missing}"


def test_the_unused_framework_validation_body_is_not_documented(openapi: dict[str, Any]) -> None:
    assert "HTTPValidationError" not in openapi["components"]["schemas"]


def test_only_health_documents_a_non_error_body_for_a_failure(openapi: dict[str, Any]) -> None:
    health_bodies = [
        name
        for name, _, response in _error_responses(openapi)
        if response.get("content", {}).get("application/json", {}).get("schema", {}).get("$ref")
        == HEALTH_REF
    ]

    assert health_bodies == ["GET /health 503"]


@pytest.fixture(scope="module")
def client() -> TestClient:
    # Without lifespan there is no database or model. FastAPI resolves a
    # route's dependencies before it reports validation errors, so they are
    # replaced with placeholders that would fail loudly if the handler ran.
    app = create_app()
    app.dependency_overrides[get_db_session] = lambda: None
    app.dependency_overrides[get_rag_service] = lambda: None
    app.dependency_overrides[get_ingestion_service] = lambda: None
    return TestClient(app)


MARKER = "leak-marker-7f3a"


def _assert_error_shape(body: dict[str, Any], code: str) -> str:
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message"}
    assert body["error"]["code"] == code
    message: str = body["error"]["message"]
    return message


def test_a_schema_violation_answers_in_the_error_shape_without_echoing_input(
    client: TestClient,
) -> None:
    response = client.post("/api/v1/chat", json={"question": MARKER, "conversation_id": MARKER})

    assert response.status_code == 422
    message = _assert_error_shape(response.json(), "request_validation_error")
    assert "conversation_id (uuid_parsing)" in message
    assert MARKER not in response.text


def test_a_malformed_path_parameter_names_the_field_not_the_value(client: TestClient) -> None:
    response = client.get(f"/api/v1/documents/{MARKER}")

    assert response.status_code == 422
    message = _assert_error_shape(response.json(), "request_validation_error")
    assert "document_id" in message
    assert MARKER not in response.text


def test_a_missing_body_is_reported_in_the_error_shape(client: TestClient) -> None:
    response = client.post("/api/v1/chat")

    assert response.status_code == 422
    assert "body (missing)" in _assert_error_shape(response.json(), "request_validation_error")


def test_an_unknown_route_answers_in_the_error_shape_without_echoing_the_path(
    client: TestClient,
) -> None:
    response = client.get(f"/nowhere/{MARKER}")

    assert response.status_code == 404
    assert _assert_error_shape(response.json(), "not_found") == "Not Found"
    assert MARKER not in response.text


def test_a_wrong_method_keeps_the_allow_header(client: TestClient) -> None:
    response = client.delete(f"/api/v1/documents/{uuid.uuid4()}")

    assert response.status_code == 405
    _assert_error_shape(response.json(), "method_not_allowed")
    assert "GET" in response.headers["allow"]


@pytest.mark.parametrize(
    ("path", "content_type", "body"),
    [
        ("/api/v1/chat", "application/json", b'{"question": "\xff\xfe"}'),
        ("/api/v1/documents/upload", "multipart/form-data", b"no boundary"),
    ],
    ids=["chat-invalid-utf8", "upload-no-boundary"],
)
def test_an_undecodable_body_is_a_documented_400(
    client: TestClient, openapi: dict[str, Any], path: str, content_type: str, body: bytes
) -> None:
    response = client.post(path, content=body, headers={"content-type": content_type})

    assert response.status_code == 400
    _assert_error_shape(response.json(), "malformed_body")
    assert "400" in openapi["paths"][path]["post"]["responses"]
