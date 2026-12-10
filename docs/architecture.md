# How the application works

Diagrams of what the code does today. The plan it started from is in
[`specification.md`](specification.md); the rules behind each design choice are
in the `CLAUDE.md` file of the directory concerned.

1. [Components](#components)
2. [Uploading a document](#uploading-a-document)
3. [Document status](#document-status)
4. [Asking a question](#asking-a-question)
5. [Analytics events](#analytics-events)
6. [Observability](#observability)
7. [From commit to image](#from-commit-to-image)

## Components

Every box is a process or a container; `make up-all` starts them all. The API
and the worker share the uploads volume, the consumer and the API the events
volume. Terraform runs once at startup to create the stream in LocalStack.

```mermaid
flowchart LR
    browser["Browser<br/>React page"] -->|HTTP| api["API<br/>FastAPI"]

    api -->|"queue task"| redis[("Redis<br/>task queue")]
    redis --> worker["Worker<br/>Celery"]
    beat["Beat<br/>recovery sweep"] -->|"re-queue stuck"| redis

    api -->|"stage file"| uploads[/"uploads volume"/]
    uploads --> worker

    api -->|"search, history"| pg[("PostgreSQL<br/>+ pgvector")]
    worker -->|"chunks, status"| pg

    api -->|"embed, generate"| openai["OpenAI API<br/>or offline fake"]
    worker -->|"embed chunks"| openai

    api -->|"chat events"| kinesis[["Kinesis stream<br/>LocalStack"]]
    terraform["Terraform<br/>one-shot"] -->|"creates"| kinesis
    kinesis --> consumer["Consumer"]
    consumer -->|"Parquet"| events[/"events volume"/]
    events -.->|"analytics summary"| api
```

## Uploading a document

The request only accepts the work; the worker does it. Nothing slow happens
inside the HTTP request, and no database transaction is open while a provider
is called.

```mermaid
sequenceDiagram
    autonumber
    actor U as Browser
    participant API as API
    participant FS as uploads volume
    participant DB as PostgreSQL
    participant Q as Redis
    participant W as Worker
    participant AI as Embedding provider

    U->>API: POST /api/v1/documents/upload
    API->>API: check type, enforce size limit while reading
    API->>DB: insert document (PENDING)
    API->>FS: stage the bytes
    API->>DB: commit
    API->>Q: queue ingest_document
    alt queueing failed
        API->>DB: delete the document
        API->>FS: delete the staged file
        API-->>U: 503
    else queued
        API-->>U: 202 + status URL
    end

    Q->>W: ingest_document(id, path)
    W->>FS: read the staged file
    W->>DB: claim: PROCESSING, commit
    W->>W: extract text (PDF, TXT, or CSV through Polars), chunk
    W->>AI: embed chunks (retries, no transaction open)
    W->>DB: delete old chunks, insert new ones, READY, commit
    W->>FS: delete the staged file

    loop while any document is PENDING or PROCESSING
        U->>API: GET /api/v1/documents?limit=100
        API-->>U: documents with their status
    end
```

The page polls the document list. API clients can poll the single document
instead, at the status URL the `202` returns (`GET /api/v1/documents/{id}`).

The task is safe to run twice: it replaces the document's chunks rather than
appending, because the broker may deliver it again.

## Document status

Every state is reachable and written by one place in the code.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> PENDING: upload accepted
    PENDING --> PROCESSING: worker claims it
    PROCESSING --> PROCESSING: transient error, retried
    PROCESSING --> READY: chunks stored
    PROCESSING --> FAILED: final error
    PROCESSING --> PENDING: stuck, sweep re-queues
    PENDING --> FAILED: sweep gives up
    READY --> [*]
    FAILED --> [*]
```

Transient errors are rate limits, timeouts and database disconnects; anything
else, or retries running out, is final, with the reason stored on the document.
The recovery sweep (Celery Beat) handles work the queue lost: a document left
in `PENDING` or `PROCESSING` too long is put back in the queue, a bounded number
of times, after which it, or one whose staged file is gone, becomes `FAILED`.
"Too long" is measured from the last status change, and is longer than the task
time limit, so a slow document is never mistaken for a lost one.

## Asking a question

The model is called only when retrieval found something worth grounding an
answer in, and the database transaction is committed before the call.
Every request that reaches the service hands exactly one event to the
publisher, failures included. A body that fails schema validation (a missing
or mistyped field) is refused with `422` by FastAPI before that, without an
event.

```mermaid
sequenceDiagram
    autonumber
    actor U as Browser
    participant API as API (RagService)
    participant AI as OpenAI
    participant DB as PostgreSQL
    participant P as Event publisher
    participant K as Kinesis

    U->>API: POST /api/v1/chat {question}
    API->>API: input guardrails: length, prompt-injection patterns
    break question rejected
        API->>P: event: rejected
        API-->>U: 422
    end
    API->>AI: embed the question
    API->>DB: vector search, top-k by cosine distance (HNSW)
    API->>DB: commit the read transaction
    API->>API: context guardrails: similarity threshold, context size
    alt nothing above the threshold
        API->>API: answer "not enough information", no model call
    else relevant passages found
        API->>API: build the prompt, passages marked as untrusted data
        API->>AI: generate (semaphore, retries with backoff)
        API->>API: output guardrails: JSON schema, citations must name supplied passages
    end
    API->>DB: store question and answer, commit
    API->>P: event: success (retrieved chunks, tokens, latency)
    API-->>U: answer + sources
    Note over P,K: publish() only appends to a bounded buffer and never waits
    P-)K: PutRecords batch, from a background task
```

A failed model call is reported as `502`, `504` or `429`; the request writes
nothing to the database, and its event carries an error code, never the
message. If only storing the exchange fails, the answer is still returned and
its event says so (`conversation_storage_error`).

## Analytics events

Events carry ids, counts, timings and model names, never the question or the
answer.

```mermaid
flowchart LR
    api["<b>API</b><br/>publish(event): append<br/>to a bounded buffer<br/>background sender:<br/>PutRecords batches,<br/>retry refused records only"]
    stream[["<b>Kinesis stream</b><br/>rag-application-events"]]
    consumer["<b>Consumer</b><br/>GetRecords per shard<br/>validate, skip poison records<br/>drop duplicates by event_id<br/>write Parquet, temp then rename<br/>checkpoint after the write"]
    files[/"<b>events volume</b><br/>date=YYYY-MM-DD/"/]
    summary["<b>GET /api/v1/analytics/summary</b><br/>list the window's dates<br/>Polars lazy scan<br/>rates, p95 latency, tokens,<br/>retries, 429s, by model"]

    api --> stream --> consumer --> files --> summary
```

Publishing is best effort, so that it can never slow down or fail a request:
an event is lost, and counted as dropped, when the buffer is full, when its
batch runs out of attempts, or when the process stops before it is sent.
From the stream onwards delivery is at least once: the consumer checkpoints
only after the Parquet write, and the `event_id` check keeps a record read
twice from being stored twice.

If the events directory does not exist, the summary is empty and a warning is
logged; a directory or file that exists but cannot be read is a `503`.

## Observability

Every process exports traces and metrics over OTLP when `OTEL_ENABLED=true`.
Spans and metric labels hold ids, counts, model names and error codes only;
every span passes through a sanitizing exporter before it leaves.

```mermaid
flowchart LR
    api["API"] --> collector
    worker["Worker"] --> collector
    beat["Beat"] --> collector
    consumer["Consumer"] --> collector

    collector["OpenTelemetry Collector"] -->|"traces"| tempo[("Tempo")]
    collector -->|"metrics endpoint"| prometheus[("Prometheus")]
    tempo --> grafana["Grafana<br/>dashboard built from code"]
    prometheus --> grafana
```

Telemetry is never a dependency: no process waits for the Collector, and the
exporters drop data when it is down.

## From commit to image

```mermaid
flowchart LR
    commit["git commit"] --> hook["pre-commit hook<br/>lint, types, boundaries,<br/>tests on real services,<br/>frontend and Terraform checks"]
    hook --> pr["pull request"]

    pr --> checks["checks<br/>ruff, mypy, import-linter,<br/>Terraform, frontend"]
    pr --> tests["tests<br/>make up with Terraform,<br/>integration tests, migrations,<br/>smoke test of the image"]
    pr --> e2e["e2e<br/>Playwright: mocked API,<br/>then a throwaway full stack"]

    checks --> image
    tests --> image
    e2e --> image
    image["image<br/>build, Trivy scan"] -->|"main or v* tag"| ghcr[("GHCR")]
```

By convention `main` changes only through a pull request with all four jobs
green. The `pre-push` hook refuses a direct push locally; on the server, a
GitHub ruleset can enforce it only once the repository is public, since the
free plan does not apply rulesets to private repositories.
