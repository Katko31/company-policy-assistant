"""Application metrics: one place that names every instrument and its labels.

Code records through the functions here, never by creating instruments of its
own, so the full list of metrics, their units and their labels can be read in
one file and kept consistent with the dashboard and with the analytics events.

Rules every metric here follows:

  - **Labels are bounded.** Status, error code, model, client, outcome: a
    handful of values each. Never a request id, document id or file name --
    each distinct label set is a separate time series kept for weeks.
  - **No text, ever**, in a label or anywhere else.
  - **Semantics match the analytics events** (`app/services/CLAUDE.md`): the
    same `status` and `error_code` values, and the same latency definitions,
    so Grafana and `/analytics/summary` cannot disagree about what a number
    means.
  - **Missing is not zero.** Observable counters exist only for a component
    that exists; with no publisher or consumer there is no series at all, and
    the dashboard shows "No data" rather than a quiet flat line.
  - **Every label set a process can produce starts at 0** (`prime_*`).
    Prometheus' `increase()` works from samples it has seen, and a series
    that first appears at 1 has no 0 before it: its first increment never
    shows. That first increment -- one lost conversation, the first error of a
    kind -- is exactly what a dashboard must not hide.

Uses only `opentelemetry-api`: with no provider installed every call is a
no-op. Tests swap `_instruments` for a set built on an in-memory reader.
"""

import threading
import weakref
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Meter, Observation

from app.core.exceptions import AppError, GuardrailViolation

# Request latency spans tens of milliseconds (empty retrieval) to tens of
# seconds (a retried model call). The SDK's default buckets are sized for
# milliseconds and would put every request into the first two.
_LATENCY_BUCKETS_SECONDS = [0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 15, 30, 60]
_CHUNK_BUCKETS = [0, 1, 2, 3, 5, 8, 13, 21, 50, 100, 250, 500, 1000]


@dataclass(frozen=True)
class Instruments:
    """Every synchronous instrument, built from one meter."""

    chat_requests: metrics.Counter
    chat_duration: metrics.Histogram
    chat_llm_duration: metrics.Histogram
    chat_retrieved_chunks: metrics.Histogram
    conversation_storage_failures: metrics.Counter
    llm_tokens: metrics.Counter
    provider_retries: metrics.Counter
    provider_rate_limited: metrics.Counter
    ingestion_tasks: metrics.Counter
    ingestion_chunks: metrics.Histogram
    recovery_documents: metrics.Counter
    recovery_files_removed: metrics.Counter

    @classmethod
    def from_meter(cls, meter: Meter) -> "Instruments":
        return cls(
            chat_requests=meter.create_counter(
                "chat.requests",
                unit="{request}",
                description="Chat requests by outcome; one per analytics event.",
            ),
            chat_duration=meter.create_histogram(
                "chat.duration",
                unit="s",
                description="Chat latency, including the history commit or rollback.",
                explicit_bucket_boundaries_advisory=_LATENCY_BUCKETS_SECONDS,
            ),
            chat_llm_duration=meter.create_histogram(
                "chat.llm.duration",
                unit="s",
                description="Model latency of successful requests that called the model.",
                explicit_bucket_boundaries_advisory=_LATENCY_BUCKETS_SECONDS,
            ),
            chat_retrieved_chunks=meter.create_histogram(
                "chat.retrieved_chunks",
                unit="{chunk}",
                description="Passages that passed the threshold; 0 is an empty retrieval.",
                explicit_bucket_boundaries_advisory=_CHUNK_BUCKETS,
            ),
            conversation_storage_failures=meter.create_counter(
                "chat.conversation_storage_failures",
                unit="{request}",
                description=(
                    "Answered requests whose history could not be stored. They still "
                    "count as successes, which is why this is a metric of its own."
                ),
            ),
            llm_tokens=meter.create_counter(
                "llm.tokens",
                unit="{token}",
                description="Tokens billed by the chat model.",
            ),
            provider_retries=meter.create_counter(
                "provider.retries",
                unit="{retry}",
                description="Retried provider calls, including retries that succeeded.",
            ),
            provider_rate_limited=meter.create_counter(
                "provider.rate_limited",
                unit="{response}",
                description="429 responses, including ones a retry absorbed.",
            ),
            ingestion_tasks=meter.create_counter(
                "ingestion.tasks",
                unit="{task}",
                description="Ingestion task runs by outcome.",
            ),
            ingestion_chunks=meter.create_histogram(
                "ingestion.chunks",
                unit="{chunk}",
                description="Chunks stored per successfully ingested document.",
                explicit_bucket_boundaries_advisory=_CHUNK_BUCKETS,
            ),
            recovery_documents=meter.create_counter(
                "recovery.documents",
                unit="{document}",
                description="Stranded documents found by the sweep, by action.",
            ),
            recovery_files_removed=meter.create_counter(
                "recovery.files_removed",
                unit="{file}",
                description="Staged uploads deleted by the sweep.",
            ),
        )


_instruments = Instruments.from_meter(metrics.get_meter("app"))


# --- Chat -----------------------------------------------------------------


def record_chat_request(
    *,
    status: str,
    error_code: str | None,
    duration_seconds: float,
    retrieved_chunks: int | None = None,
    llm_duration_seconds: float | None = None,
    stored: bool = True,
) -> None:
    """Record one chat request, with the same fields as its analytics event.

    Args:
        status: `success`, `rejected` or `error`, as in the event.
        error_code: The event's `error_code`; None becomes `none`.
        duration_seconds: The event's `latency`.
        retrieved_chunks: Passages used; None when the request failed before
            retrieval finished.
        llm_duration_seconds: Model latency; pass it only when the model was
            called, exactly as the event's `llm_latency` is defined.
        stored: Whether the conversation history was written.
    """
    i = _instruments
    labels = {"status": status, "error_code": error_code or "none"}
    i.chat_requests.add(1, labels)
    i.chat_duration.record(duration_seconds, {"status": status})
    if retrieved_chunks is not None:
        i.chat_retrieved_chunks.record(retrieved_chunks)
    if llm_duration_seconds is not None:
        i.chat_llm_duration.record(llm_duration_seconds)
    if not stored:
        i.conversation_storage_failures.add(1)


def record_llm_tokens(*, model: str, input_tokens: int, output_tokens: int) -> None:
    _instruments.llm_tokens.add(input_tokens, {"model": model, "type": "input"})
    _instruments.llm_tokens.add(output_tokens, {"model": model, "type": "output"})


def record_provider_call(*, client: str, retries: int, rate_limited: int) -> None:
    """Record what one provider call cost in retries and 429s.

    Called once per call, success or failure, so throttling that retries
    absorbed is still visible.

    Args:
        client: `llm` or `embeddings`.
    """
    if retries:
        _instruments.provider_retries.add(retries, {"client": client})
    if rate_limited:
        _instruments.provider_rate_limited.add(rate_limited, {"client": client})


# --- Ingestion and recovery -----------------------------------------------


def record_ingestion(outcome: str, *, chunks: int | None = None) -> None:
    """Record one ingestion task run.

    Args:
        outcome: `ready`, `failed`, `retry` (a retry is coming) or `missing`
            (the document was deleted before the task ran).
        chunks: Chunks stored, for `ready` only.
    """
    _instruments.ingestion_tasks.add(1, {"outcome": outcome})
    if chunks is not None:
        _instruments.ingestion_chunks.record(chunks)


def record_sweep(*, requeued: int, abandoned: int, files_removed: int) -> None:
    i = _instruments
    i.recovery_documents.add(requeued, {"action": "requeued"})
    i.recovery_documents.add(abandoned, {"action": "abandoned"})
    i.recovery_files_removed.add(files_removed)


# --- Series created at zero ----------------------------------------------

INGESTION_OUTCOMES = ("ready", "failed", "retry", "missing")
PROVIDER_CLIENTS = ("llm", "embeddings")


def chat_outcomes() -> list[tuple[str, str]]:
    """Every (status, error_code) pair a chat request can be recorded with.

    Mirrors `RagService`: a `GuardrailViolation` is a rejection, any other
    error is an error with its `error_code` (`internal_error` when it is not
    an `AppError`), and an answer whose history was not stored is a success.
    """
    outcomes = {("success", "none"), ("success", "conversation_storage_error")}
    pending: list[type[AppError]] = [AppError]
    while pending:
        cls = pending.pop()
        pending.extend(cls.__subclasses__())
        status = "rejected" if issubclass(cls, GuardrailViolation) else "error"
        outcomes.add((status, cls.error_code))
    return sorted(outcomes)


def prime_api_series() -> None:
    """Create the API's counter series at 0; call once telemetry is installed."""
    i = _instruments
    for status, error_code in chat_outcomes():
        i.chat_requests.add(0, {"status": status, "error_code": error_code})
    i.conversation_storage_failures.add(0)
    _prime_provider(PROVIDER_CLIENTS)


def prime_worker_series() -> None:
    """Create the worker's counter series at 0; call once telemetry is installed."""
    i = _instruments
    for outcome in INGESTION_OUTCOMES:
        i.ingestion_tasks.add(0, {"outcome": outcome})
    record_sweep(requeued=0, abandoned=0, files_removed=0)
    _prime_provider(("embeddings",))


def _prime_provider(clients: Iterable[str]) -> None:
    for client in clients:
        _instruments.provider_retries.add(0, {"client": client})
        _instruments.provider_rate_limited.add(0, {"client": client})


# --- Running totals kept by components ------------------------------------


class _Totals:
    """The current source of one component's totals, switchable.

    The SDK keeps the first callback registered under a name and ignores
    later ones, so a second lifespan in the same process -- with a new
    publisher -- would go on exporting the first publisher's frozen totals.
    The callback therefore reads through this object, and a new source
    replaces the old one here. The new source counts from zero, so the old
    one's final totals are carried over: the exported counter stays
    monotonic instead of dropping, which Prometheus would read as a reset.
    Totals are carried per label set, because each is its own series: going
    kinesis -> none -> kinesis continues the kinesis series where it stopped.
    """

    def __init__(self, read: Callable[[], Mapping[str, int]], attributes: dict[str, str]) -> None:
        self._lock = threading.Lock()
        self._read = read
        self._attributes = attributes
        self._carried: dict[frozenset[tuple[str, str]], dict[str, int]] = {}

    def switch(self, read: Callable[[], Mapping[str, int]], attributes: dict[str, str]) -> None:
        with self._lock:
            carried = self._carried.setdefault(frozenset(self._attributes.items()), {})
            for field, value in self._read().items():
                carried[field] = carried.get(field, 0) + value
            self._read = read
            self._attributes = attributes

    def observe(self, field: str) -> Observation:
        with self._lock:
            carried = self._carried.get(frozenset(self._attributes.items()), {})
            return Observation(carried.get(field, 0) + self._read()[field], self._attributes)


# One registration per meter and prefix, ever. Weakly keyed by the meter, so a
# discarded test meter's entry cannot be found again by a new meter that
# happens to reuse its id.
_observed: "weakref.WeakKeyDictionary[Meter, dict[str, _Totals]]" = weakref.WeakKeyDictionary()
_observed_lock = threading.Lock()


def observe_counters(
    prefix: str,
    read: Callable[[], Mapping[str, int]],
    *,
    labels: Mapping[str, str] | None = None,
    meter: Meter | None = None,
) -> None:
    """Export a component's own running totals as monotonic counters.

    `PublisherStats` and `ConsumerStats` already count everything; this reads
    them at each collection instead of counting a second time, so the two can
    never drift. Each field becomes `<prefix>.<field>`.

    Call it only for a component that exists: the series then exists exactly
    as long as the thing it measures. Calling it again for the same prefix --
    the API's next lifespan, with a new publisher -- switches the source
    (`_Totals`) instead of registering a callback the SDK would ignore.

    Args:
        prefix: Metric name prefix, e.g. `events.publisher`.
        read: Returns the current totals; must be cheap and must not raise.
        labels: Constant labels, e.g. which publisher implementation.
        meter: Override for tests.
    """
    target = meter or metrics.get_meter("app")
    attributes = dict(labels or {})
    with _observed_lock:
        registered = _observed.setdefault(target, {})
        existing = registered.get(prefix)
        if existing is not None:
            existing.switch(read, attributes)
            return
        totals = registered[prefix] = _Totals(read, attributes)

    for field in read():

        def callback(_options: CallbackOptions, field: str = field) -> Iterable[Observation]:
            return [totals.observe(field)]

        target.create_observable_counter(f"{prefix}.{field}", callbacks=[callback])
