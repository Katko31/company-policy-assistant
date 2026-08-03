# Company Policy Assistant

A small but production-structured RAG service over company policies. Users
upload policy documents (PDF / TXT / CSV) and ask questions such as *"Can I book
a €240 hotel in Paris?"*. The service retrieves the relevant passages, builds a
grounded prompt, calls an LLM, and returns an answer with source citations,
publishing an analytics event along the way.

The purpose of the project is to work through the technologies involved —
FastAPI, pgvector, Kinesis, Polars, OpenTelemetry — so the application stays
small and runs locally, while following real production practices.

## Status: step 2 of 8 — database

| Step | Content | Status |
|----|-----------|--------|
| 1 | Skeleton, configuration, logging, `/health`, secret protection | done |
| 2 | PostgreSQL + pgvector, models, Alembic, Docker Compose | done |
| 3 | Document upload, chunking, embeddings, vector search | — |
| 4 | RAG pipeline, guardrails, prompt builder, LLM client | — |
| 5 | Kinesis, LocalStack, consumer, Parquet | — |
| 6 | Polars analytics | — |
| 7 | OpenTelemetry, Prometheus, Tempo, Grafana, LangSmith | — |
| 8 | Integration tests, documentation | — |

## Quick start

```bash
make install     # create .venv and install dependencies
make env         # create .env from the template
make up          # start PostgreSQL and wait until it is healthy
make migrate     # create the schema
make dev         # run the server
```

Then:

- http://127.0.0.1:8000/health — health check, including the database
- http://127.0.0.1:8000/docs — Swagger UI

Quality checks:

```bash
make check       # style + types + tests
make help        # all available commands
```

Integration tests skip themselves when no database is reachable, so `make test`
works without Docker running.

## Database

PostgreSQL runs in Docker from the `pgvector/pgvector:pg17` image, which ships
the extension precompiled. The schema is managed by Alembic; the initial
migration enables the `vector` extension, creates four tables, and builds an
HNSW index over the embeddings using `vector_cosine_ops`.

HNSW rather than IVFFlat because IVFFlat needs representative data present
before it can build meaningful lists, whereas the schema is created before any
document exists. Cosine distance because both embedding providers return
normalised vectors — an index built for another metric would simply be ignored
by the planner, leaving retrieval correct but slow.

Useful commands:

```bash
make psql        # psql shell against the local database
make migration m="add something"   # generate a migration from model changes
make migrate-down                  # roll back the last migration
make reset-db                      # drop the volume and rebuild from scratch
```

The connection URL is never written to `alembic.ini`: that file is committed,
so a password there would end up in git history. `migrations/env.py` builds the
URL at runtime from the application settings.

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
