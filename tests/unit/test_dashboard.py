"""The provisioned dashboard must match its generator and query real metrics.

A query naming a metric that does not exist is not an error in Grafana: the
panel just says "No data", which reads as "nothing happened". So every metric
name in the dashboard is checked against what the application exports.
"""

import json
import re
from dataclasses import fields
from typing import Any

from app.core.metrics import Instruments
from app.integrations.streaming.base import PublisherStats
from consumer.kinesis_consumer import ConsumerStats
from scripts.build_dashboard import OUTPUT, build, render

# Exported by the FastAPI auto-instrumentation, not by app/core/metrics.py.
AUTO_INSTRUMENTED = {
    "http_server_duration_milliseconds_bucket",
    "http_server_duration_milliseconds_count",
    "http_server_duration_milliseconds_sum",
}


class _RecordingMeter:
    """Collects what `Instruments.from_meter` creates, without an SDK."""

    def __init__(self) -> None:
        self.created: list[tuple[str, str, str]] = []

    def create_counter(self, name: str, unit: str = "", **_: Any) -> None:
        self.created.append(("counter", name, unit))

    def create_histogram(self, name: str, unit: str = "", **_: Any) -> None:
        self.created.append(("histogram", name, unit))


def _prometheus_names(kind: str, name: str, unit: str) -> set[str]:
    """How the Collector's Prometheus exporter names an OTel instrument."""
    base = name.replace(".", "_") + ("_seconds" if unit == "s" else "")
    if kind == "counter":
        return {f"{base}_total"}
    return {f"{base}_bucket", f"{base}_sum", f"{base}_count"}


def _exported() -> set[str]:
    meter = _RecordingMeter()
    Instruments.from_meter(meter)  # type: ignore[arg-type]
    names = set(AUTO_INSTRUMENTED)
    for kind, name, unit in meter.created:
        names |= _prometheus_names(kind, name, unit)
    for prefix, stats in (("events.publisher", PublisherStats), ("events.consumer", ConsumerStats)):
        for field in fields(stats):
            names |= _prometheus_names("counter", f"{prefix}.{field.name}", "")
    return names


def _queries() -> list[str]:
    return [target["expr"] for panel in build()["panels"] for target in panel.get("targets", [])]


def test_committed_dashboard_matches_the_generator() -> None:
    assert OUTPUT.read_text() == render(), "run 'make dashboard' and commit the result"


def test_every_queried_metric_is_exported() -> None:
    exported = _exported()
    referenced = {
        name
        for query in _queries()
        for name in re.findall(r"\b[a-z][a-z0-9_]*_(?:total|bucket|sum|count)\b", query)
    }
    assert referenced, "no metric names found; the pattern is broken"
    assert referenced - exported == set()


def test_zero_bucket_uses_the_float_bound() -> None:
    """Prometheus 3 writes `le="0.0"`; `le="0"` matches nothing, silently."""
    for query in _queries():
        assert 'le="0"' not in query


def test_no_missing_data_is_turned_into_zero() -> None:
    """A stopped component must show "No data", not a reassuring flat zero."""
    for query in _queries():
        assert "vector(0)" not in query


def test_panels_do_not_overlap() -> None:
    occupied: set[tuple[int, int]] = set()
    for panel in json.loads(render())["panels"]:
        grid = panel["gridPos"]
        assert grid["x"] + grid["w"] <= 24, panel["title"]
        cells = {
            (x, y)
            for x in range(grid["x"], grid["x"] + grid["w"])
            for y in range(grid["y"], grid["y"] + grid["h"])
        }
        assert not cells & occupied, panel["title"]
        occupied |= cells


def _http_metric_labels() -> set[str]:
    """The labels the FastAPI instrumentation puts on its duration histogram."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    from app.core.telemetry import instrument_app, metric_views

    reader = InMemoryMetricReader()
    app = FastAPI()

    @app.get("/api/v1/documents/{document_id}")
    def document(document_id: str) -> dict[str, str]:
        return {"id": document_id}

    instrument_app(app, meter_provider=MeterProvider(metric_readers=[reader], views=metric_views()))
    with TestClient(app) as client:
        client.get("/api/v1/documents/abc")

    data = reader.get_metrics_data()
    assert data is not None
    return {
        key.replace(".", "_")
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == "http.server.duration"
        for point in metric.data.data_points
        for key in point.attributes
    }


def test_http_panels_group_by_labels_that_exist() -> None:
    """Grouping by a missing label is not an error: one unnamed series appears.

    The panels once grouped by `http_route`, which these metrics do not carry.
    """
    labels = _http_metric_labels()
    assert labels, "no HTTP metric recorded; the check would prove nothing"
    grouped = {
        label.strip()
        for query in _queries()
        if "http_server_duration" in query
        for group in re.findall(r"by \(([^)]*)\)", query)
        for label in group.split(",")
    } - {"le"}
    assert grouped, "no grouping found in the HTTP panels"
    assert grouped <= labels


def test_ratios_show_no_data_rather_than_nan_without_traffic() -> None:
    """Every division guards its denominator with `> 0`.

    Unguarded, no traffic is 0/0, which Grafana shows as NaN rather than
    "No data". Only errors is still 0%: the API creates the success series at
    zero (`prime_api_series`), so the numerator exists before any success.
    """
    ratios = [query for query in _queries() if " / " in query]
    assert ratios
    for query in ratios:
        denominator = query.split(" / ", 1)[1]
        assert denominator.startswith("(") and denominator.endswith("> 0)"), query
