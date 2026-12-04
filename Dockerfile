# syntax=docker/dockerfile:1
# Image for the `web` service (and for running migrations). Runtime dependencies only.

FROM python:3.14-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /src

# Dependencies first, from the lock file, so this layer is reused until the lock changes.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-dev --no-install-project

COPY pyproject.toml uv.lock README.md ./
COPY --exclude=**/__pycache__ src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable


FROM python:3.14-slim

RUN groupadd --system --gid 10001 clern \
    && useradd --system --uid 10001 --gid clern --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin clern

WORKDIR /app

# Owned by root and read-only for the app user.
COPY --from=builder /app/.venv /app/.venv
COPY alembic.ini ./
COPY --exclude=**/__pycache__ migrations ./migrations

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CLERN_ENV=prod \
    CLERN_HOST=0.0.0.0 \
    CLERN_PORT=8765

USER clern
EXPOSE 8765

CMD ["python", "-m", "clern.web"]
