# Company Policy Assistant

A small but production-structured RAG service over company policies. Users
upload policy documents (PDF / TXT / CSV) and ask questions such as *"Can I book
a €240 hotel in Paris?"*. The service retrieves the relevant passages, builds a
grounded prompt, calls an LLM, and returns an answer with source citations,
publishing an analytics event along the way.

The purpose of the project is to work through the technologies involved —
FastAPI, pgvector, Kinesis, Polars, OpenTelemetry — so the application stays
small and runs locally, while following real production practices.

## Status: step 1 of 8 — skeleton

| Step | Content | Status |
|----|-----------|--------|
| 1 | Skeleton, configuration, logging, `/health`, secret protection | done |
| 2 | PostgreSQL + pgvector, models, Alembic, Docker Compose | — |
| 3 | Document upload, chunking, embeddings, vector search | — |
| 4 | RAG pipeline, guardrails, prompt builder, LLM client | — |
| 5 | Kinesis, LocalStack, consumer, Parquet | — |
| 6 | Polars analytics | — |
| 7 | OpenTelemetry, Prometheus, Tempo, Grafana, LangSmith | — |
| 8 | Integration tests, documentation | — |

## Quick start

```bash
make install     # create .venv and install dependencies
make env         # create .env from the template (optional in step 1)
make dev         # run the server
```

Then:

- http://127.0.0.1:8000/health — health check
- http://127.0.0.1:8000/docs — Swagger UI

Quality checks:

```bash
make check       # style + types + tests
```

## Requirements

Python 3.12+, [uv](https://docs.astral.sh/uv/), and Docker with Compose v2
(needed from step 2 onwards).

## Working with secrets

No key is stored in the repository or reaches Claude's context. Three
independent layers provide this:

1. **Git.** `.gitignore` was created before any other file, with `.env` on its
   first line. Only `.env.example`, holding placeholders, is committed.
2. **Claude.** `.claude/settings.json` sets `permissions.deny` on reading `.env`
   — both through `Read` and through shell commands (`cat`, `head`, `grep`,
   `strings`, and others). This is a tool-level restriction rather than a
   convention. `.env.example` is deliberately left readable so the template can
   be maintained.
3. **Code.** Every secret field in `app/core/config.py` is a `SecretStr`: logs,
   tracebacks, and printing the settings object all yield `**********`. The real
   value requires an explicit `.get_secret_value()`. External service errors are
   normalised in `app/core/exceptions.py`, so vendor error text never reaches
   the client.

> After changing `.claude/settings.json`, restart the Claude Code session —
> the rules are loaded at startup.

With `LLM_PROVIDER=fake` the application starts without a `.env` file at all:
every non-secret setting has a sensible default.

## Layout

```
app/
├── main.py             entry point, lifespan
├── api/                routes (thin) and dependencies
├── core/               configuration, logging, exceptions, telemetry
├── schemas/            Pydantic request and response models
├── services/           business logic
├── repositories/       data access
├── integrations/       external adapters (LLM, embeddings, vector store, stream)
├── pipelines/          ingestion and RAG orchestration
├── guardrails/         input, context and output checks
├── prompts/            prompt templates
└── db/                 SQLAlchemy models and sessions
consumer/               separate process reading events from Kinesis
observability/          Collector, Prometheus, Tempo and Grafana configuration
sample_data/            example policy documents
tests/                  unit and integration tests
```

The separation is strict: routes only accept an HTTP request and call a service,
and business logic knows nothing about Azure or AWS — only the protocols in
`integrations/*/base.py`. That is what lets the LLM provider be switched with a
single environment variable and lets tests substitute stubs without touching
application code.
