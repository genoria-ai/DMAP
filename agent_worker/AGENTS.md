# Agent Worker AGENTS

This file applies to `agent_worker/` and its subdirectories.

## What This Area Owns

- Redis queue consumption
- LangGraph construction and node execution
- event emission to Redis stream and Postgres
- run finalization
- sandbox and tool execution
- skill lookup

## Read First In This Subtree

- `graph.py`
- `routes.py`
- `main.py`
- `event_dispatcher.py`
- `run_finalizer.py`
- the specific node files you are changing

## Worker Invariants

- the worker is stateless between dequeues except for process-local caches and compiled graph objects
- `RunRequest` comes from Redis list `queue:agent_runs`
- run claiming is DB-based and status-driven, not in-memory task ownership
- `interrupt()` relies on Postgres checkpoint state, not suspended Python frames
- visible behavior must be emitted as events; silent state changes are usually wrong for this product

## High-Risk Files

- `graph.py`
  Topology and checkpoints.
- `routes.py`
  Branch correctness after each node.
- `nodes/human_review.py`
  Interrupt semantics.
- `nodes/tools.py`
  Tool execution, expert-review interrupt, workspace sync.
- `event_dispatcher.py`
  Translation from graph state to UI-visible events.
- `main.py`
  Claim, execute, resume, error, and shutdown behavior.

## Editing Rules

- When changing a node, check which `AgentState` keys it reads and writes.
- When changing graph edges, also inspect node side effects that used to happen on the old path.
- If you add or rename an event, update both `event_dispatcher.py` and the shared contracts.
- If tool output shape changes, inspect frontend consumption and event history replay.
- Keep artifact sync behavior intact when bypassing `todo_agent` or `tools`.

## Validation

- graph-related changes: start the worker and verify the changed route executes
- interrupt changes: verify `interrupt_waiting` and resume path
- tool changes: run at least one tool path end to end
- finalization changes: verify terminal status, `stream_end`, and artifact flush behavior
