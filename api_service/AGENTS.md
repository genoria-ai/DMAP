# API Service AGENTS

This file applies to `api_service/` and its subdirectories.

## What This Area Owns

- FastAPI routes
- auth and ownership checks
- session CRUD
- run creation, stop, resume, status queries
- SSE relay from Redis stream
- history replay
- file and artifact proxy APIs
- external API endpoints

## Route Design Rule

Routes should stay thin. Business logic belongs in `service/` unless the code is truly request-shape glue.

## Read First In This Subtree

- `main.py`
- `api/main.py`
- `service/run_orchestrator.py`
- `service/history.py`
- the route file you are changing

## API Invariants

- ownership must be enforced on externally reachable data reads and writes
- SSE payloads should mirror worker events rather than inventing a second protocol
- internal chat routes and external `/runs` API should share run-orchestration behavior where possible
- file access should proxy through backend APIs, not hand browsers raw storage details by accident

## High-Risk Files

- `service/run_orchestrator.py`
  Central run lifecycle orchestration.
- `service/history.py`
  Replay logic and ordering assumptions.
- `api/routes/message.py`
  Browser chat stream behavior.
- `api/routes/runs.py`
  External API contract.
- `api/routes/files.py` and `api/routes/artifacts.py`
  Storage exposure surface.

## Editing Rules

- If you change a route response shape, inspect the frontend or API clients that parse it.
- If you change resumability rules, keep `RunStatus` semantics aligned with worker behavior.
- If you change SSE encoding or replay, verify both live stream and history paths.
- If you move logic out of routes, preserve auth and session ownership checks.

## Validation

- route changes: exercise the affected endpoint directly
- lifecycle changes: create, stop, resume, and reconnect streams as relevant
- storage changes: list and fetch at least one file or artifact through the API
