"""Write the API's OpenAPI document to `frontend/openapi.json`.

    make api-types

The frontend's TypeScript types are generated from this file
(`frontend/src/api/schema.ts`, by openapi-typescript), so the browser code
compiles against the API the server actually serves, not a hand-written copy
of it. Two checks keep the chain closed:

  - `tests/unit/test_openapi_export.py` fails when the committed JSON differs
    from what the application produces: a backend change that alters the API
    cannot land without regenerating it.
  - `make fe-check` fails when the committed `schema.ts` differs from what
    openapi-typescript produces from the JSON.

Building the document needs no running server, database or credentials:
`create_app()` only assembles routes, and `lifespan` is not entered.
"""

import json
from pathlib import Path
from typing import Any

from app.main import create_app

OUTPUT = Path(__file__).resolve().parent.parent / "frontend" / "openapi.json"


def build() -> dict[str, Any]:
    """Return the OpenAPI document of a freshly assembled application."""
    return create_app().openapi()


def render() -> str:
    """Serialise the document exactly as it is committed: stable and diffable."""
    return json.dumps(build(), indent=2, ensure_ascii=False) + "\n"


def main() -> None:
    OUTPUT.write_text(render(), encoding="utf-8")
    print(f"wrote {OUTPUT}")


if __name__ == "__main__":
    main()
