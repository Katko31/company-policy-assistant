"""Tests for the sample-data loader's duplicate detection.

The loader's one safety property is never uploading a sample twice, since a
second copy doubles every passage in retrieval without any error. These pin
the part that decides it, with the HTTP layer replaced.
"""

from typing import Any

import pytest

from scripts import seed


def _paged_api(documents: list[dict[str, Any]]) -> tuple[Any, list[str]]:
    """Serve `documents` the way the endpoint does: paginated by limit/offset."""
    requested: list[str] = []

    def fake_request(method: str, path: str, *args: Any, **kwargs: Any) -> Any:
        requested.append(path)
        query = dict(part.split("=") for part in path.split("?", 1)[1].split("&"))
        limit, offset = int(query["limit"]), int(query["offset"])
        return {"total": len(documents), "documents": documents[offset : offset + limit]}

    return fake_request, requested


def _doc(name: str, status: str = "ready") -> dict[str, Any]:
    return {"filename": name, "status": status}


def test_a_sample_beyond_the_first_page_is_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """Newest first: the samples, loaded early, end up on a later page."""
    documents = [_doc(f"upload-{i}.txt") for i in range(250)] + [_doc("policies.csv")]
    fake, requested = _paged_api(documents)
    monkeypatch.setattr(seed, "_request", fake)

    occupied = seed._existing_by_name()

    assert occupied["policies.csv"] == "ready"
    assert len(requested) == 3


def test_failed_copies_do_not_occupy_the_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed seed must be re-runnable."""
    fake, _ = _paged_api([_doc("policies.csv", "failed"), _doc("travel_policy.txt", "pending")])
    monkeypatch.setattr(seed, "_request", fake)

    occupied = seed._existing_by_name()

    assert occupied == {"travel_policy.txt": "pending"}


def test_empty_table_needs_one_request(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, requested = _paged_api([])
    monkeypatch.setattr(seed, "_request", fake)

    assert seed._existing_by_name() == {}
    assert len(requested) == 1
