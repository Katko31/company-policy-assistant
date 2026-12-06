"""OpenTelemetry setup: tracer and meter providers, exporters, auto-instrumentation.

Business code never touches this module. It writes spans and metrics against
`opentelemetry-api` only (`trace.get_tracer(__name__)`, `metrics.get_meter(__name__)`),
which is a set of no-ops until a provider is installed. Installing one is the
composition root's job -- `lifespan` for the API, the worker and consumer entry
points for theirs -- and happens here.

Four properties are deliberate:

  - **Off by default.** With `OTEL_ENABLED=false` (the default and what tests
    use) nothing is installed, no exporter exists and no thread is started.
  - **Never fails or delays a request.** Spans and metrics are exported from
    background threads in batches, each export bounded by
    `OTEL_EXPORT_TIMEOUT_SECONDS`. A Collector that is down costs dropped
    telemetry and a log warning from the exporter, nothing more.
  - **Installed for the life of the process.** The OpenTelemetry globals can
    be set only once, so a second call returns the handle already installed.
    The API's lifespan therefore only flushes on exit: a shut-down provider
    could never be replaced, and a second lifespan in the same process would
    export nothing. Providers are shut down at process exit.
  - **No text leaves the process.** The application's own spans carry no
    text (`app/core/tracing.py`), but the library instrumentations record
    exception messages, stack traces, full URLs with their query strings and
    Celery retry reasons. Every span passes through `SanitizingSpanExporter`
    before export, which keeps the shape of the trace and drops the text.

ruff (TID251) forbids importing `opentelemetry.sdk`, `opentelemetry.exporter`
and `opentelemetry.instrumentation` anywhere except the composition roots; see
`[tool.ruff.lint.flake8-tidy-imports]` in pyproject.toml.
"""

import atexit
import inspect
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from fastapi import FastAPI
from opentelemetry import metrics, propagate, trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.celery import CeleryInstrumentor
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.propagators.textmap import (
    Getter,
    Setter,
    TextMapPropagator,
    default_getter,
    default_setter,
)
from opentelemetry.sdk.metrics import Exemplar, ExemplarReservoir, MeterProvider
from opentelemetry.sdk.metrics._internal.aggregation import _Aggregation
from opentelemetry.sdk.metrics._internal.view import _default_reservoir_factory
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import View
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Link, SpanContext, SpanKind, Status
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from opentelemetry.util.types import Attributes

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.startup import safe_otlp_endpoint, verify_otlp_endpoint

logger = get_logger(__name__)

_PACKAGE_NAME = "company-policy-assistant"

# Probes every few seconds would bury the traces worth reading. The
# instrumentation searches each regular expression in the full URL, host
# included, so the pattern is anchored to the path: a bare "health" would also
# match a host such as health-api.example and silence every request it serves.
# The URL it sees carries no query string.
UNTRACED_URLS = r"^[a-z]+://[^/]+/health/?$"

# Attributes the library instrumentations fill with free text: an exception's
# message, a raw query string, a Celery retry or revoke reason (`str(exc)`),
# the caller's User-Agent header.
_TEXT_ATTRIBUTES = frozenset(
    {
        "url.query",
        "celery.retry.reason",
        "celery.revoked.reason",
        "exception.message",
        "http.user_agent",
        "user_agent.original",
    }
)
# Attributes holding a URL: kept on client spans (the address this process
# called), but without credentials, query or fragment.
_URL_ATTRIBUTES = frozenset({"http.url", "url.full", "http.target"})
# On a server span these hold what the caller sent: the raw path (a file name
# in place of an id, any path at all on a 404), the Host header, and the client
# address, which X-Forwarded-For can set to any text. Dropped; `http.route`
# keeps the template, and an unknown route keeps only the method and status.
_SERVER_CALLER_ATTRIBUTES = frozenset(
    {
        "http.url",
        "url.full",
        "http.target",
        "url.path",
        "http.host",
        "http.server_name",
        "net.host.name",
        "server.address",
        "http.client_ip",
        "client.address",
        "net.peer.ip",
        "net.peer.port",
        "net.sock.peer.addr",
        "net.sock.peer.port",
        "network.peer.address",
        "network.peer.port",
    }
)

# The labels the HTTP server metrics may keep. Everything else the
# instrumentation records comes from the request -- the Host header in
# `http.host` and `http.server_name` -- and every new value would be a new
# series. A View applies this to the metrics themselves, which the span
# exporter never sees. `http.target` is the route template on these metrics.
HTTP_METRIC_LABELS = frozenset(
    {"http.method", "http.status_code", "http.target", "http.scheme", "http.flavor"}
)


class _AllowlistedExemplars(ExemplarReservoir):
    """An exemplar reservoir that keeps only allowlisted attributes.

    A View's `attribute_keys` shapes the series, but the SDK keeps every
    attribute it dropped on the exemplar, as `filtered_attributes`, and
    exports it: the Host header went out that way after the View removed it
    from the labels. The trace and span ids, which are what link a graph to
    its trace, come from the context and are kept.
    """

    def __init__(self, inner: ExemplarReservoir) -> None:
        self._inner = inner

    def offer(
        self, value: float, time_unix_nano: int, attributes: Attributes, context: Context
    ) -> None:
        kept = {k: v for k, v in (attributes or {}).items() if k in HTTP_METRIC_LABELS}
        self._inner.offer(value, time_unix_nano, kept, context)

    def collect(self, point_attributes: Attributes) -> list[Exemplar]:
        return self._inner.collect(point_attributes)


def _allowlisted_reservoir(
    aggregation_type: type[_Aggregation[Any]],
) -> Callable[..., ExemplarReservoir]:
    """The SDK's own reservoir for this aggregation, wrapped."""
    inner = _default_reservoir_factory(aggregation_type)

    def build(**kwargs: Any) -> ExemplarReservoir:
        # The SDK calls builders with keyword arguments only (size, boundaries).
        return _AllowlistedExemplars(inner(**kwargs))  # type: ignore[call-arg]

    return build


def metric_views() -> list[View]:
    """Views every meter provider here is built with; tests use them too."""
    return [
        View(
            instrument_name="http.server.*",
            attribute_keys=set(HTTP_METRIC_LABELS),
            exemplar_reservoir_factory=_allowlisted_reservoir,
        )
    ]


class TraceparentOnlyPropagator(TextMapPropagator):
    """W3C trace context without `tracestate`, and no baggage at all.

    The default propagators take `tracestate` and `baggage` from the incoming
    request and write them back into every outgoing one: a caller's text went
    to the model provider in the headers of the embeddings call, before any
    span was exported. `traceparent` -- ids and flags only -- is what links
    the traces, from the API into the worker too, and is all that is kept.
    """

    def __init__(self) -> None:
        self._inner = TraceContextTextMapPropagator()

    def extract(
        self, carrier: Any, context: Context | None = None, getter: Getter[Any] = default_getter
    ) -> Context:
        extracted = self._inner.extract(carrier, context, getter)
        span_context = trace.get_current_span(extracted).get_span_context()
        if not span_context.is_valid or not span_context.trace_state:
            return extracted
        clean = _without_trace_state(span_context)
        assert clean is not None
        return trace.set_span_in_context(trace.NonRecordingSpan(clean), extracted)

    def inject(
        self, carrier: Any, context: Context | None = None, setter: Setter[Any] = default_setter
    ) -> None:
        self._inner.inject(carrier, context, setter)

    @property
    def fields(self) -> set[str]:
        return {"traceparent"}


# Exception events keep only the class name, like `error.type` on our spans.
_EXCEPTION_EVENT_KEEPS = frozenset({"exception.type", "exception.escaped"})


def _strip_url(value: str) -> str:
    """A URL or request target without userinfo, query string or fragment."""
    try:
        parts = urlsplit(value)
        netloc = parts.netloc.rpartition("@")[2]
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except ValueError:
        return value.split("?", 1)[0].split("#", 1)[0].rpartition("@")[2]


def _clean_attributes(
    attributes: Attributes, *, keep: frozenset[str] | None = None, server: bool = False
) -> Attributes:
    if not attributes:
        return attributes
    cleaned: dict[str, object] = {}
    for key, value in attributes.items():
        if keep is not None and key not in keep:
            continue
        if key in _TEXT_ATTRIBUTES or (server and key in _SERVER_CALLER_ATTRIBUTES):
            continue
        if key in _URL_ATTRIBUTES and isinstance(value, str):
            value = _strip_url(value)
        cleaned[key] = value
    return cleaned  # type: ignore[return-value]


def _without_trace_state(context: SpanContext | None) -> SpanContext | None:
    """The same ids and flags, without `tracestate`.

    An incoming `tracestate` header is free text from the caller, and the
    server span inherits it from the propagated parent. Trace and span ids,
    which are what link the traces, stay.
    """
    if context is None or not context.trace_state:
        return context
    return SpanContext(
        trace_id=context.trace_id,
        span_id=context.span_id,
        is_remote=context.is_remote,
        trace_flags=context.trace_flags,
    )


def sanitize_span(span: ReadableSpan) -> ReadableSpan:
    """A copy of `span` with every free-text field removed.

    Kept: name, ids, timing, kind, links, the status code, the route
    template, the exception class. Dropped: the status description (Celery
    and SQLAlchemy put `str(exc)` there, and a database error quotes the
    offending row), exception messages and stack traces, query strings, URL
    credentials, the User-Agent, `tracestate`, and on server spans the raw
    request path, the Host header and the client address.
    """
    events = [
        Event(
            event.name,
            _clean_attributes(
                event.attributes,
                keep=_EXCEPTION_EVENT_KEEPS if event.name == "exception" else None,
            ),
            event.timestamp,
        )
        for event in span.events
    ]
    return ReadableSpan(
        name=span.name,
        context=_without_trace_state(span.context),
        parent=_without_trace_state(span.parent),
        resource=span.resource,
        attributes=_clean_attributes(span.attributes, server=span.kind is SpanKind.SERVER),
        events=events,
        links=[
            Link(_without_trace_state(link.context), link.attributes)  # type: ignore[arg-type]
            for link in span.links
        ],
        kind=span.kind,
        status=Status(span.status.status_code),
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class SanitizingSpanExporter(SpanExporter):
    """Wraps an exporter so that no span reaches it with free text in it.

    One choke point for every source of spans, including instrumentations
    added later, instead of a rule each of them would have to follow.
    """

    def __init__(self, inner: SpanExporter) -> None:
        self._inner = inner

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self._inner.export([sanitize_span(span) for span in spans])

    def shutdown(self, timeout_millis: float = 30_000) -> None:
        # The batch processor passes its remaining budget only to exporters
        # whose `shutdown` names `timeout_millis`.
        if "timeout_millis" in inspect.signature(self._inner.shutdown).parameters:
            self._inner.shutdown(timeout_millis=timeout_millis)  # type: ignore[call-arg]
        else:
            self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._inner.force_flush(timeout_millis)


class _BoundedBatchSpanProcessor(BatchSpanProcessor):
    """A `BatchSpanProcessor` whose shutdown takes a time limit.

    The SDK's `shutdown()` takes none and waits up to 30 s. The batch
    processor underneath does take one: it wakes its existing worker thread,
    which exports what is queued until the limit, and then stops it. No new
    thread is started, which matters at interpreter exit, where Python 3.12
    refuses to start one.
    """

    def shutdown(self, timeout_millis: float = 30_000) -> None:
        self._batch_processor.shutdown(timeout_millis=timeout_millis)


def _within(deadline: float, *steps: Callable[[], object]) -> bool:
    """Run each step on its own daemon thread and wait for all until `deadline`.

    Used by `flush` only: at interpreter exit no thread can be started, so
    `shutdown` relies on the SDK's own threads instead. The SDK cannot bound a
    flush itself: `BatchSpanProcessor.force_flush`
    ignores its timeout and exports the whole queue, one exporter timeout per
    batch (opentelemetry-python#4568). A step still running at the deadline is
    abandoned; it is a daemon thread, so it cannot hold the process open.
    Each step runs on its own, so one that fails or hangs does not stop the
    others.

    Returns:
        Whether every step finished in time without raising.
    """
    failed: list[str] = []

    def run(step: Callable[[], object]) -> None:
        try:
            # `force_flush` reports a failed export as False, not as an error.
            if step() is False:
                failed.append("flush returned False")
        except Exception as exc:
            failed.append(type(exc).__name__)

    threads = [threading.Thread(target=run, args=(step,), daemon=True) for step in steps]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    hung = any(thread.is_alive() for thread in threads)
    if failed or hung:
        logger.warning(
            "Telemetry flush incomplete; the last spans or metrics may be lost",
            extra={"failed": failed, "timed_out": hung},
        )
    return not failed and not hung


@dataclass
class TelemetryHandle:
    """What `setup_telemetry` installed, so it can be flushed on shutdown.

    Both providers are None when telemetry is disabled; `shutdown` is then a
    no-op, so callers never need to branch on whether telemetry is on.
    """

    service_name: str
    tracer_provider: TracerProvider | None = None
    meter_provider: MeterProvider | None = None
    span_processor: _BoundedBatchSpanProcessor | None = field(default=None, repr=False)
    _shut_down: bool = field(default=False, repr=False)

    @property
    def enabled(self) -> bool:
        """Whether providers are installed and still exporting."""
        return self.tracer_provider is not None and not self._shut_down

    def flush(self, timeout_seconds: float) -> bool:
        """Export what is buffered, keeping the providers running.

        What the API's lifespan calls on exit. Never raises, and returns
        within `timeout_seconds` whatever the Collector does.
        """
        if not self.enabled:
            return True
        millis = int(timeout_seconds * 1000)
        steps: list[Callable[[], object]] = []
        if self.tracer_provider is not None:
            steps.append(lambda: self.tracer_provider.force_flush(millis))  # type: ignore[union-attr]
        if self.meter_provider is not None:
            steps.append(lambda: self.meter_provider.force_flush(millis))  # type: ignore[union-attr]
        return _within(time.monotonic() + timeout_seconds, *steps)

    def shutdown(self, timeout_seconds: float) -> None:
        """Export what is buffered and stop exporting, within `timeout_seconds`.

        For the end of the process: the worker's pool processes, the consumer,
        and the exit hook. Starts no thread, because at interpreter exit Python
        refuses to; the SDK's own export threads do the work, each bounded.
        Spans get half the budget and metrics the rest, so neither can starve
        the other. Never raises; a provider that fails does not stop the other.
        """
        if not self.enabled:
            return
        self._shut_down = True
        deadline = time.monotonic() + timeout_seconds
        failed: list[str] = []

        def attempt(step: Callable[[], object]) -> None:
            try:
                step()
            except Exception as exc:
                failed.append(type(exc).__name__)

        if self.span_processor is not None:
            processor = self.span_processor
            attempt(lambda: processor.shutdown(timeout_millis=timeout_seconds * 500))
        if self.tracer_provider is not None:
            # With the processor already stopped this only marks the provider.
            attempt(self.tracer_provider.shutdown)
        if self.meter_provider is not None:
            meters = self.meter_provider
            remaining = max(0.0, deadline - time.monotonic())
            attempt(lambda: meters.shutdown(timeout_millis=remaining * 1000))
        if failed:
            logger.warning(
                "Telemetry shutdown incomplete; the last spans or metrics may be lost",
                extra={"failed": failed},
            )


_lock = threading.Lock()
_installed: TelemetryHandle | None = None


def setup_telemetry(settings: Settings, service_name: str | None = None) -> TelemetryHandle:
    """Install tracer and meter providers that export over OTLP.

    Args:
        settings: Application settings.
        service_name: The `service.name` resource attribute. Each process
            passes its own (API, worker, consumer), so their telemetry can be
            told apart; defaults to `OTEL_SERVICE_NAME`.

    Returns:
        A handle whose `shutdown` flushes what is buffered. When telemetry is
        disabled the handle holds no providers.
    """
    global _installed
    name = service_name or settings.otel_service_name

    if not settings.otel_enabled:
        return TelemetryHandle(service_name=name)

    # Every process that exports checks the address, not only the API.
    verify_otlp_endpoint(settings)

    with _lock:
        if _installed is not None:
            if not _installed.enabled:
                # Shut down already, and the globals cannot take a new provider.
                logger.warning(
                    "Telemetry was shut down in this process and cannot be reinstalled",
                    extra={"service_name": name},
                )
                return TelemetryHandle(service_name=name)
            if _installed.service_name != name:
                logger.warning(
                    "Telemetry is already installed under another service name",
                    extra={"installed": _installed.service_name, "requested": name},
                )
            return _installed

        resource = Resource.create(
            {
                "service.name": name,
                "service.version": _service_version(),
                "deployment.environment.name": settings.environment.value,
            }
        )
        timeout = settings.otel_export_timeout_seconds

        # Shut down at exit by the handle below, which bounds the wait; the
        # SDK's own atexit hooks would not.
        tracer_provider = TracerProvider(resource=resource, shutdown_on_exit=False)
        span_processor = _BoundedBatchSpanProcessor(
            SanitizingSpanExporter(
                OTLPSpanExporter(endpoint=settings.otlp_endpoint, timeout=timeout)
            ),
            export_timeout_millis=int(timeout * 1000),
        )
        tracer_provider.add_span_processor(span_processor)

        meter_provider = MeterProvider(
            shutdown_on_exit=False,
            resource=resource,
            views=metric_views(),
            metric_readers=[
                PeriodicExportingMetricReader(
                    OTLPMetricExporter(endpoint=settings.otlp_endpoint, timeout=timeout),
                    export_interval_millis=int(settings.otel_metric_export_interval_seconds * 1000),
                    export_timeout_millis=int(timeout * 1000),
                )
            ],
        )

        trace.set_tracer_provider(tracer_provider)
        metrics.set_meter_provider(meter_provider)
        propagate.set_global_textmap(TraceparentOnlyPropagator())
        _instrument_libraries()

        handle = TelemetryHandle(
            service_name=name,
            tracer_provider=tracer_provider,
            meter_provider=meter_provider,
            span_processor=span_processor,
        )
        atexit.register(handle.shutdown, timeout)
        _installed = handle

    logger.info(
        "Telemetry enabled",
        extra={"service_name": name, "otlp_endpoint": safe_otlp_endpoint(settings.otlp_endpoint)},
    )
    return handle


def instrument_app(
    app: FastAPI,
    tracer_provider: trace.TracerProvider | None = None,
    meter_provider: metrics.MeterProvider | None = None,
) -> None:
    """Add the server-span and HTTP-metrics middleware to an application.

    Called from `create_app`, because middleware cannot be added once the
    application has started. It holds no resource: without explicit providers
    it uses the API's proxies, which start delegating once `setup_telemetry`
    installs the real ones in `lifespan`. Tests pass in-memory providers.
    """
    FastAPIInstrumentor.instrument_app(
        app,
        excluded_urls=UNTRACED_URLS,
        tracer_provider=tracer_provider,
        meter_provider=meter_provider,
    )


def _instrument_libraries() -> None:
    """Patch the client libraries every process uses.

    httpx carries every OpenAI call, so each LLM and embedding request becomes
    a client span with its status and duration. Headers are not recorded, so
    the API key never reaches a span.

    SQLAlchemy is patched at `sqlalchemy.ext.asyncio.create_async_engine`:
    every engine built afterwards is traced, which covers the API's single
    engine and the one each Celery task builds. `app/db/session.py` therefore
    calls it through the module, not a name imported at load time -- that name
    would still point at the unpatched function. Statements are recorded with
    their placeholders, never the bound values, so no document text leaves.

    Celery is patched on both sides: the API injects the trace context into the
    task headers when it queues an upload, and the worker continues that trace
    when it runs the task. Task arguments are not recorded.
    """
    HTTPXClientInstrumentor().instrument()  # type: ignore[no-untyped-call]
    SQLAlchemyInstrumentor().instrument(enable_commenter=False)  # type: ignore[no-untyped-call]
    CeleryInstrumentor().instrument()  # type: ignore[no-untyped-call]


def _service_version() -> str:
    """The installed package version, or `unknown` when run from a bare checkout."""
    try:
        return version(_PACKAGE_NAME)
    except PackageNotFoundError:
        return "unknown"
