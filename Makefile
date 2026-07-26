COMPOSE := docker compose
UV := uv

.DEFAULT_GOAL := help
.PHONY: help up down logs shell test lint format typecheck migrate revision downgrade seed worker clean

help: ## Show this help
	@grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

up: ## Build and start api, db and redis (api hot-reloads)
	# --renew-anon-volumes is not optional: /app/.venv is an anonymous volume
	# (it masks the host .venv), and anonymous volumes survive --build. Without
	# this, a newly added dependency stays invisible to the container and the
	# api crash-loops on ImportError while the image itself is perfectly fine.
	$(COMPOSE) up -d --build --renew-anon-volumes
	@echo "API on http://localhost:8000 — docs at /docs"

down: ## Stop the stack (volumes are preserved)
	$(COMPOSE) down

logs: ## Tail the api logs
	$(COMPOSE) logs -f api

shell: ## Open a shell inside the api container
	$(COMPOSE) exec api bash

test: ## Run the test suite
	$(UV) run pytest

lint: ## Check formatting, lint rules and types
	$(UV) run ruff format --check .
	$(UV) run ruff check .
	$(UV) run mypy app tests scripts

format: ## Auto-format and apply safe lint fixes
	$(UV) run ruff format .
	$(UV) run ruff check --fix .

typecheck: ## Run mypy only
	$(UV) run mypy app tests scripts

migrate: ## Apply all pending migrations
	$(UV) run alembic upgrade head

revision: ## Autogenerate a migration: make revision m="add tenants"
	@test -n "$(m)" || { echo 'usage: make revision m="short description"'; exit 1; }
	$(UV) run alembic revision --autogenerate -m "$(m)"

downgrade: ## Roll back one migration
	$(UV) run alembic downgrade -1

seed: ## Load demo data (one business, 2 staff, 5 services, 10 appointments)
	$(UV) run python -m scripts.seed

worker: ## Run the background worker
	$(UV) run arq app.workers.settings.WorkerSettings

clean: ## Stop the stack and delete its volumes
	$(COMPOSE) down -v
