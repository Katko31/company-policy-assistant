"""Tests for telemetry setup.

The OpenTelemetry globals can be set once per process, and the library
patches are process-wide too. So no test here installs anything globally:
the setters and the library patching are replaced, and only the providers that
`setup_telemetry` builds are inspected and shut down.
"""

import socket
import subprocess
import sys
import textwrap
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy.ext.asyncio as sa_asyncio
from celery import Celery
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.exporter.otlp.proto.common.metrics_encoder import encode_metrics
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.instrumentation.celery import CeleryInstrumentor
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.core import telemetry
from app.core.config import Settings
from app.core.exceptions import ConfigurationError
from app.core.telemetry import (
    SanitizingSpanExporter,
    TelemetryHandle,
    instrument_app,
    setup_telemetry,
)
from app.db.session import create_engine

MARKER = "SECRETMARKER7731"


def _dump(span: ReadableSpan) -> str:
    """Everything a span would carry to the Collector, as one string.

    The serialized OTLP message itself, not a list of fields: a list once left
    out the span context, and a caller's `tracestate` rode along unseen.
    """
    message = encode_spans([span]).SerializeToString()
    return message.decode("latin-1") + repr(span.status.description)


def _sanitized_provider() -> tuple[TracerProvider, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(SanitizingSpanExporter(exporter)))
    return provider, exporter


@pytest.fixture
def exported(monkeypatch: pytest.MonkeyPatch) -> InMemorySpanExporter:
    """What `setup_telemetry` would send to the Collector, captured in memory."""
    exporter = InMemorySpanExporter()
    monkeypatch.setattr(telemetry, "OTLPSpanExporter", lambda **_: exporter)
    return exporter


def _closed_port() -> int:
    """A local port nothing listens on, so exports fail fast and for real."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def no_globals(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Record what would be installed globally instead of installing it."""
    installed: list[str] = []
    monkeypatch.setattr(telemetry, "_installed", None)
    monkeypatch.setattr(
        telemetry.trace, "set_tracer_provider", lambda _p: installed.append("tracer")
    )
    monkeypatch.setattr(
        telemetry.metrics, "set_meter_provider", lambda _p: installed.append("meter")
    )
    monkeypatch.setattr(
        telemetry.propagate,
        "set_global_textmap",
        lambda p: installed.append(f"propagator:{type(p).__name__}"),
    )
    monkeypatch.setattr(telemetry, "_instrument_libraries", lambda: installed.append("libraries"))
    yield installed
    handle = telemetry._installed
    if handle is not None:
        handle.shutdown(timeout_seconds=1)


def _enabled_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "otel_enabled": True,
        "otlp_endpoint": f"http://127.0.0.1:{_closed_port()}",
        "otel_export_timeout_seconds": 1.0,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def test_disabled_installs_nothing(no_globals: list[str]) -> None:
    """The default: no providers, no exporter threads, no patched libraries."""
    handle = setup_telemetry(Settings(_env_file=None))  # type: ignore[call-arg]

    assert not handle.enabled
    assert handle.tracer_provider is None
    assert handle.meter_provider is None
    assert no_globals == []
    handle.shutdown(timeout_seconds=1)  # a no-op, and must not raise


def test_enabled_installs_providers_and_patches_libraries(no_globals: list[str]) -> None:
    settings = _enabled_settings()

    handle = setup_telemetry(settings, service_name="policy-assistant-worker")

    assert handle.enabled
    assert no_globals == [
        "tracer",
        "meter",
        "propagator:TraceparentOnlyPropagator",
        "libraries",
    ]
    assert handle.tracer_provider is not None
    attributes = handle.tracer_provider.resource.attributes
    assert attributes["service.name"] == "policy-assistant-worker"
    assert attributes["deployment.environment.name"] == settings.environment.value


def test_second_setup_returns_the_installed_handle(no_globals: list[str]) -> None:
    """The globals accept one provider per process; a second set would be lost."""
    settings = _enabled_settings()

    first = setup_telemetry(settings)
    second = setup_telemetry(settings)

    assert second is first
    assert no_globals == [
        "tracer",
        "meter",
        "propagator:TraceparentOnlyPropagator",
        "libraries",
    ]


class _SlowExporter(SpanExporter):
    """An exporter that takes `delay` seconds per batch, like a Collector timing out."""

    def __init__(self, delay: float) -> None:
        self.delay = delay

    def export(self, spans: Any) -> SpanExportResult:
        time.sleep(self.delay)
        return SpanExportResult.FAILURE

    def shutdown(self) -> None:
        pass


def test_shutdown_is_bounded_with_a_full_queue(
    no_globals: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SDK's `force_flush` ignores its timeout and exports batch after batch.

    Five spans fit one batch, which hid this: 2000 spans are four batches at
    a second each, far past the one-second budget unless the handle bounds it.
    """
    monkeypatch.setattr(telemetry, "OTLPSpanExporter", lambda **_: _SlowExporter(1.0))
    handle = setup_telemetry(_enabled_settings())
    assert handle.tracer_provider is not None
    tracer = handle.tracer_provider.get_tracer(__name__)
    for _ in range(2000):
        with tracer.start_as_current_span("queued"):
            pass

    started = time.monotonic()
    handle.shutdown(timeout_seconds=1)
    elapsed = time.monotonic() - started

    assert elapsed < 1.5
    assert not handle.enabled
    handle.shutdown(timeout_seconds=1)  # idempotent


def test_flush_is_bounded_too(no_globals: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telemetry, "OTLPSpanExporter", lambda **_: _SlowExporter(1.0))
    handle = setup_telemetry(_enabled_settings())
    assert handle.tracer_provider is not None
    tracer = handle.tracer_provider.get_tracer(__name__)
    for _ in range(2000):
        with tracer.start_as_current_span("queued"):
            pass

    started = time.monotonic()
    assert handle.flush(timeout_seconds=1) is False
    assert time.monotonic() - started < 1.5


def test_shutdown_never_raises_and_stops_both_providers() -> None:
    """A tracer provider that fails must not keep the meter provider running."""
    stopped: list[str] = []

    class Exploding:
        def shutdown(self) -> None:
            raise RuntimeError("exporter broke")

    class Meters:
        def shutdown(self, timeout_millis: int) -> None:
            stopped.append("meters")

    handle = TelemetryHandle(
        service_name="x",
        tracer_provider=Exploding(),  # type: ignore[arg-type]
        meter_provider=Meters(),  # type: ignore[arg-type]
    )

    handle.shutdown(timeout_seconds=1)

    assert stopped == ["meters"]


def test_a_second_lifespan_still_exports(
    no_globals: list[str], exported: InMemorySpanExporter
) -> None:
    """setup -> span -> flush -> setup -> span: both spans must leave.

    A shutdown at the end of the first lifespan would leave the second with a
    dead provider that the globals refuse to replace, exporting nothing.
    """
    first = setup_telemetry(_enabled_settings())
    assert first.tracer_provider is not None
    with first.tracer_provider.get_tracer(__name__).start_as_current_span("first"):
        pass
    assert first.flush(timeout_seconds=2)

    second = setup_telemetry(_enabled_settings())
    assert second is first and second.enabled
    assert second.tracer_provider is not None
    with second.tracer_provider.get_tracer(__name__).start_as_current_span("second"):
        pass
    assert second.flush(timeout_seconds=2)

    assert [span.name for span in exported.get_finished_spans()] == ["first", "second"]


def test_setup_after_shutdown_reports_disabled(no_globals: list[str]) -> None:
    """Not the dead handle with `enabled=True`: nothing could export through it."""
    first = setup_telemetry(_enabled_settings())
    first.shutdown(timeout_seconds=1)

    again = setup_telemetry(_enabled_settings())

    assert not again.enabled


def test_the_api_lifespan_flushes_and_never_shuts_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.main as main

    calls: list[str] = []

    class Handle:
        enabled = False

        def flush(self, timeout_seconds: float) -> bool:
            calls.append("flush")
            return True

        def shutdown(self, timeout_seconds: float) -> None:
            calls.append("shutdown")

    monkeypatch.setattr(main, "setup_telemetry", lambda *_args, **_kw: Handle())

    for _ in range(2):
        with TestClient(main.create_app()):
            pass

    assert calls == ["flush", "flush"]


def test_endpoint_with_credentials_is_refused_without_quoting_it(no_globals: list[str]) -> None:
    """Every process that installs an exporter checks the address, not only the API."""
    settings = _enabled_settings(otlp_endpoint=f"http://user:{MARKER}@127.0.0.1:4317")

    with pytest.raises(ConfigurationError) as raised:
        setup_telemetry(settings, service_name="policy-assistant-worker")

    assert MARKER not in f"{raised.value} {raised.value.detail}"
    assert no_globals == []


def test_engines_are_built_through_the_patchable_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Telemetry traces SQL by patching `sqlalchemy.ext.asyncio.create_async_engine`.

    A module that imported the function by name at load time would keep the
    unpatched original, and every query would silently go untraced.
    """
    calls: list[str] = []
    original = sa_asyncio.create_async_engine

    def recording(url: str, **kwargs: Any) -> Any:
        calls.append(url)
        return original(url, **kwargs)

    monkeypatch.setattr(sa_asyncio, "create_async_engine", recording)

    create_engine(Settings(_env_file=None))  # type: ignore[call-arg]

    assert len(calls) == 1


@pytest.mark.parametrize("enabled", [False, True])
def test_app_is_instrumented_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    """The instrumentation wraps the middleware stack rather than adding to
    `user_middleware`, so its own marker is what shows it was applied."""
    from app.core.config import get_settings
    from app.main import create_app

    monkeypatch.setenv("OTEL_ENABLED", str(enabled).lower())
    get_settings.cache_clear()
    try:
        app = create_app()
    finally:
        get_settings.cache_clear()

    assert getattr(app, "_is_instrumented_by_opentelemetry", False) is enabled


def test_health_is_not_traced() -> None:
    """Probes every few seconds would bury the traces worth reading."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    app = FastAPI()

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/v1/chat")
    def chat() -> dict[str, str]:
        return {"answer": "ok"}

    instrument_app(app, tracer_provider=provider)

    with TestClient(app) as client:
        client.get("/health")
        client.get("/api/v1/chat")

    routes = {span.attributes.get("http.route") for span in exporter.get_finished_spans()}
    assert "/api/v1/chat" in routes
    assert "/health" not in routes


def test_only_the_health_path_is_untraced() -> None:
    """The exclusion is searched in the whole URL, host included.

    Unanchored, "health" silenced every request to a host named like
    health-api.example: no server spans and no HTTP metrics for any route.
    """
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    app = FastAPI()

    @app.get("/api/v1/chat")
    def chat() -> dict[str, str]:
        return {"answer": "ok"}

    @app.get("/api/v1/healthcare-policy")
    def similar() -> dict[str, str]:
        return {"answer": "ok"}

    instrument_app(app, tracer_provider=provider)

    with TestClient(app, base_url="http://health-api.test") as client:
        client.get("/api/v1/chat")
        client.get("/api/v1/healthcare-policy")

    routes = {span.attributes.get("http.route") for span in exporter.get_finished_spans()}
    assert {"/api/v1/chat", "/api/v1/healthcare-policy"} <= routes


# --- No text in exported spans -----------------------------------------------
#
# Each test was shown to fail with the exporter unwrapped (the marker appears in
# `http.url`, the exception event, the status description and the retry reason).


def test_fastapi_spans_carry_no_text() -> None:
    """Everything a caller sends is user text: the query string, the raw path
    (a file name where an id belongs, any path at all on a 404), the
    User-Agent header, and an unhandled exception's message."""
    provider, exporter = _sanitized_provider()
    app = FastAPI()

    @app.get("/search")
    def search(q: str) -> dict[str, str]:
        return {"ok": "yes"}

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError(f"failed on {MARKER}")

    @app.get("/api/v1/documents/{document_id}")
    def document(document_id: uuid.UUID) -> dict[str, str]:
        return {"id": str(document_id)}

    instrument_app(app, tracer_provider=provider)
    headers = {
        "User-Agent": f"agent/{MARKER}",
        "Host": f"{MARKER.lower()}.example",
        "X-Forwarded-For": MARKER,
        "traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
        "tracestate": f"vendor={MARKER}",
    }
    with TestClient(app, raise_server_exceptions=False, headers=headers) as client:
        client.get(f"/search?q={MARKER}")
        client.get("/boom")
        assert client.get(f"/api/v1/documents/{MARKER}.pdf").status_code == 422
        assert client.get(f"/nowhere/{MARKER}").status_code == 404

    spans = exporter.get_finished_spans()
    routes = {span.attributes.get("http.route") for span in spans}
    assert routes >= {"/search", "/boom", "/api/v1/documents/{document_id}"}
    unknown = [s for s in spans if s.name == "GET" and s.kind.name == "SERVER"]
    assert unknown, "the 404 produced no server span; the test would prove nothing"
    assert unknown[0].attributes["http.status_code"] == 404  # type: ignore[index]
    for span in spans:
        dumped = _dump(span)
        assert MARKER not in dumped and MARKER.lower() not in dumped, span.name
    # The propagated trace is still continued: ids survive, only text goes.
    assert spans[0].context.trace_id == 0x0AF7651916CD43DD8448EB211C80319C
    failed = [s for s in spans if any(event.name == "exception" for event in s.events)]
    assert failed, "the exception event itself should stay, with its type"
    assert failed[0].events[0].attributes["exception.type"].endswith("RuntimeError")  # type: ignore[index]


def test_celery_spans_carry_no_text() -> None:
    """Celery puts `str(exc)` in the status description and the retry reason."""
    provider, exporter = _sanitized_provider()
    app = Celery("leak-test", broker="memory://", backend="cache+memory://")
    app.conf.task_always_eager = True

    @app.task(bind=True, max_retries=1)  # type: ignore[untyped-decorator]
    def flaky(self: Any) -> None:
        if not self.request.retries:
            raise self.retry(exc=ValueError(f"retry {MARKER}"), countdown=0)
        raise ValueError(f"failed {MARKER}")

    instrumentor = CeleryInstrumentor()
    instrumentor.instrument(tracer_provider=provider)  # type: ignore[no-untyped-call]
    try:
        flaky.apply()
    finally:
        instrumentor.uninstrument()  # type: ignore[no-untyped-call]

    spans = exporter.get_finished_spans()
    assert spans, "Celery produced no spans; the test would prove nothing"
    for span in spans:
        assert MARKER not in _dump(span), span.name


def test_sanitizer_drops_every_text_field() -> None:
    """The fields SQLAlchemy and the HTTP clients fill, checked directly."""
    from opentelemetry.trace import Status, StatusCode

    provider, exporter = _sanitized_provider()
    tracer = provider.get_tracer(__name__)
    with tracer.start_as_current_span("SELECT") as span:
        span.set_attribute("db.statement", "SELECT * FROM documents WHERE id = $1")
        span.set_attribute("http.url", f"https://user:{MARKER}@api.test/v1/x?q={MARKER}#{MARKER}")
        span.set_attribute("url.full", f"https://api.test/v1/x?q={MARKER}")
        span.set_attribute("http.target", f"/v1/x?q={MARKER}")
        span.set_attribute("url.query", f"q={MARKER}")
        span.set_attribute("celery.retry.reason", MARKER)
        span.add_event("exception", {"exception.message": MARKER, "exception.stacktrace": MARKER})
        span.set_status(Status(StatusCode.ERROR, f"Key (filename)=({MARKER}) already exists"))

    (exported_span,) = exporter.get_finished_spans()
    assert MARKER not in _dump(exported_span)
    attributes = exported_span.attributes or {}
    assert attributes["http.url"] == "https://api.test/v1/x"
    assert attributes["http.target"] == "/v1/x"
    assert attributes["db.statement"] == "SELECT * FROM documents WHERE id = $1"
    assert exported_span.status.status_code is StatusCode.ERROR


def test_setup_telemetry_exports_through_the_sanitizer(
    no_globals: list[str], exported: InMemorySpanExporter
) -> None:
    """The wiring, not only the class: what setup builds is what gets cleaned."""
    handle = setup_telemetry(_enabled_settings())
    assert handle.tracer_provider is not None
    with handle.tracer_provider.get_tracer(__name__).start_as_current_span("failing") as span:
        span.record_exception(RuntimeError(MARKER))
    assert handle.flush(timeout_seconds=2)

    (span_out,) = exported.get_finished_spans()
    assert MARKER not in _dump(span_out)


@pytest.mark.parametrize("enabled", [False, True])
def test_processes_create_their_zero_series_when_enabled(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    """The API and the worker prime their counters; a disabled process does not."""
    import app.main as main
    import app.worker as worker

    primed: list[str] = []

    class Handle:
        def __init__(self) -> None:
            self.enabled = enabled

        def flush(self, timeout_seconds: float) -> bool:
            return True

    monkeypatch.setattr(main, "setup_telemetry", lambda *_a, **_k: Handle())
    monkeypatch.setattr(main, "observe_counters", lambda *_a, **_k: None)
    monkeypatch.setattr(main, "prime_api_series", lambda: primed.append("api"))
    monkeypatch.setattr(worker, "setup_telemetry", lambda *_a, **_k: Handle())
    monkeypatch.setattr(worker, "prime_worker_series", lambda: primed.append("worker"))
    monkeypatch.setattr(worker, "_telemetry", None)

    with TestClient(main.create_app()):
        pass
    worker._start_worker_telemetry()

    assert primed == (["api", "worker"] if enabled else [])


def test_flush_reports_a_provider_that_says_it_failed() -> None:
    """`force_flush` returns False for a failed export rather than raising."""

    class Failing:
        def force_flush(self, timeout_millis: int) -> bool:
            return False

    handle = TelemetryHandle(service_name="x", tracer_provider=Failing())  # type: ignore[arg-type]

    assert handle.flush(timeout_seconds=1) is False


EXIT_SCRIPT = textwrap.dedent(
    """
    import sys

    from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

    from app.core import telemetry
    from app.core.config import Settings


    class FileExporter(SpanExporter):
        def export(self, spans):
            with open(sys.argv[1], "a") as out:
                out.writelines(span.name + "\\n" for span in spans)
            return SpanExportResult.SUCCESS

        def shutdown(self):
            pass


    telemetry.OTLPSpanExporter = lambda **_: FileExporter()
    telemetry._instrument_libraries = lambda: None
    settings = Settings(_env_file=None, otel_enabled=True, otlp_endpoint="http://127.0.0.1:4317")
    handle = telemetry.setup_telemetry(settings, "exit-test")
    with handle.tracer_provider.get_tracer("t").start_as_current_span("last-span"):
        pass
    # A normal exit: only the exit hook can export the span.
    """
)


def test_the_last_span_is_exported_at_a_normal_exit(tmp_path: Path) -> None:
    """Beat relies on the exit hook. At interpreter exit Python 3.12 refuses to
    start a thread, so a hook that starts one exports nothing and prints a
    RuntimeError, while the process still exits 0."""
    out = tmp_path / "exported.txt"
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(  # noqa: S603 -- our own interpreter and script
        [sys.executable, "-c", EXIT_SCRIPT, str(out)],
        cwd=root,
        env={"PATH": "", "PYTHONPATH": str(root), "OTEL_ENABLED": "false"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr and "Exception ignored" not in result.stderr
    assert out.exists() and out.read_text().split() == ["last-span"], result.stderr


def test_the_host_header_never_becomes_a_metric_label(
    no_globals: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every Host a caller sends was a new series in three HTTP metrics.

    Uses the meter provider `setup_telemetry` builds, so the wiring of the
    views is tested along with the views themselves.
    """
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    reader = InMemoryMetricReader()
    monkeypatch.setattr(telemetry, "PeriodicExportingMetricReader", lambda *_a, **_k: reader)
    handle = setup_telemetry(_enabled_settings())
    app = FastAPI()

    @app.get("/api/v1/chat")
    def chat() -> dict[str, str]:
        return {"answer": "ok"}

    # A recording tracer: exemplars are taken only inside a sampled span, and
    # the Host leaked through the exemplars, not the series.
    instrument_app(app, tracer_provider=TracerProvider(), meter_provider=handle.meter_provider)
    with TestClient(app) as client:
        for host in ("alpha-hostmark.example", "beta-hostmark.example"):
            client.get("/api/v1/chat", headers={"Host": host})

    data = reader.get_metrics_data()
    assert data is not None
    by_name = {
        metric.name: list(metric.data.data_points)
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }
    assert "http.server.duration" in by_name
    for name in ("http.server.duration", "http.server.response.size"):
        (point,) = by_name[name]  # one series for both hosts
        assert set(point.attributes) <= telemetry.HTTP_METRIC_LABELS, name
    exemplars = list(by_name["http.server.duration"][0].exemplars)
    assert exemplars, "no exemplars recorded; the check below would prove nothing"
    assert all(e.trace_id for e in exemplars), "exemplars must still link to their trace"
    # The whole OTLP message the Collector would receive, exemplars included.
    assert b"hostmark" not in encode_metrics(data).SerializeToString()


def test_outbound_calls_carry_only_traceparent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller's tracestate and baggage went to the model provider.

    The httpx instrumentation writes the active context into every outgoing
    request, before any span is exported, so the exporter's cleaning cannot
    help. The request goes to a local server that records its headers.
    """
    import http.server
    import threading

    import httpx
    from opentelemetry import propagate
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    received: dict[str, str] = {}

    class Upstream(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            received.update({key.lower(): value for key, value in self.headers.items()})
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    # What `setup_telemetry` installs with `set_global_textmap`, swapped in
    # for this test only.
    monkeypatch.setattr(propagate, "_HTTP_TEXT_FORMAT", telemetry.TraceparentOnlyPropagator())
    provider = TracerProvider()
    app = FastAPI()

    @app.get("/api/v1/chat")
    def chat() -> dict[str, str]:
        httpx.post(f"http://127.0.0.1:{server.server_port}/v1/embeddings", json={})
        return {"answer": "ok"}

    instrument_app(app, tracer_provider=provider)
    instrumentor = HTTPXClientInstrumentor()
    instrumentor.instrument(tracer_provider=provider)  # type: ignore[no-untyped-call]
    try:
        with TestClient(app) as client:
            client.get(
                "/api/v1/chat",
                headers={
                    "traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
                    "tracestate": f"vendor={MARKER}",
                    "baggage": f"user={MARKER}",
                },
            )
    finally:
        instrumentor.uninstrument()  # type: ignore[no-untyped-call]
        server.shutdown()

    assert received, "the upstream call was not made; the test would prove nothing"
    assert received["traceparent"].startswith("00-0af7651916cd43dd8448eb211c80319c-")
    assert "tracestate" not in received and "baggage" not in received
    assert MARKER not in repr(received)
