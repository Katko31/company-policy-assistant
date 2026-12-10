# Company Policy Assistant

A small but production-structured RAG service over company policies. Users
upload policy documents (PDF / TXT / CSV) and ask questions such as *"Can I book
a €240 hotel in Paris?"*. The service retrieves the relevant passages, builds a
grounded prompt, calls an LLM, and returns an answer with source citations,
publishing an analytics event along the way.

The purpose of the project is to work through the technologies involved —
FastAPI, pgvector, Kinesis, Polars, OpenTelemetry, TypeScript, Playwright — so
the application stays small and runs locally, while following real production
practices.

How it works, in diagrams — components, upload, document status, chat, events,
observability, CI: [`docs/architecture.md`](docs/architecture.md).

## Status: all 12 steps done

| Step | Content | Status |
|----|-----------|--------|
| 1 | Skeleton, configuration, logging, `/health`, secret protection | done |
| 2 | PostgreSQL + pgvector, models, Alembic, Docker Compose | done |
| 3 | Document upload, chunking, embeddings, vector search | done |
| 4 | RAG pipeline, guardrails, prompt builder, LLM client | done |
| 5 | Asynchronous ingestion (Celery + Redis) | done |
| 6 | Kinesis, LocalStack, consumer, Parquet | done |
| 7 | Polars analytics, `GET /api/v1/analytics/summary` | done |
| 8 | OpenTelemetry, Collector, Tempo, Prometheus, Grafana | done |
| 9 | Integration tests, documentation | done |
| 10 | CI/CD: GitHub Actions, image scan, GHCR | done |
| 11 | Web interface (TypeScript, React), Playwright tests in CI | done |
| 12 | Terraform: the event stream as code, applied to LocalStack, checked in CI | done |

## Quick start

```bash
make install     # create .venv, install dependencies, activate git hooks
make env         # create .env from the template
make up          # start PostgreSQL, Redis and LocalStack; Terraform creates the stream
make migrate     # create the schema
make dev         # run the server
make worker      # in a second terminal: process uploaded documents
make beat        # in a third: the scheduler for the recovery sweep
make consumer    # in a fourth: turn chat events into Parquet under data/events
make seed        # upload sample_data/ and wait until it is searchable
```

Each process has a job nothing else does:

| Process | Without it |
|---|---|
| `make dev` | no API |
| `make worker` | uploads are accepted but stay `pending` |
| `make beat` | work stranded by a broker restart or a killed worker is never recovered |
| `make consumer` | events wait in the stream (24 h retention) and analytics shows nothing new |

`make up-all` runs all of them in containers instead (and takes port 8000, so
stop it before `make dev`).

In the Compose `full` profile, the consumer and API share the `events` volume
at `/app/data/events`. Host processes use `EVENTS_DATA_PATH` from their environment.
New volumes inherit the application user's ownership from the image. If an
existing events volume reports `Permission denied` when creating a date directory,
repair its top-level ownership once with the rebuilt image:

```bash
docker compose --profile full run --rm --no-deps --user root --entrypoint chown consumer app:app /app/data/events
```

Every chat request publishes one analytics event to Kinesis when
`EVENT_PUBLISHER=kinesis` (the template's value; the code default `none`
discards them). Publishing is buffered and runs in the background: a slow or
unavailable stream never delays or fails an answer, it only makes `/health`
report `degraded`.

Then:

- http://127.0.0.1:8000/health — health check: database and event stream
- http://127.0.0.1:8000/docs — Swagger UI
- the web page: see [Web interface](#web-interface)

Quality checks:

```bash
make check       # style + types + layer boundaries + tests
make check-all   # the same, but integration and LocalStack tests must run
make help        # all available commands
```

See [Testing](#testing) for what each kind of test covers.

### Checks run automatically

`make install` activates a versioned git hook (`.githooks/pre-commit`) that runs
style, type, boundary and test checks before every commit and refuses the commit
on failure.

When the commit touches code, the hook **starts the infrastructure itself**
(`make up`: PostgreSQL, Redis, LocalStack, `terraform apply`), checks that
Terraform converged (`make tf-drift`), applies migrations and runs
`make check-all`, so integration and LocalStack tests cannot silently skip. The
invariants worth guarding — no transaction held across a model call, the HNSW
index existing, cascade deletes, events reaching Kinesis — only exist against
real services. Without Docker a code commit is refused.

Documentation-only commits skip the database entirely: needing Docker to fix a
typo is the kind of friction that gets a hook switched off.

Commits touching `frontend/` also run `make fe-check` and the browser tests
with a mocked API (`make e2e-ui`); they need Node and `make fe-install`, but
no database. The full-stack browser journey rebuilds the image, so it is left
to CI. Commits touching `infra/terraform/` also run `make tf-check`.

Bypass deliberately with `git commit --no-verify`. If hooks were never
activated, run `make hooks`.

### CI/CD (GitHub Actions)

The hook can be skipped; CI cannot. `.github/workflows/ci.yml` runs on every
pull request, every push to `main` and every `v*` tag, and calls the same make
targets as the hook:

| Job | What it runs |
|---|---|
| `checks` | `make lint` (ruff, actionlint), `make typecheck`, `make lint-imports`, `make tf-check` (Terraform fmt, validate, TFLint, Trivy config scan), `make fe-check` (ESLint, Prettier, TypeScript, generated API types up to date, build) |
| `tests` | `make up` (applies Terraform to LocalStack), `make tf-drift` (a second plan changes nothing), `make migrate`, `make check-all` (skips fail), `make check-migrations` (downgrade to base and back), `make smoke` (the built image answers `/health` with every component ok and serves the page) |
| `e2e` | `make e2e-ui` (18 browser tests, API mocked), `make e2e` (upload → indexing → cited answer on a throwaway stack); traces and the HTML report are kept as an artifact on failure |
| `image` | after the other three: builds the image, scans it with Trivy (fixable CRITICAL/HIGH fail), and on `main` or a tag publishes it to GHCR |

By convention `main` changes only through a pull request with all four jobs
green. A `pre-push` hook (`.githooks/pre-push`, activated by `make hooks`)
refuses a push to `main` locally; bypass deliberately with
`git push --no-verify`. On the server, a GitHub ruleset can enforce the same
only on a public repository: the free plan does not apply rulesets to private
ones.
CI holds no secrets: tests use `LLM_PROVIDER=fake`, and `.env` comes from
`.env.example`. Dependabot proposes weekly updates for actions, Python
packages, the Terraform AWS provider and the base image, and each one goes through the same pipeline.

Published tags: `sha-<commit>`, `main` and `latest` for `main`; `1.2.3` and
`1.2` for a `v1.2.3` tag. The package is private (its visibility is set apart
from the repository's), so pulling it needs a personal access token with `read:packages`:

```bash
echo "$TOKEN" | docker login ghcr.io -u <github-user> --password-stdin
docker pull ghcr.io/katko31/company-policy-assistant:latest
```

There is no deployment step: `/chat` has no authentication, so the image is
not meant to run anywhere public yet.

### Infrastructure as code (Terraform)

The Kinesis stream is declared in Terraform and applied to LocalStack; no AWS
account is involved. The application never creates the stream it writes to.

```
infra/terraform/
├── modules/event_stream/   the stream: name, shards, 24 h retention, KMS encryption
├── envs/local/             AWS provider pointed at LocalStack; provider lock file
├── run.sh                  init, then the given command (the Compose service's entry point)
└── .tflint.hcl
```

`make up` starts a one-shot `terraform` service once LocalStack is healthy;
it applies `envs/local` and exits, and the consumer waits for it to succeed.
Region and stream name come from the same `.env` values the application reads.
The service has no `env_file`: it only ever sees LocalStack's dummy
credentials, and every AWS service it uses has an endpoint override.

| Command | What it does |
|---|---|
| `make tf-check` | `tf-fmt`, `tf-validate`, `tf-lint` (TFLint), `tf-scan` (Trivy); no LocalStack needed |
| `make tf-plan` | what would change in LocalStack |
| `make tf-apply` | apply, asking first |
| `make tf-drift` | fail if LocalStack differs from the code |
| `make tf-format` | format the files |

Every tool runs from a pinned Docker image, so nothing needs installing.
State and provider plugins live on the `terraform-state` volume. LocalStack
keeps nothing between restarts while the state does, so after `make down` and
`make up` the state lists a stream that is gone: apply's refresh notices and
creates it again. If Docker restarts a crashed LocalStack on its own, nothing
reruns Terraform: `/health` reports `degraded` until `make up` or
`make tf-apply`.

## Web interface

A single page for the whole flow: upload a document, watch it go from
*Queued* to *Ready*, ask questions and read the answer with the passages it
cites. TypeScript, React and Vite, in `frontend/`.

- **From the image** (`make up-all`): http://127.0.0.1:8000/ — the API serves
  the built page itself, so there is one origin and no CORS.
- **While developing it**: `make fe-install` once, then `make dev`, `make
  worker` and `make fe-dev`, and open http://127.0.0.1:5173/. Vite reloads on
  every save and proxies the API to :8000.

Questions are answered **one at a time**: the chat keeps the history under a
conversation id, but neither retrieval nor the model sees earlier questions
yet, so ask in full (*"Can I book a €240 hotel in Paris?"*, not *"And in
Paris?"*).

The page talks to the API only through types generated from its OpenAPI
document (`make api-types`), and checks the shape of every response before
using it. A test fails when the API changes and the types were not
regenerated. Every error, from any layer, has one body —
`{"error": {"code", "message"}}` — declared on each route, so the page can
always show the service's own message and code. Everything the API returns is
rendered as text, and the page is served with a strict Content Security
Policy.

## Uploading documents

```bash
curl -X POST http://127.0.0.1:8000/api/v1/documents/upload \
  -F "file=@sample_data/travel_policy.txt"

curl -X POST http://127.0.0.1:8000/api/v1/documents/upload \
  -F "file=@sample_data/policies.csv"

curl http://127.0.0.1:8000/api/v1/documents
```

Uploading returns **202 Accepted**, not 201: the document exists but is not yet
searchable. Extraction and embedding happen in a Celery worker, because
embedding a large document takes long enough that holding an HTTP connection
open for it is the wrong shape — it ties up a request worker, and any proxy
timeout in between turns a working upload into an error.

```json
{
  "document_id": "167b4366-...",
  "status": "pending",
  "status_url": "/api/v1/documents/167b4366-..."
}
```

Poll that URL: the status moves `pending` → `processing` → `ready`, or `failed`
with a `failure_reason` explaining why.

Work is not lost if something breaks in between. If the queue refuses the task
the upload is rolled back and answered with `503`, rather than leaving a
document nobody will process. And a scheduled sweep (`make beat`, or
`make sweep` to run it once) re-queues documents stranded by a broker restart or
a killed worker, and deletes staged files that no longer belong to anything. A file whose type is unsupported is
rejected with 400 immediately rather than becoming a queued failure — the check
is instant and needs no worker.

PDF, TXT and CSV are accepted. PDFs are chunked per page so citations can point
at a page number; CSV rows become one chunk each, because a policy row is
already a self-contained statement that length-based splitting would only break
apart. CSV cleaning — dropping blank rows, removing duplicates, normalising
column names — runs through the Polars lazy API, so the steps are compiled into
one pass rather than materialising a frame per operation.

### Embeddings without a provider

With `LLM_PROVIDER=fake` embeddings are computed locally by a signed hashing
trick: tokens are hashed to vector coordinates, weighted sub-linearly and
normalised to unit length. This is not a stub returning noise — texts that share
vocabulary genuinely land close together, so vector search can be developed and
judged offline. It matches words rather than meaning, so synonyms are missed,
but ranking is real.

Because it measures lexical overlap, its scores are lower than a neural model's:
a good match lands around 0.2–0.4. `SIMILARITY_THRESHOLD` defaults to 0.15 to
suit that. For `text-embedding-3-large` use about 0.22 — measured, not guessed:
the right document scores 0.32–0.67 and an unrelated question at most 0.13, so
the intuitive 0.3 would hide real matches.

### Using OpenAI

Set three values in `.env`:

```bash
LLM_PROVIDER=openai
OPENAI_API_KEY=sk-...          # https://platform.openai.com/api-keys
SIMILARITY_THRESHOLD=0.22
```

Models default to `gpt-4o-mini` and `text-embedding-3-large` (truncated to 1536
dimensions). API usage is billed separately from a ChatGPT subscription; set a
monthly limit in the platform settings, since `/chat` has no authentication.
Then run `make check-provider`, which makes one embedding call and one tiny chat
call and reports the result without printing the key. Tests never use the real
provider, whatever `.env` says.

## Asking questions

```bash
curl -X POST http://127.0.0.1:8000/api/v1/chat \
  -H 'Content-Type: application/json' \
  -d '{"question": "Can I book a 240 EUR hotel in Paris?"}'
```

```json
{
  "answer": "Booking a hotel in Paris is limited to 220 EUR per night, and any booking above this limit requires manager approval obtained before the stay.",
  "sources": [{"document": "policies.csv", "chunk_id": "chunk-1", "page": null, "similarity": 0.5581}],
  "sufficient_context": true
}
```

A question the documents do not cover returns **200** with
`sufficient_context: false` and no sources. That is a correct outcome rather
than an error: the service established it cannot answer, which is exactly what
is wanted from a policy assistant. In that case the model is never called at
all — with no context there is nothing to ground an answer in.

### How the answer is kept honest

Three layers, and it matters which does what:

1. **Input guardrails** reject empty or oversized questions and obvious
   prompt-injection attempts, before any work is paid for.
2. **Context guardrails** drop passages below the similarity threshold, bound
   the context size, and treat retrieved text as untrusted data — a policy
   document containing "ignore your instructions" is quoted, never obeyed.
3. **Output guardrails** parse the reply, verify every citation resolves to a
   passage that was actually supplied, and refuse any answer that states a
   policy fact without one. A malformed or ungrounded reply becomes an honest
   "I don't know" rather than an error or an invention.

The prompt asks the model to behave; the guardrails are what enforce it. The
model is also never asked whether something is *permitted* — it reports the
rule and the approval it requires, and the decision stays with a human.

## Analytics

The consumer writes every chat event to date-partitioned Parquet
(`data/events/date=YYYY-MM-DD/`). The summary endpoint reads it with Polars:

```bash
curl http://127.0.0.1:8000/api/v1/analytics/summary                      # last 7 days
curl 'http://127.0.0.1:8000/api/v1/analytics/summary?from=2026-12-01&to=2026-12-09'
```

```json
{
  "window": {"from": "2026-12-03", "to": "2026-12-09"},
  "total_requests": 5,
  "by_status": {"success": 4, "rejected": 0, "error": 1},
  "requests_by_model": {"gpt-4o-mini": 5},
  "success_rate": 0.8,
  "rejection_rate": 0.0,
  "errors_by_code": {"llm_timeout": 1},
  "latency": {"avg_ms": 1840.5, "p95_ms": 2410},
  "llm_latency": {"avg_ms": 1520.0, "p95_ms": 2050},
  "tokens": {"input": 2720, "output": 160},
  "retries": {"total": 1, "requests_with_retries": 1},
  "rate_limits": {"total": 1, "requests_with_rate_limits": 1},
  "empty_retrieval_rate": 0.25
}
```

(Abridged; `/docs` shows every field.) Definitions worth knowing:

- `success_rate` is `success / (success + error)`. Guardrail rejections are the
  service working as intended, so they are reported separately as
  `rejection_rate`.
- `empty_retrieval_rate` is the share of successful requests where no passage
  cleared the similarity threshold, so the model was never called.
- p95 is the nearest-rank value: one that actually occurred.
- A rate whose denominator is zero is `null`, not `0`.
- No events yet is a valid answer: `200` with zero requests, also when the
  events directory does not exist (the service then logs a warning, since that
  is also what a reader on the wrong volume sees). A file or directory that
  exists but cannot be read is a `503`, never a quiet week of zeros.

Data lags the API by the consumer's flush interval (a few seconds).

## Observability

Every process (API, worker, beat, consumer) sends traces and metrics over OTLP
to an OpenTelemetry Collector. The Collector forwards traces to Tempo and
exposes metrics for Prometheus; Grafana shows both. The configuration lives in
`observability/`.

```bash
make up-obs                      # Collector, Tempo, Prometheus, Grafana
OTEL_ENABLED=true make dev       # likewise for worker, beat and consumer
```

Or run everything in containers, with telemetry already switched on:

```bash
make up-all                      # the `full` and `observability` profiles
make down                        # stop all of it; data volumes are kept
```

Containers export only with `OTEL_ENABLED=true`, which `make up-all` sets. The
`full` profile started on its own sends no telemetry, because it has no
Collector to send to.

| | URL |
|---|---|
| Grafana, dashboard *Policy Assistant* | http://localhost:3000 |
| Prometheus | http://localhost:9090 |
| Tempo API | http://localhost:3200 |

The ports are bound to 127.0.0.1 only, because Grafana runs without a login.

**Finding a trace.**
- On the *Chat latency* and *Model latency* panels, the dots are exemplars.
  Each one opens the trace of one request.
- Every log line written inside a span carries a `trace_id`. Paste it into
  Grafana → Explore → Tempo.
- A chat trace shows each stage of the request: input guardrails, query
  embedding, vector search, the commit that ends the read, the model call with
  one span per attempt, output guardrails, and the conversation write.
- An upload trace continues from the API into the Celery worker.

**What the dashboard shows.**
- Chat: success rate, conversation storage failures, latency, errors by code.
  Storage failures have their own panel: those requests still count as
  successes, so the success rate cannot show them.
- Tokens, retries and 429 responses, per client.
- The analytics event publisher and consumer.
- Ingestion outcomes and recovery sweeps.
- HTTP rate and latency by route.

A panel with no data shows *No data*, never zero: a stopped component must not
look like a quiet hour. The dashboard is generated by
`scripts/build_dashboard.py`. Run `make dashboard` after editing it; changes
made in the Grafana UI are lost on restart.

**What telemetry never contains.** Spans and metrics never carry question text,
prompts, retrieved passages, answers, file names or credentials. They carry
ids, counts, model names and error codes. Errors are recorded as their code,
never as the exception message. The library instrumentations for HTTP, SQL and
Celery do record text: query strings, exception messages, error descriptions
that quote a database row. Every span is therefore cleaned before it leaves the
process.

Telemetry is off by default (`OTEL_ENABLED=false`), and tests always run with it
off. When the Collector is down, telemetry is dropped and the requests go on
unaffected.

## Testing

```bash
make test           # everything; integration tests skip without Docker
make check-all      # integration and LocalStack tests must run (needs make up + make migrate)
make fe-check       # frontend lint, types, generated API types, build
make e2e-ui         # browser tests of the page, API mocked (make fe-browsers once)
make e2e            # browser journey on a throwaway full stack
```

| Kind | Runs against | Covers |
|---|---|---|
| Unit (`tests/unit`) | nothing external | chunking, extraction, prompt building, guardrails, output parsing, retry classification, event schema, Polars analytics, consumer logic, telemetry sanitising, Compose wiring |
| Integration (`tests/integration`) | real PostgreSQL + pgvector | ingestion end to end, HNSW index and ranking, recovery sweep, chat persistence and transaction windows, full chat through the real OpenAI adapters with the HTTP layer mocked |
| LocalStack (`@pytest.mark.localstack`) | real Kinesis API (LocalStack) | producer → stream → consumer → Parquet; `/chat` → stream → consumer → `/analytics/summary` |
| Browser, mocked (`frontend/e2e/ui`) | the built page in Chromium, every API call mocked | status polling, errors with their codes, malformed responses, upload, conversation id, markup rendered as text |
| Browser, full stack (`frontend/e2e/stack`) | the image in a throwaway Compose project | upload → worker → Ready → question → answer citing the uploaded file |

Rules the suite keeps:

- **Never the real provider.** Most tests use the fake clients; the provider
  tests run the production OpenAI adapters over `httpx.MockTransport`, so
  retries, 429 counting and error normalisation are exercised with no network.
- **Never the configured stream.** `EVENT_PUBLISHER=none` is forced for tests;
  LocalStack tests create a throwaway stream and delete it afterwards.
- **No silent skips.** Every skip prints its reason, the report header says
  which services are reachable, and `--require-db` / `--require-localstack`
  (used by `make check-all`) turn skips into failures.
- **The database belongs to the tests while they run.** Integration tests empty
  `documents` and `conversations` before each test and after the last one. Run
  `make seed` afterwards to get the sample documents back.
- **Browser tests never touch the development stack.** The mocked suite fails
  on any call it did not mock. `make e2e` starts its own Compose project —
  own database, queue, volumes and a Docker-chosen port, with
  `LLM_PROVIDER=fake` forced whatever `.env` says — and deletes it afterwards,
  so two runs can even overlap.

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

Python 3.12+, [uv](https://docs.astral.sh/uv/), Docker with Compose 2.24+,
and for the frontend Node 22.13+ (`frontend/.nvmrc`).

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

## Where this differs from the original plan

Before the first line of code I wrote my own specification for this project
([`docs/specification.md`](docs/specification.md)): the architecture, the
endpoints, the test list and the constraints. Some choices changed along the
way, on purpose:

| Specification | Here | Why |
|---|---|---|
| Azure OpenAI | OpenAI platform API (`gpt-4o-mini`, `text-embedding-3-large` at 1536) | Azure access was lost; the adapter sits behind the same protocol, so only `integrations/` changed |
| No Celery or Redis | Celery + Redis for ingestion | Embedding a large document does not belong inside an HTTP request, so I lifted my own restriction |
| LangSmith tracing | Not used | It would send full prompts and answers to a third party, which the telemetry rules forbid |
| Prometheus metrics endpoint | Metrics pushed over OTLP to the Collector | One telemetry pipeline for traces and metrics, from every process |
| "Do not implement a frontend; Swagger UI is sufficient" | A small React page with Playwright tests | Added to practise TypeScript and browser testing; Swagger stays at `/docs` |

`docs/history.md` records how each step was verified and the incidents behind
the project's rules.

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
infra/terraform/        the event stream as code, applied to LocalStack
frontend/               web page (TypeScript, React, Vite) and Playwright tests
observability/          Collector, Prometheus, Tempo and Grafana configuration
sample_data/            example policy documents
tests/                  unit and integration tests
```

The separation is strict: routes only accept an HTTP request and call a service,
and business logic knows nothing about OpenAI or AWS — only the protocols in
`integrations/*/base.py`. That is what lets the LLM provider be switched with a
single environment variable and lets tests substitute stubs without touching
application code.
