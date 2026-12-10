.DEFAULT_GOAL := help
.PHONY: help install hooks dev worker worker-status beat sweep consumer seed lint lint-imports format typecheck test test-integration check check-all check-provider check-migrations smoke smoke-check env require-env \
        up up-all up-obs down logs psql dashboard migrate migrate-down migration reset-db \
        api-types fe-install fe-dev fe-check fe-format fe-browsers e2e-ui e2e

help:  ## Show available commands
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

# --- Setup ---

install: hooks  ## Install dependencies into .venv and activate git hooks
	uv sync

hooks:  ## Activate the versioned git hooks in .githooks
	@git config core.hooksPath .githooks
	@chmod +x .githooks/*
	@echo "git hooks active: $$(git config core.hooksPath)"

env:  ## Create .env from the template (never overwrites an existing file)
	@test -f .env && echo ".env already exists - left untouched" \
		|| (cp .env.example .env && chmod 600 .env && echo ".env created, mode 600")

# --- Infrastructure ---

require-env:  ## Fail with a clear message when .env is missing
	@test -f .env || { \
		echo "ERROR: .env is missing. Run 'make env' first."; \
		echo "Compose reads database credentials from it and has no fallback,"; \
		echo "so that the container and the application cannot disagree."; \
		exit 1; \
	}

up: require-env  ## Start infrastructure (PostgreSQL, Redis, LocalStack); the API runs on the host
	docker compose up -d
	@for c in policy-postgres policy-redis policy-localstack; do \
		echo "Waiting for $$c to become healthy..."; \
		until [ "$$(docker inspect --format='{{.State.Health.Status}}' $$c 2>/dev/null)" = "healthy" ]; do \
			sleep 1; \
		done; \
	done
	@echo "Infrastructure is ready."

up-all: require-env  ## Start everything in containers, with the observability stack
	OTEL_ENABLED=true docker compose --profile full --profile observability up -d --build

# The Collector image has no shell, so readiness is checked from the host over
# HTTP rather than with Compose healthchecks. Bounded, so a broken config fails
# the target instead of hanging it.
OBS_READY_URLS := http://127.0.0.1:13133/ http://127.0.0.1:3200/ready \
                  http://127.0.0.1:9090/-/ready http://127.0.0.1:3000/api/health

up-obs: require-env  ## Start the Collector, Tempo, Prometheus and Grafana (http://localhost:3000)
	docker compose --profile observability up -d
	@for url in $(OBS_READY_URLS); do \
		echo "Waiting for $$url ..."; \
		for i in $$(seq 1 90); do \
			curl -fsS -o /dev/null "$$url" 2>/dev/null && break; \
			[ $$i -eq 90 ] && { echo "Not ready: $$url (see docker compose logs)"; exit 1; }; \
			sleep 1; \
		done; \
	done
	@echo "Observability is ready: Grafana http://localhost:3000, Prometheus http://localhost:9090"
	@echo "Run the processes with OTEL_ENABLED=true to send telemetry."

down:  ## Stop all containers, every profile (data volumes are kept)
	docker compose --profile full --profile observability down

logs:  ## Follow container logs
	docker compose logs -f

psql:  ## Open a psql shell against the local database
	docker exec -it policy-postgres psql -U $${POSTGRES_USER:-postgres} -d $${POSTGRES_DB:-policy_assistant}

reset-db:  ## Drop the database volume and recreate the schema from scratch
	docker compose down -v
	$(MAKE) up
	$(MAKE) migrate

# --- Migrations ---

migrate:  ## Apply all pending migrations
	uv run alembic upgrade head

migrate-down:  ## Roll back the most recent migration
	uv run alembic downgrade -1

migration:  ## Generate a migration from model changes: make migration m="add x"
	@test -n "$(m)" || (echo 'Usage: make migration m="description"'; exit 1)
	uv run alembic revision --autogenerate -m "$(m)"

# --- Application ---

dev:  ## Run the development server with auto-reload
	uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8000

worker:  ## Run the Celery worker that processes uploaded documents
	uv run celery --app=app.worker.celery_app worker --loglevel=info --concurrency=2

worker-status:  ## Show queued and active ingestion tasks
	uv run celery --app=app.worker.celery_app inspect active

beat:  ## Run the scheduler that triggers the recovery sweep
	uv run celery --app=app.worker.celery_app beat --loglevel=info

sweep:  ## Run one recovery sweep now, without waiting for the schedule
	uv run python -c "from app.worker import recover_stranded_documents as t; print(t())"

consumer:  ## Run the events consumer: Kinesis -> date-partitioned Parquet in EVENTS_DATA_PATH
	uv run python -m consumer

seed:  ## Upload sample_data/ through the API and wait until searchable (needs dev + worker)
	uv run python -m scripts.seed

dashboard:  ## Regenerate the Grafana dashboard JSON from scripts/build_dashboard.py
	uv run python -m scripts.build_dashboard

api-types:  ## Regenerate frontend/openapi.json and the TypeScript API types from the application
	uv run python -m scripts.export_openapi
	cd frontend && npm run --silent api-types

check-provider:  ## Verify the LLM provider with one real embedding and chat call (billed, under a cent; never prints the key)
	uv run python -m scripts.check_provider

# --- Quality ---

lint:  ## Check style, catch common mistakes, validate the GitHub Actions workflows
	uv run ruff check .
	uv run ruff format --check .
	uv run actionlint

format:  ## Format the code
	uv run ruff format .
	uv run ruff check --fix .

typecheck:  ## Check types
	uv run mypy app scripts consumer

lint-imports:  ## Check architectural boundaries between layers
	uv run lint-imports

test:  ## Run the test suite (integration tests skip without a database)
	uv run pytest -v

test-integration:  ## Run integration tests, FAILING if the database or LocalStack is unavailable
	uv run pytest tests/integration --require-db --require-localstack -v

check: lint typecheck lint-imports test  ## Full check: style, types, boundaries, tests

check-all: lint typecheck lint-imports  ## Full check; integration tests must run, not skip
	uv run pytest --require-db --require-localstack

# --- Frontend (frontend/, Node from frontend/.nvmrc) ---
# npm ci installs exactly what package-lock.json records and fails if the lock
# and package.json disagree; npm install would quietly update the lock.

fe-install:  ## Install the frontend dependencies exactly as locked
	cd frontend && npm ci --no-fund --no-audit

fe-dev:  ## Run the frontend dev server on :5173, proxying the API to :8000 (needs make dev)
	cd frontend && npm run dev

fe-check:  ## Frontend: ESLint, Prettier, TypeScript, generated API types up to date, build
	cd frontend && npm run --silent check

fe-format:  ## Format the frontend code
	cd frontend && npm run --silent format

# Chromium at the build this Playwright version expects. In CI (CI=true) also
# the system libraries it needs; a desktop that runs a browser has them.
fe-browsers:  ## Install the Chromium build Playwright uses (once per Playwright version)
	cd frontend && npx playwright install $(if $(CI),--with-deps) chromium

e2e-ui:  ## Browser tests of the page with a mocked API (no backend; builds and previews the page)
	cd frontend && npm run --silent test:ui

# A separate Compose project with its own database, queue and volumes
# (docker-compose.e2e.yml explains the isolation), deleted afterwards whatever
# the outcome. The development stack is never touched.
#
# Every run is its own project, and Docker picks a free loopback port for its
# API: two runs at once share nothing, and the end of one cannot delete the
# other's containers. The browser and the readiness check get the same
# address, read back from Docker. The result is the test's, or the cleanup's
# when the test passed: a run that leaves a stack behind is not a success.
# Ctrl-C cleans up too. E2E_KEEP=1 leaves the stack up for inspection.
E2E_RUN := $(shell od -An -N4 -tx4 /dev/urandom | tr -d ' \n')
E2E_PROJECT ?= policy-e2e-$(E2E_RUN)

e2e: require-env  ## Browser journey against a throwaway full stack (own project and port, fake provider)
	@compose="docker compose -p $(E2E_PROJECT) -f docker-compose.yml -f docker-compose.e2e.yml --profile full"; \
	cleanup() { \
		if [ -n "$(E2E_KEEP)" ]; then echo "e2e: kept $(E2E_PROJECT); remove with: $$compose down -v"; return 0; fi; \
		$$compose down -v --remove-orphans; \
	}; \
	trap 'cleanup; exit 130' INT TERM; \
	echo "e2e: project $(E2E_PROJECT)"; \
	$$compose up -d --build localstack app worker \
		&& url="http://$$($$compose port app 8000)" \
		&& echo "e2e: API at $$url" \
		&& $(MAKE) --no-print-directory smoke-check SMOKE_URL=$$url/health SMOKE_PAGE_URL=$$url/ \
		&& (cd frontend && E2E_BASE_URL=$$url E2E_OUTPUT_DIR=test-results/$(E2E_PROJECT) npm run --silent test:e2e); \
	status=$$?; \
	trap - INT TERM; \
	if [ $$status -ne 0 ]; then $$compose logs --no-color --tail=200; fi; \
	cleanup; cleaned=$$?; \
	if [ $$cleaned -ne 0 ]; then echo "e2e: could not remove $(E2E_PROJECT) (exit $$cleaned); check docker compose ls"; fi; \
	if [ $$status -ne 0 ]; then exit $$status; fi; \
	exit $$cleaned

# Catches a broken downgrade() before anyone needs it to roll back. Runs on a
# throwaway database created inside the local container and dropped afterwards,
# never on the configured one: a round trip through `downgrade base` deletes
# every table, and .env may point anywhere. Host and database are forced from
# the environment, which pydantic-settings prefers to .env; the credentials
# stay those of .env, which Compose gave the container.
# Each run gets a fresh, unique name and never drops a database it did not
# create: `createdb` fails on an existing name, and the cleanup trap is set
# only after `createdb` succeeded, so a database that happens to share the
# name is left alone. A failed cleanup fails the target: a leftover database
# must not pass quietly.
MIGRATION_CHECK_PREFIX := policy_migration_check

check-migrations:  ## Upgrade, downgrade to base, upgrade again, on a throwaway database
	@db="$(MIGRATION_CHECK_PREFIX)_$$(date +%s)_$$$$"; \
	docker exec -e DB="$$db" policy-postgres sh -c 'createdb -U "$$POSTGRES_USER" "$$DB"' || exit 1; \
	trap 'rc=$$?; docker exec -e DB="$$db" policy-postgres sh -c "dropdb -U \"\$$POSTGRES_USER\" \"\$$DB\"" \
		|| { echo "check-migrations: could not drop $$db" >&2; [ $$rc -ne 0 ] || rc=1; }; exit $$rc' EXIT; \
	export POSTGRES_HOST=127.0.0.1 POSTGRES_DB="$$db"; \
	uv run alembic upgrade head \
		&& uv run alembic downgrade base \
		&& uv run alembic upgrade head \
		&& echo "check-migrations: head -> base -> head passed on $$db"

# Builds the image and starts the `full` profile, then checks /health: every
# component must be ok, the database and the event stream reached from inside
# the compose network through the image that would be shipped. A top-level
# "ok" is not enough -- with EVENT_PUBLISHER=none it is reported next to
# event_stream "not_configured", which proves nothing about Kinesis.
# Takes port 8000: stop `make dev` first.
SMOKE_URL ?= http://127.0.0.1:8000/health
# The image must also serve the frontend: the API starts without a build (it
# logs a warning), so only a request for the page proves the build is there.
SMOKE_PAGE_URL ?= http://127.0.0.1:8000/
SMOKE_ATTEMPTS ?= 60
SMOKE_COMPONENTS := database event_stream

smoke: require-env  ## Build the image, start the full stack, require /health all ok
	docker compose --profile full up -d --build localstack app
	@$(MAKE) --no-print-directory smoke-check

smoke-check:  ## Poll /health until database and event_stream are ok (bounded), then require the page
	@for i in $$(seq 1 $(SMOKE_ATTEMPTS)); do \
		body=$$(curl -fsS --max-time 5 "$(SMOKE_URL)" 2>/dev/null) \
			&& echo "$$body" | python3 -I -c 'import json, sys; c = json.load(sys.stdin)["components"]; sys.exit(0 if all(c.get(n) == "ok" for n in sys.argv[1:]) else 1)' $(SMOKE_COMPONENTS) \
			&& { echo "smoke: $$body"; ok=1; break; }; \
		sleep 2; \
	done; \
	[ -n "$$ok" ] || { echo "smoke: $(SMOKE_URL) never reported $(SMOKE_COMPONENTS) ok (last: $$body)"; exit 1; }; \
	curl -fsS --max-time 5 "$(SMOKE_PAGE_URL)" | grep -q '<div id="root"></div>' \
		|| { echo "smoke: $(SMOKE_PAGE_URL) did not serve the frontend page"; exit 1; }; \
	echo "smoke: $(SMOKE_PAGE_URL) serves the frontend"
