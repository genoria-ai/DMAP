# ============ Stage 1: Builder ============
FROM python:3.12-slim AS builder

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

RUN curl -LsSf https://astral.sh/uv/install.sh | sh
ENV PATH="/root/.local/bin:$PATH"

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

# ============ Stage 2: Shared runtime base ============
FROM python:3.12-slim AS base

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /app/.venv /app/.venv

# Copy shared packages
COPY contracts/ ./contracts/
COPY infra/ ./infra/
COPY models/ ./models/
COPY alembic.ini .
COPY migrations/ ./migrations/
COPY .release/release-fingerprint.json /app/release-fingerprint.json

ENV PATH="/app/.venv/bin:$PATH"
ENV PYTHONUNBUFFERED=1
ENV AIO_RELEASE_FINGERPRINT_PATH=/app/release-fingerprint.json

RUN useradd --create-home --shell /bin/bash appuser && \
    chown -R appuser:appuser /app

USER appuser
RUN mkdir -p /app/logs

# ============ Stage 3a: API Service ============
FROM base AS api-service

COPY api_service/ ./api_service/
COPY scripts/start_api.sh ./scripts/start_api.sh
# api_service.api.routes.policies imports agent_worker.prompts.biosafety_policy_text;
# Copy only the prompts package and policy file so the API image does not include the entire worker.
COPY agent_worker/__init__.py ./agent_worker/__init__.py
COPY agent_worker/prompts/ ./agent_worker/prompts/
COPY agent_worker/biosafety_policy.md ./agent_worker/biosafety_policy.md
# API-side resume and confirmation endpoints validate the same hash-bound Skill
# contracts as the worker.  Copy the generic loader plus installed Skill package
# so a newly installed interaction contract does not require another API-side
# skill-name table or Dockerfile entry.
COPY agent_worker/skill_interaction_contract.py ./agent_worker/skill_interaction_contract.py
COPY agent_worker/skill_execution_contract.py ./agent_worker/skill_execution_contract.py
COPY agent_worker/skill_outcome_contract.py ./agent_worker/skill_outcome_contract.py
COPY agent_worker/skill_manager.py ./agent_worker/skill_manager.py
COPY agent_worker/skill-index.json ./agent_worker/skill-index.json
COPY skills/ ./skills/

EXPOSE 8000

CMD ["bash", "scripts/start_api.sh"]

# ============ Stage 3b: Agent Worker ============
FROM base AS agent-worker

COPY agent_worker/ ./agent_worker/
# Worker-side read_skill_file uses the repo-local skills directory for
# control-plane context. The sandbox still bind-mounts host skills for script
# execution, but the worker image must also carry SKILL.md files for robust
# Docker-only demo deployments.
COPY skills/ ./skills/

CMD ["python", "-m", "agent_worker.main"]

# ============ Stage 3c: AIO Runtime Service ============
FROM base AS aio-runtime

COPY aio_runtime_service/ ./aio_runtime_service/
COPY ["development_docs/API Test/", "./development_docs/API Test/"]

EXPOSE 8091 20118

CMD ["python", "-m", "aio_runtime_service.main"]
