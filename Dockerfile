# Multi-stage build: dependencies are resolved in the builder, and only the
# finished virtualenv is copied into the runtime image. Build tooling and the
# uv cache never reach the shipped image.

FROM python:3.12-slim AS builder

# Pinned, matching CI and the local toolchain: an unpinned tool makes the
# published image depend on the day it was built.
COPY --from=ghcr.io/astral-sh/uv:0.10.4 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependencies are installed before the source is copied, so this layer is
# reused on every build that does not change pyproject.toml or the lockfile.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev

COPY app ./app
COPY consumer ./consumer
COPY migrations ./migrations
COPY alembic.ini ./
RUN uv sync --frozen --no-dev


FROM python:3.12-slim AS runtime

# Running as a non-root user limits what a compromised process can do.
RUN groupadd --system app && useradd --system --gid app --create-home app

WORKDIR /app

COPY --from=builder --chown=app:app /app /app
RUN install -d -o app -g app /app/data/events /app/data/uploads

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER app

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
