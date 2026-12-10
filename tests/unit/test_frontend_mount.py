"""The built frontend is served at `/` without shadowing the API or its errors."""

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.frontend import ASSET_HEADERS, PAGE_HEADERS, mount_frontend
from app.core.exceptions import register_exception_handlers

PAGE = "<!doctype html><div id=root></div>"


def _app(directory: Path) -> tuple[FastAPI, bool]:
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/api/ping")
    def ping() -> dict[str, str]:
        return {"status": "pong"}

    mounted = mount_frontend(app, directory)
    return app, mounted


@pytest.fixture
def build(tmp_path: Path) -> Path:
    (tmp_path / "index.html").write_text(PAGE)
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app.js").write_text("console.log(1)")
    return tmp_path


def test_the_page_and_its_assets_are_served(build: Path) -> None:
    app, mounted = _app(build)
    client = TestClient(app)

    assert mounted
    page = client.get("/")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert page.text == PAGE
    assert client.get("/assets/app.js").status_code == 200


def test_only_the_page_and_assets_are_served_from_the_build(build: Path) -> None:
    # A file outside assets/ is not reachable: the build directory is not
    # mounted as a whole, so nothing else in it can shadow or leak.
    (build / "api").mkdir()
    (build / "api" / "ping").write_text("shadowed")
    app, _ = _app(build)
    client = TestClient(app)

    assert client.get("/api/ping").json() == {"status": "pong"}
    assert client.get("/index.html").status_code == 404


def test_a_wrong_method_on_an_api_route_is_still_the_routers_405(build: Path) -> None:
    # A catch-all mount at / matched this request fully and answered with the
    # static files' 405, which has no Allow header.
    app, _ = _app(build)

    response = TestClient(app).delete("/api/ping")

    assert response.status_code == 405
    assert response.headers["allow"] == "GET"
    assert response.json()["error"]["code"] == "method_not_allowed"


def test_an_unknown_path_is_a_404_in_the_error_shape(build: Path) -> None:
    app, _ = _app(build)

    response = TestClient(app).get("/api/v1/nothing-here")

    assert response.status_code == 404
    assert response.json() == {"error": {"code": "not_found", "message": "Not Found"}}


def test_a_missing_build_mounts_nothing_and_says_so(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    app, mounted = _app(tmp_path / "dist")

    assert not mounted
    assert "Frontend build not found" in caplog.text
    response = TestClient(app).get("/")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_the_page_carries_the_security_headers(build: Path) -> None:
    app, _ = _app(build)

    page = TestClient(app).get("/")

    for name, value in PAGE_HEADERS.items():
        assert page.headers[name] == value
    policy = page.headers["content-security-policy"]
    assert "'unsafe-inline'" not in policy
    assert "frame-ancestors 'none'" in policy


def test_hashed_assets_are_cached_and_missing_ones_are_not(build: Path) -> None:
    app, _ = _app(build)
    client = TestClient(app)

    asset = client.get("/assets/app.js")
    missing = client.get("/assets/nothing.js")

    for name, value in ASSET_HEADERS.items():
        assert asset.headers[name] == value
    assert missing.status_code == 404
    assert "immutable" not in missing.headers.get("cache-control", "")
