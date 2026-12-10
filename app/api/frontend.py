"""Serving the built frontend from the API process.

The browser loads the page and calls the API from the same origin, so the API
needs no CORS configuration, and the image that is scanned and published is
the whole service. In development Vite serves the page instead and proxies the
API (`make fe-dev`); this module then has nothing to serve.

Only two things are added: `GET /` for the page and a mount at `/assets` for
the hashed bundle Vite writes there. A catch-all mount at `/` would be simpler
and was wrong: a mount matches every path fully, so it beat an API route that
matched only partially (right path, wrong method), and `DELETE` on a document
got the static files' 405 without an `Allow` header. Unknown paths stay with
the router, whose 404 is an `ErrorResponse`.
"""

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.core.logging import get_logger

logger = get_logger(__name__)

FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"


def mount_frontend(app: FastAPI, directory: Path = FRONTEND_DIST) -> bool:
    """Serve the build in `directory` at `/`; report whether there is one.

    A missing build is said out loud rather than shown as a bare 404: the
    image always contains one (`make smoke` requires the page), so its absence
    there is a broken build, and on a developer machine it means the frontend
    has not been built (`make fe-check`).
    """
    index = directory / "index.html"
    assets = directory / "assets"
    if not (index.is_file() and assets.is_dir()):
        logger.warning(
            "Frontend build not found; serving the API only",
            extra={"frontend_dist": str(directory)},
        )
        return False

    async def page() -> FileResponse:
        return FileResponse(index)

    app.add_api_route("/", page, methods=["GET"], include_in_schema=False)
    app.mount("/assets", StaticFiles(directory=assets), name="frontend-assets")
    return True
