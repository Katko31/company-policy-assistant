.DEFAULT_GOAL := help
.PHONY: help install dev lint format typecheck test check env

help:  ## Show available commands
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

install:  ## Install dependencies into .venv
	uv sync

env:  ## Create .env from the template (never overwrites an existing file)
	@test -f .env && echo ".env already exists - left untouched" \
		|| (cp .env.example .env && chmod 600 .env && echo ".env created, mode 600")

dev:  ## Run the development server with auto-reload
	uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8000

lint:  ## Check style and catch common mistakes
	uv run ruff check .
	uv run ruff format --check .

format:  ## Format the code
	uv run ruff format .
	uv run ruff check --fix .

typecheck:  ## Check types
	uv run mypy app consumer

test:  ## Run the test suite
	uv run pytest -v

check: lint typecheck test  ## Full check: style, types, tests
