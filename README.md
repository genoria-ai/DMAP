# DMAP — DNA assembly Multi-Agent Platform

DMAP is an LLM-orchestrated platform for DNA assembly. From a natural-language
request it coordinates three functional groups of stages inside a single
checkpointed workflow — **sequence search and analysis**, **oligonucleotide
design**, and **protocol execution** — with human-in-the-loop review before
execution-critical steps. It supports polymerase cycling assembly (PCA) for
targeted constructs and oligo-pool Golden Gate assembly (OMEGA) for multiplexed
libraries, and generates protocol files for automated liquid-handling
workstations.

This repository accompanies the paper *"Flexible DNA Assembly Automation Using
Large Language Model–Powered Agents."* It contains the DMAP source code, the
v1.5 matched-input benchmark, the deterministic reference pipeline, and the
complete run records that back the reported results.

> **Note on the "agent" naming.** The three roles are *not* separate agent
> processes. They are realized as stages of one checkpointed LangGraph workflow
> in which a planner decomposes a request into typed todos, each bound to a
> stage contract and a skill, with artifact checks and review before
> execution-critical transitions.

## Repository layout

| Path | What it is |
|---|---|
| `agent_worker/` | LangGraph executor: router, planner, todo scheduler, single todo agent, tool dispatch, run lifecycle, streaming. |
| `api_service/` | Stateless FastAPI service: receives messages, creates runs, pushes to Redis, streams events over SSE. |
| `contracts/` | Shared types: `AgentState`, enums, events. |
| `infra/` | Config, database, Redis, object-storage (S3/MinIO) clients. |
| `models/` | SQLModel ORM models. |
| `skills/` | Bioinformatics skill modules (search, codon optimization, Primerize/OMEGA design, protocol/device compilation, sequencing QC, …). |
| `webui/` | React single-page app (prebuilt `dist/` included) with SSE live updates. |
| `sandbox/` | Sandbox image definition used to execute skill scripts. |
| `migrations/` | Alembic database migrations. |
| `scripts/` | Dev run scripts, release-fingerprint generator, production bootstrap. |
| `results/` | The three benchmark runs, the reference pipeline records, scoring scripts, summaries, and `CODE_MAP.md`. See **Reproducing the benchmark**. |
| `Dockerfile` | Multi-stage build (`api-service`, `agent-worker`, `aio-runtime`). |
| `docker-compose.yaml` / `docker-compose-dev.yaml` | Full production topology / lightweight dev dependencies. |

## Architecture

```
Browser → Nginx → API service (:8000) → Redis queue (LPUSH)
   → Agent worker (BRPOP) → LangGraph → PostgreSQL (checkpoints)
   → Redis stream (XADD) → API (XREAD) → SSE → Browser
```

Skill scripts run inside a sandbox container; their files are proxied back to
the browser through the API (object-storage presigned URLs are never exposed to
the browser). The full node/edge call chain, prompt templates, tool-authorization
policy, and inference configuration are mapped file-by-file in
[`results/CODE_MAP.md`](results/CODE_MAP.md).

## Prerequisites

- **Docker** and **Docker Compose** (for dependencies and the production stack).
- **Python 3.12** and **[uv](https://github.com/astral-sh/uv)** (for local dev of the API and worker).
- **Node.js + pnpm** (only if you rebuild the frontend; a prebuilt `webui/dist/` is included).
- An **OpenAI-compatible LLM endpoint and API key**. The paper used `qwen3.8-flash`
  via the DashScope OpenAI-compatible API; any OpenAI-compatible endpoint works.
- The agent worker executes skills in a **sandbox container** and talks to the
  Docker daemon, so it must run on a host with Docker available.

## Configuration

Copy the template and fill in values:

```bash
cp .env.example .env            # for local dev
# or: cp .env.example .env.production   # for the production stack
```

Key variables:

| Variable | Purpose |
|---|---|
| `LLM_API_KEY` / `DASHSCOPE_API_KEY` | LLM credential. |
| `LLM_BASE_URL` | OpenAI-compatible endpoint base URL. |
| `LLM_MODEL`, `LLM_SUMMARY_MODEL`, `LLM_CHAT_MODEL`, `LLM_ROUTER_MODEL` | Model names per role (all `qwen3.8-flash` in the paper). |
| `DB_HOST`/`DB_PORT`/`DB_USER`/`DB_PASSWORD`/`DB_NAME` | PostgreSQL. |
| `REDIS_HOST`/`REDIS_PORT`/`REDIS_PASSWORD` | Redis. |
| `S3_ENDPOINT_URL`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_GLOBAL_BUCKET` | Object storage (MinIO/S3). |
| `SANDBOX_IMAGE`, `SANDBOX_SKILLS_HOST`, `SANDBOX_CONTRACTS_HOST`, `SANDBOX_VOLUME_HOST` | Sandbox image and host mounts. |
| `APP_PORT` | Public gateway port (production, default 8080). |

Secrets are read from `.env*` at runtime; never commit a filled-in env file
(`.gitignore` already excludes them).

## Quickstart (local development)

Brings up Postgres + Redis in containers and runs the API and worker on the host.

```bash
# 1. Start dependencies (Postgres + Redis)
make up                                   # uses docker-compose-dev.yaml

# 2. Install Python deps and apply migrations
uv sync
uv run alembic upgrade head

# 3. Start the API (terminal 1) and the worker (terminal 2)
source .venv/bin/activate
./scripts/run_api_dev.sh                  # API on :8000
./scripts/run_worker_dev.sh               # agent worker

# 4. (optional) Frontend dev server
cd webui && pnpm install && pnpm dev       # :5173
```

The dev scripts source `scripts/dev_env.sh`, which pins a local service topology
and reads LLM/service credentials from your `.env`.

## Production deployment

The full topology (Nginx gateway + API + worker + frontend + Postgres + Redis +
MinIO) is defined in `docker-compose.yaml` and bootstrapped by
`scripts/local_prod_up.sh`, which builds the frontend and sandbox image,
regenerates the skill index, and writes the release fingerprint that the
frontend container expects:

```bash
cp .env.example .env.production           # fill in real values first
PROJECT_NAME=aio_dna scripts/local_prod_up.sh
# the app is then served at http://localhost:${APP_PORT:-8080}
```

The worker mounts the Docker socket and the sandbox host paths
(`SANDBOX_*`) so it can launch skill sandboxes; set those for your host before
starting. `.env.production` and the generated `.release/` inputs are not part of
this repository — create them as above.

## Usage

Once the stack is running, open the web UI (dev: `http://localhost:5173`;
production: `http://localhost:${APP_PORT}`) and submit a request in natural
language, for example:

> "Assemble the EGFP gene for expression in *E. coli*, design the PCA oligo
> pool, and generate the liquid-handler protocol."

The planner decomposes the request into typed todos; each stage runs its skills,
produces inspectable intermediate files, and pauses for expert review before
execution-critical transitions. You can also drive the API directly — see
`api_service/api/routes/` for the endpoints.

## Reproducing the benchmark

The `results/` directory holds everything behind the paper's benchmark
(Supplementary Table S12 and Figure 5):

- `results/AIO_R02/`, `results/AIO_R03/`, `results/AIO_R04/` — the three DMAP
  runs: per-task receipts, logs, per-call model records, fault-injection traces,
  and deliverables.
- `results/Rule_R02/` — the deterministic reference-pipeline records.
- `results/scoring/` — scoring scripts and the per-run/pooled paired counts.
- `results/summaries/` — time, intervention, validation/repair/review tables.
- `results/task_specs/task_specs.csv` — the 24 task specifications.
- `results/SHA256SUMS.txt` — checksums for every file under `results/`.

Step-by-step scoring commands are in [`results/README.md`](results/README.md)
(§6). To verify file integrity:

```bash
cd results && sha256sum -c SHA256SUMS.txt
```

## Provenance and integrity

The benchmark in `results/` was produced by a **sealed build** recorded in
`results/AIO_R02/00_run_manifest/release_lock.json`: Git commit `af03f88f…`
plus 38 files pinned by SHA-256 (release id
`sha256:d79929065c27904530deff05593ff75913e88b6e14e9374af9c8b47871684319`).

The source in this repository is the **cleaned, documented final version** of
that build. The changes relative to the sealed build are limited to: removing
build artifacts (`__pycache__`, `.pyc`); removing one redundant legacy-duplicate
skill (`hla_engineering_legacy`, a byte-for-byte copy of `hla_engineering`);
making three hardcoded host paths in `agent_worker/tools/bio_tools.py`
(the optional, out-of-scope HDOCK docking helper) environment-configurable; and
adding documentation. No workflow logic exercised by the benchmark was changed.
The per-file hashes in `release_lock.json` identify the exact bytes used for the
reported runs, and the benchmark results are scored from the recorded run
outputs under `results/`, independent of any later edits.

## Redactions, license, and third parties

- **Redactions:** one proprietary binary (MGI's `mgi_alphatool` SDK wheel) is
  withheld. See [`REDACTIONS.md`](REDACTIONS.md).
- **License:** DMAP's own code is released under the **PolyForm Noncommercial
  License 1.0.0** — free for noncommercial/academic use; commercial use is not
  granted. Copyright © 2026 Genoria AI. See [`LICENSE.md`](LICENSE.md).
- **Third-party components** keep their own licenses (Primerize: MIT; OMEGA:
  GPL-3.0, invoked as a separate CLI). See
  [`THIRD_PARTY_LICENSES.md`](THIRD_PARTY_LICENSES.md).

## Citation

If you use DMAP, please cite *"Flexible DNA Assembly Automation Using Large
Language Model–Powered Agents."* (Full citation to be added on publication.)

