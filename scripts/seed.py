"""Load the sample policies through the running API and wait until they are searchable.

    make seed

Needs `make dev` and `make worker`: uploads go through the same HTTP endpoint
and the same worker as any client's, so a successful seed also proves the
ingestion path end to end. Writing rows straight into the database would be
faster and prove nothing.

Safe to run again. A file is skipped when a document with the same name is
already ready or in progress: there is no delete endpoint, and uploading a
second copy would put every passage in the index twice, skewing retrieval
without any visible error. A FAILED copy does not count, so a failed seed can
simply be re-run.

Standard library only, so the script needs nothing the application does not.
"""

import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

API_URL = "http://127.0.0.1:8000"
SAMPLE_DIR = Path(__file__).resolve().parent.parent / "sample_data"
CONTENT_TYPES = {".txt": "text/plain", ".csv": "text/csv", ".pdf": "application/pdf"}

# Ingestion embeds every chunk, so this bounds a provider call per batch, not a
# local computation. Generous on purpose; a timeout here reports, never retries.
WAIT_SECONDS = 120
POLL_SECONDS = 1.0

IN_PROGRESS = {"pending", "processing"}
SETTLED = {"ready", "failed"}


def _request(method: str, path: str, body: bytes | None = None, **headers: str) -> Any:
    # S310 guards against urlopen following a `file:` or custom scheme from an
    # untrusted URL. Here the scheme is the fixed http:// of API_URL and only
    # the path varies, so the warning does not apply.
    url = f"{API_URL}{path}"
    request = Request(url, data=body, method=method, headers=headers)  # noqa: S310
    with urlopen(request, timeout=30) as response:  # noqa: S310
        return json.loads(response.read())


def _upload(path: Path) -> str:
    """Multipart upload by hand: urllib has no helper, and the format is short."""
    boundary = uuid.uuid4().hex
    content_type = CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")
    body = (
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode()
        + path.read_bytes()
        + f"\r\n--{boundary}--\r\n".encode()
    )
    created = _request(
        "POST",
        "/api/v1/documents/upload",
        body,
        **{"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    return str(created["document_id"])


# The endpoint's own maximum. The listing is paginated, newest first.
PAGE_SIZE = 100


def _existing_by_name() -> dict[str, str]:
    """Filename -> status, for documents that already occupy that name.

    Walks every page. Reading only the first would make an older sample
    invisible once the table outgrows a page, and the script would upload it a
    second time -- the exact duplication it exists to prevent, with no error.
    """
    occupied: dict[str, str] = {}
    offset = 0
    while True:
        page = _request("GET", f"/api/v1/documents?limit={PAGE_SIZE}&offset={offset}")
        documents = page["documents"]
        for doc in documents:
            if doc["status"] in IN_PROGRESS | {"ready"}:
                occupied[doc["filename"]] = doc["status"]
        offset += len(documents)
        # An empty page also ends the walk, so a `total` that changes while
        # paging can never cause an endless loop.
        if not documents or offset >= page["total"]:
            return occupied


def _wait(document_ids: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Poll each document until it settles or the deadline passes."""
    deadline = time.monotonic() + WAIT_SECONDS
    final: dict[str, dict[str, Any]] = {}
    while len(final) < len(document_ids) and time.monotonic() < deadline:
        for name, document_id in document_ids.items():
            if name in final:
                continue
            doc = _request("GET", f"/api/v1/documents/{document_id}")
            if doc["status"] in SETTLED:
                final[name] = doc
        if len(final) < len(document_ids):
            time.sleep(POLL_SECONDS)
    return final


def main() -> int:
    files = sorted(p for p in SAMPLE_DIR.iterdir() if p.suffix.lower() in CONTENT_TYPES)
    if not files:
        print(f"no sample files in {SAMPLE_DIR}")
        return 1

    try:
        existing = _existing_by_name()
    except URLError as exc:
        print(f"API not reachable at {API_URL} ({exc.reason}). Start it with `make dev`.")
        return 1

    queued: dict[str, str] = {}
    for path in files:
        if path.name in existing:
            print(f"  skip     {path.name} (already {existing[path.name]})")
            continue
        queued[path.name] = _upload(path)
        print(f"  queued   {path.name}")

    if not queued:
        print("Nothing to do: every sample is already loaded.")
        return 0

    final = _wait(queued)

    ok = True
    for name in queued:
        doc = final.get(name)
        if doc is None:
            ok = False
            print(
                f"  timeout  {name}: still not settled after {WAIT_SECONDS}s. "
                "Is `make worker` running?"
            )
        elif doc["status"] == "failed":
            ok = False
            print(f"  failed   {name}: {doc.get('failure_reason') or 'no reason recorded'}")
        else:
            print(f"  ready    {name}: {doc['chunk_count']} chunks")

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
