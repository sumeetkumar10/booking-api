.DEFAULT_GOAL := help
UV := uv run

.PHONY: help install up down logs migrate revision test lint format typecheck create-admin

help: ## Show available targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-14s %s\n", $$1, $$2}'

install: ## Install dependencies and git hooks
	uv sync
	$(UV) pre-commit install

up: ## Build and start db, migrations and api
	docker compose up --build -d

down: ## Stop all containers
	docker compose down

logs: ## Follow api logs
	docker compose logs -f api

migrate: ## Apply migrations (local env)
	$(UV) alembic upgrade head

revision: ## Autogenerate a migration: make revision m="message"
	$(UV) alembic revision --autogenerate -m "$(m)"

test: ## Run the test suite with coverage (needs `docker compose up -d db`)
	$(UV) pytest --cov --cov-report=term-missing

lint: ## Lint and check formatting
	$(UV) ruff check .
	$(UV) ruff format --check .

format: ## Auto-fix lint issues and format
	$(UV) ruff check --fix .
	$(UV) ruff format .

typecheck: ## Run mypy
	$(UV) mypy app

create-admin: ## Create an admin (prompts for password): make create-admin email=a@b.c name="..."
	$(UV) python -m app.cli create-admin --email "$(email)" --full-name "$(or $(name),Administrator)"
