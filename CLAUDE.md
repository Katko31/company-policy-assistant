# CLAUDE.md

Guidance for Claude Code when working in this repository.

## Project

**Company Policy Assistant** — a small but production-structured RAG service.
Users upload policy documents (PDF / TXT / CSV) and ask questions such as
*"Can I book a €240 hotel in Paris?"*. The service retrieves policy chunks,
builds a grounded prompt, calls an LLM, returns an answer with citations, and
publishes an analytics event to Kinesis. A consumer writes events to Parquet; a
Polars service aggregates them. The path is instrumented with OpenTelemetry.

The goal is **learning the technologies**, not shipping a product: small and
locally runnable, structured with real production practices. Original
specification: `description.odt`; README's status table lists the steps.

## Where things stand

Steps 1–11 are done, each in its own session, leaving the app working and
verifiable, and each audited by Codex. Steps 1–11 are merged into
`origin/main` (step 11, frontend and Playwright, as PR #4). What was verified,
and the incidents behind the rules: `docs/history.md`.

- The step 8 audit's fourth-round fixes (propagation, exemplars) were never
  re-audited on their own.
- **In progress: step 12, Terraform against LocalStack, on `feat/terraform`.**
  No AWS account: every resource is applied to LocalStack only.
- **Then: citation footnotes, then the LangChain work, each in its own
  branch, not `main`.** The user leads the LangChain work;
  read `docs/interview/refactoring-plan.ru.md` (local only, git-excluded) first,
  and do not create the branch until asked.

- Integration tests wipe `documents`, `conversations` and staged uploads. Run
  `make seed` (with `make dev` and `make worker` up) before trying a question.
- A 403 from OpenAI means no access to the model; a 401 means the key.
  `make check-provider` says which. API billing is separate from ChatGPT.

## Where the detailed rules live

Nested `CLAUDE.md` files load when you work in their directory. **Before
changing code in an area, make sure its file is loaded** (read it if not).

| Area | File |
|---|---|
| Schema, sessions, transactions | `app/db/CLAUDE.md` |
| Ingestion, recovery sweep, chat events, analytics | `app/services/CLAUDE.md` |
| OpenAI clients, retries, 429s, event producer | `app/integrations/CLAUDE.md` |
| RAG, guardrails, prompts, retrieval threshold | `app/pipelines/CLAUDE.md` |
| Settings, startup checks, logging, telemetry, metrics, Grafana | `app/core/CLAUDE.md` |
| Kinesis consumer, Parquet | `consumer/CLAUDE.md` |
| Skips, isolation, fixtures | `tests/CLAUDE.md` |
| Frontend, generated API types, Playwright, `make e2e` | `frontend/CLAUDE.md` |
| Terraform, LocalStack resources, `make tf-*` | `infra/CLAUDE.md` |

## Conventions

- **All code, comments, docstrings, logs, commit messages and docs are in
  English.** Only the chat with the user is in Russian. `RUF001-003` enforce
  it — a Cyrillic look-alike in code is a bug.
- Python 3.12, fully typed; `mypy --strict` must pass. ruff, line length 100.
- Routes stay thin: validate input, call a service, return a response.
- Business logic depends on protocols in `integrations/*/base.py`, never on
  OpenAI, AWS, Celery or Redis SDKs directly (import-linter enforces).
- Long-lived resources are created in `lifespan`, never at import time.
- Always run commands through `uv run` or `make`.

## Rules that hold everywhere

Each is detailed in the nested file named; these are the ones already broken
once, kept here so they are never out of view.

- **Never hold a transaction across a network call** — a SELECT opens one too.
  Chat: read → commit → model → write. (`app/db`)
- **Schema from migrations only; never `create_all`** — it loses the HNSW index.
  Order by cosine *distance*, never similarity. (`app/db`)
- **A failed request writes nothing** — the rollback takes any failure row with
  it. (`app/db`)
- **Retry wraps raw vendor exceptions, never normalised ones.** (`app/integrations`)
- **Event publishing never fails or delays a request; exactly one event per
  request, failures included; events never carry text.** (`app/services`)
- **Tasks are idempotent; commit before queueing; "stuck" is measured from
  `status_changed_at`.** (`app/services`)
- **The prompt instructs, guardrails enforce; the model never decides what is
  allowed; empty retrieval never reaches the model.** (`app/pipelines`)
- **Missing or unreadable data is never reported as zero.** An empty dataset
  is a valid answer; a reader on the wrong volume or a directory it cannot read
  is a 503 or a warning, never a quiet week. (`app/services`)
- **Telemetry never fails or delays a request, and never carries text.** Span
  attributes and metric labels hold ids, counts, model names and `error_code`
  only; errors are recorded as their code, never as the exception message.
  Library instrumentations do record text, so every span leaves through
  `SanitizingSpanExporter`. Labels have bounded cardinality: no request or
  document ids. (`app/core`)
- **A counter that first appears at 1 hides its first increment** from
  `increase()`: every series a process can produce is created at 0 when it
  starts. (`app/core`)
- **Chat metrics are recorded next to the event, from the same values**, so a
  Grafana panel and `/analytics/summary` cannot disagree. (`app/core`)
- **Tests never call the real provider or publish to the configured stream;
  a silent skip is a failure in disguise.** (`tests`)
- **The browser gets only generated API types, shape-checked responses and
  text.** No hand-written API type, no `dangerouslySetInnerHTML`; every error
  is an `ErrorResponse` declared on its route. (`frontend`, `app/core`)
- **Terraform never reaches a real AWS account.** Every service used has a
  LocalStack endpoint override; the Compose service has no `env_file` and
  dummy credentials. A plan right after `make up` changes nothing. (`infra`)
- **Browser tests never touch the development stack.** UI tests mock every
  call; `make e2e` runs in its own throwaway Compose project with the fake
  provider forced. (`frontend`)

## Automated enforcement

| Mechanism | What it does | Where |
|---|---|---|
| Git pre-commit hook | Runs `make check`; for commits touching code, starts infrastructure (`make up`) and runs `make check-all` so integration and LocalStack tests run for real. Without Docker a code commit is refused. Commits touching `frontend/` also run `make fe-check` and `make e2e-ui`. | `.githooks/pre-commit`, activated by `make hooks` |
| Git pre-push hook | Refuses a push to `main` (and its deletion): `main` changes only through a PR. Stands in for a GitHub ruleset, which the free plan does not enforce on a private repository; the ruleset exists and takes over on a plan change. | `.githooks/pre-push`, activated by `make hooks` |
| Claude `PreToolUse` hook | Blocks `git commit` when `core.hooksPath` is unset. | `.claude/settings.json` |
| Claude `PostToolUse` hook | Runs `ruff format` and `ruff check --fix` on edited `.py` files. | `.claude/settings.json` |
| import-linter | Layer rules as three `forbidden` contracts. | `pyproject.toml` |
| GitHub Actions | `checks` (+ `fe-check`), `tests` (`check-all`, `check-migrations`, `smoke`, which requires the page), `e2e` (`e2e-ui`, `e2e`), `image` (Trivy, GHCR publish on `main`/tags; waits for the other three). Calls make targets only; no secrets; actions pinned to SHAs. | `.github/workflows/ci.yml`, `.github/dependabot.yml` |
| ESLint, `tsc --strict`, openapi-typescript `--check` | Type-checked lint rules, `dangerouslySetInnerHTML` banned, generated API types up to date. | `frontend/eslint.config.js`, `make fe-check` |
| OpenAPI tests | The committed `openapi.json` matches the app; every failure status declares `ErrorResponse`; routes with a body declare 400 and 422. | `tests/unit/test_openapi_*.py` |
| Terraform checks | `make tf-check`: fmt, validate (lock file read-only), TFLint (all bundled rules), Trivy config scan. `make tf-drift`: a second plan after `make up` is empty. Both in the hook and CI. | `infra/terraform/`, `Makefile` |
| ruff `TID251` | Bans `opentelemetry.sdk`, `.exporter` and `.instrumentation` outside `app/core/telemetry.py` (import-linter cannot forbid submodules of an external package). | `pyproject.toml` |

- **The hook delegates to `make`, never copies it** (a copy drifted within a
  day). Docs-only commits skip the database on purpose.
- **Any new mechanism must be proven by breaking something** — a check that has
  never fired is indistinguishable from one that does not work.
- The Claude commit gate is **defence in depth, not a boundary**: Claude-only,
  its `if` filter fails open (needs Claude Code ≥ 2.1.85), and it checks that
  `hooksPath` is set, not that the hook is intact.
- The formatter hook rewrites files **silently after** an edit, so a following
  `Edit` may miss its `old_string`.

## Commands

```bash
make install        # create .venv, install dependencies, activate git hooks
make hooks          # activate git hooks alone (needed once per clone)
make env            # create .env from the template
make up             # start PostgreSQL, Redis, LocalStack; apply Terraform to it
make migrate        # apply migrations

make dev            # API on :8000
make worker         # Celery worker -- uploads stay PENDING without it
make beat           # scheduler for the recovery sweep
make sweep          # run one recovery sweep now
make consumer       # Kinesis -> date-partitioned Parquet in data/events
make seed           # upload sample_data/ through the API, skipping loaded names

make up-obs         # Collector, Tempo, Prometheus, Grafana (http://localhost:3000)
make up-all         # everything in containers, observability included
make down           # stop all containers, every profile (volumes kept)
make dashboard      # regenerate the Grafana dashboard JSON from code

make check          # lint + typecheck + boundaries + tests
make check-all      # the same, but integration tests must run, not skip
make check-provider # verify the configured LLM provider (never prints the key)
make psql           # psql shell
make reset-db       # drop the volume and rebuild the schema

make fe-install     # frontend dependencies, exactly as locked (npm ci)
make fe-browsers    # the Chromium build Playwright expects
make fe-dev         # frontend on :5173, proxying the API to :8000
make fe-check       # ESLint, Prettier, TypeScript, API types up to date, build
make api-types      # regenerate frontend/openapi.json and the TypeScript types
make e2e-ui         # Playwright against the built page, API mocked
make e2e            # Playwright journey on a throwaway full stack (fake provider)

make tf-check       # Terraform fmt, validate, TFLint, Trivy (Docker images)
make tf-plan        # what Terraform would change in LocalStack
make tf-apply       # apply to LocalStack, asking first
make tf-drift       # fail if LocalStack differs from the code
```

Running locally takes **four processes**: `make dev`, `make worker`,
`make beat`, `make consumer`. Without the worker uploads are never processed;
without beat nothing recovers stranded work; without the consumer events wait in
the stream (24 h retention). To see them in Grafana, run `make up-obs` and start
the processes with `OTEL_ENABLED=true`. `make up-all` runs the same in
containers and takes port 8000, so stop it before `make dev`.

## Security rules

**Never read `.env`.** It holds real credentials. Three layers:

1. **Git** — `.gitignore` covers `.env*` (`.env.example` re-included).
2. **Claude** — `.claude/settings.json` denies `Read` on `.env` and shell readers
   (`cat`, `head`, `grep`, `base64`, …). `.env.example` stays readable.
3. **Code** — every secret is a `SecretStr`; `Settings` has no computed fields
   (`app/core/CLAUDE.md`).

- Never return raw vendor errors to clients; normalise into
  `app/core/exceptions.py`.
- Never put credentials, full prompts, chunk text or full LLM responses into
  logs or telemetry.
- After editing `.claude/settings.json`, restart the Claude Code session.

## Decisions made

| Topic | Decision |
|---|---|
| LLM access | OpenAI platform API: `gpt-4o-mini` for chat, `text-embedding-3-large` truncated to 1536. Replaced Azure OpenAI (access lost; code in git history). Ollama rejected for now: 768/1024-wide embeddings need a migration. `LLM_PROVIDER=fake` is the offline default and what tests use. |
| Embedding size | 1536 for every provider, so the schema survives a switch. |
| Secrets | `.env` + `.gitignore` + deny rules + `SecretStr`. SOPS/age only for a shared repository. |
| Async ingestion | Celery + Redis. The specification banned them; its author revised that. |
| Metrics | Through OpenTelemetry: every process pushes OTLP to the Collector, which forwards traces to Tempo and exposes metrics for Prometheus. No `prometheus-client`, no `/metrics` route. |
| LangSmith | Skipped: it would send full prompts and answers to a third party, against the telemetry rule. The `LANGSMITH_*` settings are unused. |
| `DocumentStatus` | All four values are live, each with the code that writes it. Never keep unreachable states. |
| CD | A green `main` publishes the image to GHCR (`sha-…`, `latest`); a `vX.Y.Z` tag publishes a release. No deployment until `/chat` has authentication. |
| Frontend | The specification said "do not implement a frontend"; the user revised it in step 11. React 19 + Vite + TypeScript 5.9 (pinned by its tools' peer ranges), no UI library. Built in a Node stage of the Dockerfile and served by FastAPI (`GET /`, `/assets` only): one origin, no CORS, one scanned image. Types generated from OpenAPI rather than a hand-written client or zod schemas. |
| Git | `main`, changed only through a PR with green CI; remote `origin` = private `git@github.com:Katko31/company-policy-assistant.git` over SSH. `gh` is installed with a read-only token: it reads PRs and runs, but cannot merge, so the user merges in the web UI. Commit and push only when asked — a commit is not a push. |

## Known limitations, accepted deliberately

- **`/chat` has no authentication or per-caller quota.** The semaphore bounds
  concurrency, not spend. Fine bound to localhost; first thing to fix before
  exposing it. Keep a monthly limit on the OpenAI account.
- **Retries, timeouts and the semaphore interact.** With `llm_max_retries=3` and
  backoff capped at 8 s, a request holds a slot far longer than
  `llm_request_timeout_seconds`. No per-request budget yet; a raised retry count
  is a concurrency change too.
- **429 backoff ignores `Retry-After`.** Worth honouring under real load.
- **Telemetry and the frontend** have their own accepted limits, in
  `app/core/CLAUDE.md` and `frontend/CLAUDE.md`. The one that matters beyond
  the frontend: **the chat has no memory** — `conversation_id` only groups
  stored history; retrieval and the model see the current question alone.
- **GHCR keeps every `sha-…` version**; there is no retention job, and free
  private storage is about 500 MB. Delete by hand on the package page, never
  an untagged version a tagged one uses: `latest` is an index whose image and
  attestation manifests show up as separate untagged versions.

## Out of scope

No Kafka, Kubernetes or Spark — the specification rules them out; event
streaming uses Kinesis. The frontend stays minimal: no router, no state
library, no UI kit.
