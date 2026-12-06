"""Build the Grafana dashboard JSON from code.

    make dashboard

The provisioned dashboard is `observability/grafana/dashboards/policy-assistant.json`,
and Grafana refuses UI edits to it. That file is generated here: 25 panels of
hand-edited JSON drift, while a function per panel stays readable.
`tests/unit/test_dashboard.py` fails when the committed JSON differs from this
output, and when a query names a metric the application does not export.

PromQL notes that are easy to get wrong:
  - Prometheus 3 renders bucket bounds as floats: the zero bucket is
    `le="0.0"`, and `le="0"` silently matches nothing.
  - Success rate is success / (success + error), as in /analytics/summary;
    rejections are not failures.
  - No `or vector(0)`: a component that is not running has no series, and
    "No data" says so where a zero would look like a quiet day.
  - Ratios divide by `(denominator > 0)`: no traffic is "No data", not NaN.
    Only errors is 0%, because the API creates every chat series at 0
    (`prime_api_series`), so the success numerator exists before any success.
  - The HTTP metrics label the route template `http_target`; there is no
    `http_route` label on them (tests/unit/test_dashboard.py checks this).
"""

import json
import sys
from pathlib import Path
from typing import Any

OUTPUT = (
    Path(__file__).resolve().parents[1] / "observability/grafana/dashboards/policy-assistant.json"
)

DATASOURCE = {"type": "prometheus", "uid": "prometheus"}
RATE = "$__rate_interval"

Panel = dict[str, Any]


class Layout:
    """Places panels left to right, rows top to bottom, on Grafana's 24-wide grid."""

    def __init__(self) -> None:
        self.panels: list[Panel] = []
        self._y = 0
        self._x = 0
        self._row_height = 0

    def _place(self, panel: Panel, width: int, height: int) -> None:
        if self._x + width > 24:
            self._newline()
        panel["id"] = len(self.panels) + 1
        panel["gridPos"] = {"h": height, "w": width, "x": self._x, "y": self._y}
        self.panels.append(panel)
        self._x += width
        self._row_height = max(self._row_height, height)

    def _newline(self) -> None:
        self._y += self._row_height
        self._x = 0
        self._row_height = 0

    def row(self, title: str) -> None:
        self._newline()
        self._place({"type": "row", "title": title, "collapsed": False, "panels": []}, 24, 1)
        self._newline()

    def stat(
        self,
        title: str,
        expr: str,
        *,
        unit: str = "short",
        description: str = "",
        thresholds: list[dict[str, Any]] | None = None,
    ) -> None:
        self._place(
            {
                "type": "stat",
                "title": title,
                "description": description,
                "datasource": DATASOURCE,
                "fieldConfig": {
                    "defaults": {
                        "unit": unit,
                        "noValue": "No data",
                        "thresholds": {
                            "mode": "absolute",
                            "steps": thresholds or [{"color": "green", "value": None}],
                        },
                    },
                    "overrides": [],
                },
                "options": {
                    "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                    "colorMode": "value",
                    "graphMode": "none",
                    "textMode": "auto",
                },
                "targets": [
                    {"refId": "A", "datasource": DATASOURCE, "expr": expr, "instant": True}
                ],
            },
            6,
            4,
        )

    def timeseries(
        self,
        title: str,
        queries: list[tuple[str, str]],
        *,
        width: int = 12,
        unit: str = "short",
        description: str = "",
        exemplars: bool = False,
        stacked: bool = False,
    ) -> None:
        self._place(
            {
                "type": "timeseries",
                "title": title,
                "description": description,
                "datasource": DATASOURCE,
                "fieldConfig": {
                    "defaults": {
                        "unit": unit,
                        "custom": {
                            "drawStyle": "line",
                            "lineWidth": 1,
                            "fillOpacity": 10,
                            "showPoints": "never",
                            "spanNulls": False,
                            "stacking": {"mode": "normal" if stacked else "none"},
                        },
                    },
                    "overrides": [],
                },
                "options": {
                    "legend": {"displayMode": "list", "placement": "bottom"},
                    "tooltip": {"mode": "multi"},
                },
                "targets": [
                    {
                        "refId": chr(ord("A") + index),
                        "datasource": DATASOURCE,
                        "expr": expr,
                        "legendFormat": legend,
                        "exemplar": exemplars,
                    }
                    for index, (expr, legend) in enumerate(queries)
                ],
            },
            width,
            8,
        )


def _quantiles(metric: str, *quantiles: float) -> list[tuple[str, str]]:
    return [
        (f"histogram_quantile({q}, sum by (le) (rate({metric}_bucket[{RATE}])))", f"p{q * 100:g}")
        for q in quantiles
    ]


def build() -> dict[str, Any]:
    layout = Layout()

    layout.row("Chat")
    layout.stat(
        "Success rate",
        'sum(increase(chat_requests_total{status="success"}[$__range])) / '
        '(sum(increase(chat_requests_total{status=~"success|error"}[$__range])) > 0)',
        unit="percentunit",
        description="success / (success + error) over the range; rejections are excluded, "
        "as in /analytics/summary.",
        thresholds=[
            {"color": "red", "value": None},
            {"color": "orange", "value": 0.95},
            {"color": "green", "value": 0.99},
        ],
    )
    layout.stat(
        "Conversation storage failures",
        "sum(increase(chat_conversation_storage_failures_total[$__range]))",
        description="Answered requests whose history was not stored. They count as "
        "successes, so the success rate cannot show them.",
        thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}],
    )
    layout.stat("Requests", "sum(increase(chat_requests_total[$__range]))")
    layout.stat(
        "Empty retrievals",
        'sum(increase(chat_retrieved_chunks_bucket{le="0.0"}[$__range]))',
        description="Successful requests where no passage passed the threshold; "
        "the model was not called.",
    )
    layout.timeseries(
        "Requests by status",
        [(f"sum by (status) (rate(chat_requests_total[{RATE}]))", "{{status}}")],
        unit="reqps",
        stacked=True,
    )
    layout.timeseries(
        "Errors and rejections by code",
        [
            (
                "sum by (status, error_code) "
                f'(rate(chat_requests_total{{error_code!="none"}}[{RATE}]))',
                "{{status}} {{error_code}}",
            )
        ],
        unit="reqps",
    )
    layout.timeseries(
        "Chat latency",
        _quantiles("chat_duration_seconds", 0.5, 0.95, 0.99),
        unit="s",
        description="Includes the history commit or rollback, like the event's latency. "
        "Exemplars (dots) open the request's trace.",
        exemplars=True,
    )
    layout.timeseries(
        "Model latency",
        _quantiles("chat_llm_duration_seconds", 0.5, 0.95),
        unit="s",
        description="Successful requests that called the model.",
        exemplars=True,
    )

    layout.row("Model provider")
    layout.timeseries(
        "Tokens",
        [(f"sum by (model, type) (rate(llm_tokens_total[{RATE}]))", "{{model}} {{type}}")],
        width=8,
    )
    layout.timeseries(
        "Retries",
        [(f"sum by (client) (rate(provider_retries_total[{RATE}]))", "{{client}}")],
        width=8,
        description="Including retries that succeeded.",
    )
    layout.timeseries(
        "429 responses",
        [(f"sum by (client) (rate(provider_rate_limited_total[{RATE}]))", "{{client}}")],
        width=8,
        description="Including 429s a retry absorbed.",
    )

    layout.row("Analytics events")
    layout.timeseries(
        "Publisher",
        [
            (
                f"sum by (publisher) (rate(events_publisher_{field}_total[{RATE}]))",
                f"{field} {{{{publisher}}}}",
            )
            for field in ("accepted", "published", "failed_attempts", "dropped")
        ],
        description="With EVENT_PUBLISHER=none every event is dropped, by design.",
    )
    layout.timeseries(
        "Publisher buffer",
        [
            (
                "sum(events_publisher_accepted_total) - sum(events_publisher_published_total)"
                " - sum(events_publisher_dropped_total)",
                "buffered or in flight",
            )
        ],
        description="accepted - published - dropped.",
    )
    layout.timeseries(
        "Consumer",
        [
            (f"sum(rate(events_consumer_{field}_total[{RATE}]))", field)
            for field in ("records_read", "events_written", "duplicates", "invalid_records")
        ],
    )
    layout.timeseries(
        "Consumer write errors",
        [(f"sum(increase(events_consumer_write_errors_total[{RATE}]))", "write errors")],
        description="Parquet writes that failed; the batch is kept and retried, "
        "nothing is checkpointed.",
    )

    layout.row("Ingestion and recovery")
    layout.timeseries(
        "Ingestion tasks by outcome",
        [(f"sum by (outcome) (rate(ingestion_tasks_total[{RATE}]))", "{{outcome}}")],
        width=8,
        stacked=True,
    )
    layout.timeseries(
        "Chunks per document",
        _quantiles("ingestion_chunks", 0.5),
        width=8,
    )
    layout.timeseries(
        "Recovery sweep",
        [
            (f"sum by (action) (increase(recovery_documents_total[{RATE}]))", "{{action}}"),
            (f"sum(increase(recovery_files_removed_total[{RATE}]))", "files removed"),
        ],
        width=8,
    )

    layout.row("HTTP")
    layout.timeseries(
        "Request rate by route",
        [
            (
                f"sum by (http_target) (rate(http_server_duration_milliseconds_count[{RATE}]))",
                "{{http_target}}",
            )
        ],
        unit="reqps",
    )
    layout.timeseries(
        "p95 by route",
        [
            (
                "histogram_quantile(0.95, sum by (le, http_target) "
                f"(rate(http_server_duration_milliseconds_bucket[{RATE}])))",
                "{{http_target}}",
            )
        ],
        unit="ms",
    )

    return {
        "uid": "policy-assistant",
        "title": "Policy Assistant",
        "description": "Generated by scripts/build_dashboard.py (make dashboard); "
        "UI edits are discarded on restart.",
        "tags": ["policy-assistant"],
        "timezone": "browser",
        "schemaVersion": 39,
        "version": 1,
        "editable": False,
        "refresh": "30s",
        "time": {"from": "now-1h", "to": "now"},
        "templating": {"list": []},
        "annotations": {"list": []},
        "panels": layout.panels,
    }


def render() -> str:
    return json.dumps(build(), indent=2) + "\n"


def main() -> int:
    OUTPUT.write_text(render())
    print(f"Wrote {OUTPUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
