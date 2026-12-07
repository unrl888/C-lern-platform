.DEFAULT_GOAL := help

HOST ?= 127.0.0.1
PORT ?= 8765

.PHONY: help install db-up db-down migrate revision dev runner demo sandbox-image app app-run \
	lint fmt fmt-check typecheck test check

help: ## Show this help
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z_-]+:.*## / {printf "  %-14s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

install: ## Install dependencies (with dev tools) from the lock file
	uv sync --locked

db-up: ## Start PostgreSQL in Docker and wait until it is healthy
	docker compose up -d --wait db

db-down: ## Stop the compose services (data is kept in the volume)
	docker compose down

migrate: ## Apply database migrations
	uv run alembic upgrade head

revision: ## Autogenerate a migration: make revision m="add tasks"
	@test -n "$(m)" || { echo 'usage: make revision m="message"'; exit 1; }
	uv run alembic revision --autogenerate -m "$(m)"

dev: db-up migrate ## Database up, migrate, run the app with reload (127.0.0.1:8765; PORT=...)
	uv run uvicorn clern.web.app:create_app --factory --reload --reload-dir src \
		--host $(HOST) --port $(PORT)

runner: ## Run the worker that judges queued submissions (needs the sandbox image)
	uv run python -m clern.runner

demo: db-up migrate ## Validate the demo course and load it into the database
	uv run python -m clern.content import examples/demo

sandbox-image: ## Build the sandbox image
	docker build -t clern-sandbox:dev sandbox-image

app: ## Build the Mac application and install it into /Applications
	./macos/build.sh --install

app-run: ## Run the application's back end in this terminal, without the window (Ctrl+C stops it)
	uv run python -m clern.desktop run

lint: ## Run ruff
	uv run ruff check

fmt: ## Format code and sort imports
	uv run ruff check --select I --fix
	uv run ruff format

fmt-check: ## Check formatting without changing files
	uv run ruff format --check

typecheck: ## Run mypy
	uv run mypy

test: ## Run the tests (db and docker tests skip if their services are down)
	uv run pytest

check: lint fmt-check typecheck test ## Lint, format check, typecheck and test
