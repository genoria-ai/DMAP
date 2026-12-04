# Makefile

COMPOSE_FILE=docker-compose-dev.yaml
ENV_FILE=.env
PROJECT_NAME=bio-agent
PYTHON=.venv/bin/python

.PHONY: up down logs restart ps migrate-create migrate-up migrate-down migrate-history skill-index-sync skill-index-refresh code-design-registry-sync release-fingerprint e2b-build-dev

# Docker targets
up:
	docker compose -f $(COMPOSE_FILE) --env-file $(ENV_FILE) -p $(PROJECT_NAME) up -d

down:
	docker compose -f $(COMPOSE_FILE) --env-file $(ENV_FILE) -p $(PROJECT_NAME) down

logs:
	docker compose -f $(COMPOSE_FILE) --env-file $(ENV_FILE) -p $(PROJECT_NAME) logs -f

restart: down up

ps:
	docker compose -f $(COMPOSE_FILE) --env-file $(ENV_FILE) -p $(PROJECT_NAME) ps

# Alembic migration targets
.PHONY: migration migrate downgrade history

# Generate a migration (usage: make migration msg="xxx")
migration:
	@if [ -z "$(msg)" ]; then echo "Error: msg argument is required. Usage: make migration msg='message'"; exit 1; fi
	uv run alembic revision --autogenerate -m "$(msg)"

# Apply migrations (upgrade to head)
migrate:
	uv run alembic upgrade head

# Roll back one migration (downgrade -1)
downgrade:
	uv run alembic downgrade -1

# Show migration history
history:
	uv run alembic history

# Skill-index targets
# The current repository's skills/ directory is the sole source of truth.
skill-index-sync:
	$(PYTHON) scripts/generate_skill_index.py

# Compatibility alias for the previous command name; currently equivalent to sync.
skill-index-refresh:
	$(PYTHON) scripts/generate_skill_index.py --regenerate-source

# Code-design v9 harness registry
# The current repository's skills/ directory is the sole source of truth;
# development_docs retains historical expert-plan sources only.
code-design-registry-sync:
	$(PYTHON) scripts/generate_code_design_harness_registry.py

# Generate the immutable manifest consumed by production service builds.
release-fingerprint:
	$(PYTHON) scripts/generate_release_fingerprint.py

# E2B template build (legacy script)
e2b-build-dev:
	uv run python scripts/e2b_build_dev.py
