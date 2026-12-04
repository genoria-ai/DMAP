"""Scheduler node that selects the next pending Todo."""

from typing import List
from langchain_core.runnables import RunnableConfig
from contracts.state import AgentState, Step
from agent_worker.dbtl_memory import render_dbtl_memory_context
from agent_worker.guards.cancel import raise_if_run_cancelled
from agent_worker.i18n import t as i18n_t
from agent_worker.identifier_source_handoff import identifier_source_handoff
from agent_worker.nodes.phase_state import activate_next_todo_phase


async def select_next_todo_node(state: AgentState, config: RunnableConfig) -> dict:
    """Select the next pending Todo and attach upstream execution context.

    Returns:
        Updated ``todos`` and ``current_todo`` plus a scheduler step when a
        Todo is selected; otherwise an empty dictionary when no work remains.
    """
    await raise_if_run_cancelled(config)
    if state.get("current_todo") is not None:
        return {}

    phase_patch = activate_next_todo_phase(state)
    phase_patch["automatic_phase_continuation"] = False
    todos = phase_patch["todos"]
    current_id = phase_patch.get("current_todo")
    if current_id is None:
        return phase_patch

    next_todo = next((t for t in todos if t.get("id") == current_id), None)
    if next_todo is None:
        return phase_patch

    # Attach a compact dependency handoff so the executor can consume the key
    # outputs of completed work without rescanning every historical step.
    completed = [t for t in todos if t["status"] == "done"]

    if completed:
        last_done = completed[-1]
        next_todo["input"] = last_done.get("result") or ""
        cited_identifiers = identifier_source_handoff(state, config, next_todo)
        dep_lines = [cited_identifiers] if cited_identifiers else []
        for t in completed:
            desc_short = t["description"][:100]
            result_short = (t.get("result") or "")[:300]
            dep_lines.append(f"[Todo {t['id']}] {desc_short}\n  Result: {result_short}")
        dbtl_context = render_dbtl_memory_context(
            state.get("dbtl_memory"),
            focus_todo_id=current_id,
            max_todos=8,
            max_attempts_per_todo=1,
            max_chars=5000,
        )
        if dbtl_context:
            dep_lines.append(dbtl_context)
        next_todo["dependencies"] = "\n".join(dep_lines)
    else:
        dbtl_context = render_dbtl_memory_context(
            state.get("dbtl_memory"),
            focus_todo_id=current_id,
            max_todos=4,
            max_attempts_per_todo=1,
            max_chars=3000,
        )
        if dbtl_context:
            next_todo["dependencies"] = dbtl_context

    # Record scheduling as a completed step so the UI can show task boundaries.
    steps: List[Step] = list(state.get("steps") or [])
    steps.append(
        {
            "thought_title": i18n_t(
                "task.start",
                str(state.get("response_language") or "zh"),
                name=next_todo.get("name", ""),
            ),
            "thought_detail": "",
            "status": "done",
            "result_summary": None,
            "todo_id": current_id,
            "search_links": None,
            "tool_runs": [],
        }
    )

    return {
        "todos": todos,
        "current_todo": current_id,
        "active_phase": phase_patch.get("active_phase"),
        "phase_plan": phase_patch.get("phase_plan", []),
        "steps": steps,
        "automatic_phase_continuation": False,
    }
