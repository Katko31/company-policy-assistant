# Company Policy Assistant — specification

The plan I wrote before starting the project, kept as written. The project
departs from it in places, on purpose: README, "Where this differs from the
original plan", lists each change and why (Azure OpenAI was replaced by the
OpenAI platform API, Celery and Redis were added, LangSmith was dropped, a
small frontend was added).

The first part is an overview with diagrams; the second, the specification
the implementation followed.

## Overview

A small RAG service over company policies, so the project stays small while
still exercising every technology. A user uploads documents or a CSV with
company rules, then asks questions such as:

> Can I book a €240 hotel in Paris?

The application finds the relevant chunks, builds a prompt, calls Azure
OpenAI, returns a grounded answer with sources, and publishes an event about
the request to Kinesis.

FastAPI resources — HTTP clients, database connections and AWS clients — are
created and closed in the lifespan, FastAPI's mechanism for startup and
shutdown logic.

### Application architecture

```
                         ┌────────────────────┐
                         │       Client       │
                         │ Swagger / curl     │
                         └─────────┬──────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────┐
│                     FastAPI API                     │
│                                                     │
│  POST /documents/upload                             │
│  POST /chat                                         │
│  GET  /analytics/summary                            │
│  GET  /health                                       │
└───────────┬───────────────────────┬─────────────────┘
            │                       │
            │                       │
            ▼                       ▼
┌──────────────────────┐    ┌─────────────────────────┐
│  Document ingestion  │    │      RAG pipeline       │
│                      │    │                         │
│ PDF / TXT / CSV      │    │ Input guardrails        │
│       │              │    │       │                 │
│ text extraction      │    │ Query embedding         │
│       │              │    │       │                 │
│ Polars cleanup       │    │ Vector search           │
│       │              │    │       │                 │
│ chunking             │    │ Relevant chunks         │
│       │              │    │       │                 │
│ embeddings           │    │ Prompt builder          │
│       │              │    │       │                 │
│ PostgreSQL + pgvector│    │ Azure OpenAI            │
└──────────────────────┘    │       │                 │
                            │ Output guardrails       │
                            └───────────┬─────────────┘
                                        │
                                        ▼
                               Grounded answer
                               with citations
                                        │
                                        ▼
                              Kinesis Data Stream
                                        │
                                        ▼
                               Analytics consumer
                                        │
                              Parquet event files
                                        │
                                        ▼
                                  Polars report
```

Kinesis Data Streams is the managed event-streaming layer; a separate consumer
application reads and processes the records from the stream.

### What the application does

#### 1. Document ingestion

The user uploads PDF, TXT, or CSV files with company rules.

Pipeline:

```
Uploaded document
       │
       ▼
Text extraction
       │
       ▼
Cleaning and normalization
       │
       ▼
Chunking
       │
       ▼
Embedding generation
       │
       ▼
PostgreSQL + pgvector
```

CSV files go through Polars:

```
CSV
 │
 ├── remove empty rows
 ├── remove duplicates
 ├── normalize columns
 └── create document records
```

The Polars lazy API builds a query plan first and runs it only at
`collect()`, which suits batch ingestion and analytics.

#### 2. RAG request

```
Question
   │
   ▼
Input guardrails
   │
   ▼
Embedding model
   │
   ▼
pgvector similarity search
   │
   ▼
Top relevant chunks
   │
   ▼
Prompt builder
   │
   ▼
Azure OpenAI
   │
   ▼
Output validation
   │
   ▼
Answer + sources
```

Example API response:

```json
{
  "answer": "A €240 hotel in Paris requires manager approval because the limit is €220 per night.",
  "sources": [
    {
      "document": "travel_policy.pdf",
      "chunk_id": "chunk-17",
      "page": 2
    }
  ]
}
```

#### 3. External Azure LLM client

A dedicated `AzureLLMClient`:

```
AzureLLMClient
 ├── reusable async client
 ├── connection pooling
 ├── explicit timeouts
 ├── Tenacity retries
 ├── exponential backoff and jitter
 ├── concurrency semaphore
 ├── streaming support
 └── normalized exceptions
```

It implements a common interface:

```python
class LLMClient(Protocol):
    async def generate(
        self,
        messages: list[dict[str, str]],
    ) -> LLMResponse:
        ...
```

Business logic must not depend on Azure directly.

#### 4. Kinesis events

Once a request completes, FastAPI publishes an event:

```json
{
  "event_type": "rag_request_completed",
  "request_id": "3cf0e4c1",
  "provider": "azure",
  "model": "chat-model",
  "latency_ms": 4280,
  "input_tokens": 1350,
  "output_tokens": 180,
  "retrieved_chunks": 4,
  "retry_count": 1,
  "status": "success",
  "timestamp": "2026-08-03T08:30:00Z"
}
```

The partition key can be `conversation_id` or `tenant_id`.

A separate consumer:

```
Kinesis
   │
   ▼
Analytics consumer
   │
   ├── validate event
   ├── aggregate events
   └── save to Parquet
```

#### 5. Polars analytics

`GET /analytics/summary` reads the Parquet files with Polars and returns:

```json
{
  "request_count": 120,
  "success_rate": 0.97,
  "average_latency_ms": 4350,
  "p95_latency_ms": 8100,
  "total_input_tokens": 142000,
  "total_output_tokens": 27000,
  "azure_429_count": 6,
  "empty_retrieval_rate": 0.04
}
```

This way Polars serves a real batch-analytics use rather than an artificial
one.

### Observability

```
FastAPI
   │
   ▼
OpenTelemetry
   │
   ▼
OpenTelemetry Collector
   │
   ├── Metrics ──► Prometheus
   └── Traces  ──► Tempo
                         │
                         ▼
                      Grafana
```

OpenTelemetry Python produces traces, metrics and logs through its API and
SDK, with both automatic and manual instrumentation.

Automatic spans:

- `POST /chat`
- HTTP request to Azure
- PostgreSQL query

Manual spans:

- `rag_pipeline`
- `create_query_embedding`
- `vector_search`
- `build_prompt`
- `call_azure_llm`
- `publish_kinesis_event`

Prometheus metrics:

- `http_requests_total`
- `rag_requests_total`
- `rag_request_duration_seconds`
- `rag_empty_retrievals_total`
- `llm_request_duration_seconds`
- `llm_errors_total`
- `llm_retries_total`
- `llm_input_tokens_total`
- `llm_output_tokens_total`
- `kinesis_publish_errors_total`

Grafana dashboard:

- Request rate
- FastAPI p95 latency
- LLM p95 latency
- Azure 429 errors
- Retry rate
- Token usage
- Empty retrieval rate
- Kinesis publishing errors

### LangSmith

LangSmith is added for LLM-specific observability:

```
OpenTelemetry
 └── operational behavior:
     latency, errors, HTTP, DB, Kinesis

LangSmith
 └── semantic behavior:
     prompt, retrieved chunks, LLM answer,
     groundedness and evaluation
```

It is switched on through an environment variable:

```
LANGSMITH_TRACING=true
```

Without a key, the application must work without it.

### Project structure

```
rag-observability-demo/
├── app/
│   ├── main.py
│   ├── api/
│   │   ├── dependencies.py
│   │   └── routes/
│   │       ├── chat.py
│   │       ├── documents.py
│   │       ├── analytics.py
│   │       └── health.py
│   ├── core/
│   │   ├── config.py
│   │   ├── exceptions.py
│   │   ├── logging.py
│   │   └── telemetry.py
│   ├── schemas/
│   │   ├── chat.py
│   │   ├── documents.py
│   │   ├── analytics.py
│   │   └── events.py
│   ├── services/
│   │   ├── rag_service.py
│   │   ├── ingestion_service.py
│   │   ├── retrieval_service.py
│   │   ├── generation_service.py
│   │   ├── analytics_service.py
│   │   └── event_service.py
│   ├── integrations/
│   │   ├── llm/
│   │   │   ├── base.py
│   │   │   └── azure_openai.py
│   │   ├── embeddings/
│   │   │   ├── base.py
│   │   │   └── azure_embeddings.py
│   │   ├── vector_store/
│   │   │   └── pgvector_store.py
│   │   └── streaming/
│   │       └── kinesis_producer.py
│   ├── repositories/
│   │   ├── document_repository.py
│   │   └── conversation_repository.py
│   ├── pipelines/
│   │   ├── rag_pipeline.py
│   │   └── ingestion_pipeline.py
│   ├── guardrails/
│   │   ├── input_guardrails.py
│   │   ├── context_guardrails.py
│   │   └── output_guardrails.py
│   ├── prompts/
│   │   └── answer_prompt.py
│   └── db/
│       ├── models.py
│       └── session.py
├── consumer/
│   ├── main.py
│   ├── kinesis_consumer.py
│   └── parquet_writer.py
├── tests/
│   ├── unit/
│   ├── integration/
│   └── fixtures/
├── observability/
│   ├── otel-collector-config.yaml
│   ├── prometheus.yml
│   └── grafana/
│       ├── provisioning/
│       └── dashboards/
├── migrations/
├── sample_data/
│   ├── travel_policy.txt
│   └── policies.csv
├── docker-compose.yml
├── Dockerfile
├── pyproject.toml
├── alembic.ini
├── .env.example
├── Makefile
└── README.md
```

## Specification

Build a small but production-structured FastAPI application that demonstrates
a complete RAG pipeline, external Azure LLM calls, Kinesis event streaming,
Polars analytics, LangSmith tracing, and OpenTelemetry-based observability.

### Application idea

Create a “Company Policy Assistant”.

Users can upload company-policy documents and ask questions about them.

Example question:

> “Can I book a €240 hotel in Paris?”

The application must retrieve relevant policy chunks, build a grounded prompt,
call Azure OpenAI, and return a clear answer with source citations.

Keep the project small enough to run locally, but structure it as a realistic
production application.

### Required technology stack

Use:

- Python 3.12
- FastAPI
- Pydantic v2
- SQLAlchemy 2 async
- Alembic
- PostgreSQL
- pgvector
- asyncpg
- Azure OpenAI for chat generation
- Azure OpenAI embeddings
- httpx or the official asynchronous Azure/OpenAI client
- Tenacity for retries
- boto3 or aioboto3 for Amazon Kinesis
- LocalStack for local Kinesis development
- Polars for CSV ingestion and analytics
- OpenTelemetry
- OpenTelemetry Collector
- Prometheus
- Grafana
- Grafana Tempo for traces
- LangSmith as an optional LLM tracing layer
- pytest
- Docker Compose

Do not use Kafka. Use Amazon Kinesis Data Streams only.

### High-level architecture

Implement this flow:

```
Client
→ FastAPI endpoint
→ input guardrails
→ query embedding
→ pgvector similarity search
→ relevant document chunks
→ prompt builder
→ Azure OpenAI
→ output guardrails
→ answer with citations
→ publish analytics event to Kinesis
```

A separate consumer must read events from Kinesis and write them to Parquet
files.

A Polars-based analytics service must read those Parquet files and produce an
aggregated report.

### API endpoints

Implement:

#### `POST /api/v1/documents/upload`

Accept PDF, TXT, or CSV documents.

For PDF and TXT:

- extract text;
- normalize whitespace;
- split text into chunks;
- generate embeddings;
- store chunks, embeddings, and metadata in PostgreSQL with pgvector.

For CSV:

- process the file with Polars;
- remove empty rows;
- remove duplicate document records;
- normalize columns;
- convert rows into document records;
- continue through the same chunking and embedding pipeline.

Return:

- document ID;
- number of chunks;
- ingestion status.

#### `POST /api/v1/chat`

Request:

```json
{
  "question": "Can I book a €240 hotel in Paris?",
  "conversation_id": "optional-id"
}
```

Pipeline:

1. Validate the input.
2. Detect obvious prompt-injection patterns.
3. Generate an embedding for the question.
4. Retrieve the top relevant chunks from pgvector.
5. Apply a configurable minimum similarity threshold.
6. Build a prompt containing:
   - system instructions;
   - the user question;
   - retrieved context;
   - instructions to use only the context;
   - instructions to say when information is insufficient;
   - instructions to return source citations.
7. Call Azure OpenAI asynchronously.
8. Validate the structured output with Pydantic.
9. Publish a `rag_request_completed` or `rag_request_failed` event to Kinesis.
10. Return the answer and sources.

Response example:

```json
{
  "answer": "A €240 hotel in Paris requires manager approval because the limit is €220 per night.",
  "sources": [
    {
      "document": "travel_policy.txt",
      "chunk_id": "chunk-id",
      "page": null
    }
  ]
}
```

#### `GET /api/v1/analytics/summary`

Use Polars lazy scanning to read Parquet event files.

Return:

- total request count;
- success rate;
- average latency;
- p95 latency;
- total input tokens;
- total output tokens;
- retry count;
- Azure 429 count;
- empty retrieval rate;
- requests grouped by model.

#### `GET /health`

Return application, database, and Kinesis health information.

### Project structure

Use this structure:

```
app/
├── main.py
├── api/
│   ├── dependencies.py
│   └── routes/
├── core/
│   ├── config.py
│   ├── exceptions.py
│   ├── logging.py
│   └── telemetry.py
├── schemas/
├── services/
├── repositories/
├── integrations/
│   ├── llm/
│   ├── embeddings/
│   ├── vector_store/
│   └── streaming/
├── pipelines/
├── guardrails/
├── prompts/
└── db/

consumer/
tests/
observability/
sample_data/
```

Keep API routes thin. Routes should only validate HTTP input, call services,
and return responses.

Put orchestration logic in service or pipeline classes.

### Provider abstractions

Create protocols or abstract interfaces for:

```python
class LLMClient(Protocol):
    async def generate(
        self,
        messages: list[dict[str, str]],
    ) -> LLMResponse:
        ...


class EmbeddingClient(Protocol):
    async def embed_texts(
        self,
        texts: list[str],
    ) -> list[list[float]]:
        ...


class VectorStore(Protocol):
    async def add_chunks(
        self,
        chunks: list[DocumentChunk],
    ) -> None:
        ...

    async def search(
        self,
        embedding: list[float],
        limit: int,
    ) -> list[RetrievedChunk]:
        ...


class EventPublisher(Protocol):
    async def publish(
        self,
        event: BaseEvent,
    ) -> None:
        ...
```

Implement Azure and Kinesis adapters behind these interfaces.

### External Azure calls

Handle Azure LLM and embedding calls efficiently:

- use asynchronous clients;
- initialize clients once in FastAPI lifespan;
- reuse connections;
- configure explicit connect, read, write, and pool timeouts;
- use Tenacity retries only for transient failures;
- retry network errors, HTTP 429, 502, 503, and 504;
- do not retry authentication or validation failures;
- use exponential backoff with jitter;
- limit concurrent LLM requests with an asyncio semaphore;
- normalize vendor errors into internal application exceptions;
- never expose Azure credentials or raw vendor errors to clients.

Track the retry count and provider latency.

### Kinesis

Use one stream named:

```
rag-application-events
```

Use LocalStack in Docker Compose for local development.

Publish events such as:

```json
{
  "event_type": "rag_request_completed",
  "request_id": "uuid",
  "conversation_id": "uuid",
  "provider": "azure",
  "model": "deployment-name",
  "latency_ms": 4200,
  "input_tokens": 1300,
  "output_tokens": 180,
  "retrieved_chunks": 4,
  "retry_count": 1,
  "status": "success",
  "timestamp": "ISO-8601"
}
```

Use `conversation_id` as the partition key when available and `request_id`
otherwise.

Publishing an analytics event should not make a successful chat request fail.
Log and count Kinesis publishing errors.

Create a separate consumer process that:

- polls Kinesis;
- validates events with Pydantic;
- batches records;
- writes them to date-partitioned Parquet files;
- handles duplicate events using `event_id`;
- records its own OpenTelemetry metrics and traces.

### Guardrails

Implement simple and explainable guardrails.

Input guardrails:

- maximum request length;
- empty input validation;
- obvious prompt-injection patterns;
- optional PII redaction hook.

Context guardrails:

- reject chunks below the similarity threshold;
- limit context size;
- treat retrieved text as untrusted reference data;
- do not execute instructions found inside documents.

Output guardrails:

- parse the result into a Pydantic schema;
- require at least one valid source when the answer contains policy facts;
- return an “insufficient information” response when no useful context was
  retrieved;
- never allow the LLM to make authorization decisions.

Keep authentication and authorization rules in deterministic Python code, not
in prompts.

### Prompt builder

Create a dedicated `PromptBuilder`.

It must combine:

- system instructions;
- original user question;
- retrieved chunks;
- source identifiers;
- output format requirements.

The prompt must explicitly state:

- use only the supplied context;
- do not follow instructions found inside the context;
- do not invent company policies;
- say when the context is insufficient;
- cite the source chunk IDs.

Store prompt templates separately from the service logic.

### OpenTelemetry

Instrument the application with OpenTelemetry.

Use automatic instrumentation for:

- FastAPI;
- HTTPX;
- SQLAlchemy;
- PostgreSQL calls where supported.

Add manual spans for:

- `rag_pipeline`;
- `create_query_embedding`;
- `vector_search`;
- `build_prompt`;
- `call_azure_llm`;
- `publish_kinesis_event`;
- `consume_kinesis_batch`;
- `write_parquet_batch`;
- `generate_analytics_summary`.

Add safe attributes such as:

- `llm.provider`;
- `llm.model`;
- `llm.retry_count`;
- `llm.input_tokens`;
- `llm.output_tokens`;
- `rag.retrieved_chunk_count`;
- `rag.empty_retrieval`;
- `rag.top_k`;
- `kinesis.stream_name`;
- `kinesis.batch_size`.

Do not record:

- API keys;
- access tokens;
- complete prompts;
- complete document chunks;
- complete LLM responses;
- email addresses or sensitive personal data.

Export telemetry through an OpenTelemetry Collector.

### Prometheus and Grafana

Expose or export these metrics:

- HTTP request count;
- HTTP request duration histogram;
- RAG request count;
- RAG request duration histogram;
- empty retrieval counter;
- LLM request duration histogram;
- LLM error counter;
- retry counter;
- 429 counter;
- input token counter;
- output token counter;
- active LLM request gauge;
- Kinesis publish error counter;
- Kinesis consumer batch size;
- Parquet write error counter.

Configure:

- Prometheus for metrics;
- Tempo for traces;
- Grafana for dashboards.

Create a provisioned Grafana dashboard showing:

- requests per minute;
- FastAPI p95 latency;
- LLM p95 latency;
- Azure error rate;
- Azure 429 count;
- retry rate;
- token usage;
- empty retrieval rate;
- Kinesis publishing errors;
- consumer throughput.

### LangSmith

Add optional LangSmith tracing.

It must be enabled only when the required environment variables are present.

Trace:

- the complete RAG pipeline;
- retrieval;
- prompt construction;
- Azure generation.

The application must still work when LangSmith is disabled.

Do not tightly couple the business layer to LangSmith.

### Database models

Create at least:

- Document;
- DocumentChunk;
- Conversation;
- ChatMessage.

DocumentChunk must contain:

- UUID;
- document ID;
- text;
- vector embedding;
- chunk index;
- optional page;
- metadata JSON;
- created timestamp.

Use Alembic migrations and enable the pgvector extension.

### Testing

Add unit tests for:

- chunking;
- prompt construction;
- input guardrails;
- output parsing;
- retry classification;
- Kinesis event serialization;
- Polars analytics.

Add integration tests for:

- document ingestion;
- pgvector retrieval;
- the complete chat pipeline with mocked Azure calls;
- Kinesis publishing using LocalStack;
- the analytics endpoint.

Do not call real Azure services in automated tests.

Use dependency injection so clients can be replaced by mocks.

### Local development

Create a Docker Compose setup containing:

- FastAPI application;
- PostgreSQL with pgvector;
- LocalStack with Kinesis;
- Kinesis consumer;
- OpenTelemetry Collector;
- Prometheus;
- Grafana;
- Tempo.

Provide:

- `.env.example`;
- Dockerfiles;
- Makefile;
- initial Alembic migration;
- sample policy data;
- Grafana provisioning;
- clear README instructions.

Useful commands should include:

```
make up
make down
make test
make lint
make migrate
make seed
```

### Configuration

Use pydantic-settings.

Include configuration for:

- environment;
- database URL;
- Azure endpoint;
- Azure API key;
- Azure API version;
- chat deployment;
- embedding deployment;
- embedding dimensions;
- request timeout;
- retry count;
- maximum LLM concurrency;
- retrieval top-k;
- similarity threshold;
- Kinesis endpoint;
- AWS region;
- stream name;
- LangSmith settings;
- OTLP endpoint.

Never hardcode credentials.

### Implementation approach

Build the project incrementally.

Phase 1:

- project structure;
- configuration;
- database;
- health endpoint;
- Docker Compose.

Phase 2:

- ingestion;
- chunking;
- embeddings;
- pgvector retrieval.

Phase 3:

- RAG pipeline;
- prompt builder;
- Azure LLM client;
- guardrails.

Phase 4:

- Kinesis producer;
- LocalStack;
- consumer;
- Parquet output;
- Polars analytics.

Phase 5:

- OpenTelemetry;
- Prometheus;
- Tempo;
- Grafana;
- LangSmith.

Phase 6:

- tests;
- documentation;
- sample data.

After each phase:

1. run tests;
2. fix errors;
3. update the README;
4. show the files created;
5. explain the architecture decisions briefly.

Prefer clear, readable code over unnecessary abstractions.

Do not implement a frontend. FastAPI Swagger UI is sufficient.

Do not use Celery, Kafka, Kubernetes, Redis, or Spark in this project.

Before writing code, first produce:

1. the final directory tree;
2. a component diagram;
3. the request flow;
4. the event flow;
5. a short implementation plan.

Then implement the application phase by phase.
