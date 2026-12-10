"""The committed OpenAPI document must match the API the application serves.

The frontend's types are generated from `frontend/openapi.json`. If a route or
schema changes and the file is not regenerated, the browser code would compile
against an API that no longer exists, and the mismatch would show up only at
runtime.
"""

from scripts.export_openapi import OUTPUT, build, render


def test_committed_openapi_matches_the_application() -> None:
    assert OUTPUT.read_text(encoding="utf-8") == render(), (
        "run 'make api-types' and commit the result"
    )


def test_document_covers_the_routes_the_frontend_uses() -> None:
    paths = build()["paths"]

    assert "post" in paths["/api/v1/documents/upload"]
    assert "get" in paths["/api/v1/documents"]
    assert "get" in paths["/api/v1/documents/{document_id}"]
    assert "post" in paths["/api/v1/chat"]
