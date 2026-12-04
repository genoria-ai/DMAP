"""Pure routing helpers for LangGraph edges.

These functions only read the checkpointed `AgentState` and select the next
node. They must remain side-effect free so graph control flow stays easy to
reason about and test.
"""

from typing import Any, Literal

from loguru import logger
from langchain_core.messages import HumanMessage

from contracts.state import AgentState, Step
from agent_worker.review_decision import review_decision_is_approved
from agent_worker.biosafety import (
    is_blocked as biosafety_is_blocked,
    requires_confirmation as biosafety_requires_confirmation,
)
from agent_worker.lab_automation_progression import (
    pending_gene_assembly_automation_entry,
    pending_lab_automation_transition,
)
from agent_worker.legacy_self_load_handoff import (
    validate_legacy_self_load_handoff_binding,
)
from agent_worker.skill_execution_contract import (
    standalone_sequence_search_contract_supports_todo,
)
from agent_worker.tool_policy import (
    declared_tool_names,
    execution_contracts_for_todo,
    ordered_todo_skill_names,
)


def _has_running_tool(step: Step) -> bool:
    """Return whether the current step still has an unfinished tool call."""

    runs = step.get("tool_runs") or []
    return any(r.get("status") == "running" for r in runs)


def _review_output_is_approved(
    output: Any,
    *,
    review_card: dict[str, Any] | None = None,
) -> bool:
    """Validate an approval against the exact card stored on the tool run."""

    return review_decision_is_approved(output, review_card=review_card)


def _has_pending_clarification(state: AgentState) -> bool:
    clarification = state.get("clarification") or {}
    return bool(clarification.get("questions"))


def _has_reviewable_plan(state: AgentState) -> bool:
    return any(
        isinstance(todo, dict)
        and str(todo.get("status") or "") in {"planned", "pending", "running"}
        for todo in state.get("todos") or []
    )


def _plan_skips_review(state: AgentState) -> bool:
    todos = [
        todo
        for todo in state.get("todos") or []
        if isinstance(todo, dict)
        and str(todo.get("status") or "") in {"planned", "pending", "running"}
    ]
    if not todos:
        return False
    if len(todos) != 1 and any(
        isinstance(todo.get("context"), dict)
        and todo["context"].get("todo_type") == "sequence_search"
        for todo in todos
    ):
        return False

    def _todo_skips_review(todo: dict[str, Any]) -> bool:
        context = todo.get("context") or {}
        if not bool(context.get("skip_plan_review")):
            return False
        if (
            context.get("todo_type") == "sequence_search"
            and bool(context.get("read_only"))
            and bool(context.get("search_only"))
            and bool(context.get("no_expert_review"))
        ):
            # Only the normalized Planner path may activate this shortcut.
            # Raw checkpoint flags are not execution authority: the Todo must
            # also carry the concrete tool materialized from its installed
            # Skill contract.  This keeps forged/stale skip flags from hiding
            # an unsupported owner or an exact-accession binding failure.
            if "run_command" not in declared_tool_names(todo):
                return False
            selected_skills = ordered_todo_skill_names(todo)
            if len(selected_skills) != 1:
                return False
            active_contracts = [
                contract
                for contract in execution_contracts_for_todo(todo)
                if isinstance(contract.get("run_command"), dict)
                and standalone_sequence_search_contract_supports_todo(
                    contract["run_command"],
                    todo=todo,
                )
            ]
            return (
                len(active_contracts) == 1
                and active_contracts[0].get("skill_name")
                == selected_skills[0]
            )
        # Compatibility only: a checkpoint may already contain the removed
        # standalone self-load Todo. Fresh plans have no producer for it.
        legacy_build, _legacy_error = validate_legacy_self_load_handoff_binding(
            state,
            todo,
        )
        return legacy_build is not None

    return all(
        isinstance(todo, dict) and _todo_skips_review(todo)
        for todo in todos
    )


def _upload_inspection_needs_replan(state: AgentState) -> bool:
    """Rebind the first sequence phase after upload semantics are materialized.

    The initial upload plan is allowed to contain an inspection Todo before an
    ``input_inventory.v2`` exists.  Once that Todo finishes, a previously
    planned sequence phase must not execute its public-provider fallback: the
    next Planner turn can now bind the hash/producer-verified upload inventory.
    """

    current_id = str(state.get("current_todo") or "").strip()
    if not current_id:
        return False
    current = next(
        (
            todo
            for todo in state.get("todos") or []
            if isinstance(todo, dict) and str(todo.get("id") or "") == current_id
        ),
        None,
    )
    if current is None:
        return False
    context = current.get("context") if isinstance(current.get("context"), dict) else {}
    from agent_worker.uploaded_identity_handoff import is_flat_identity_todo
    if (
        str(context.get("phase_id") or current.get("phase_id") or "") != "sequence-identity:multisource"
        and not is_flat_identity_todo(current)
    ):
        return False
    from agent_worker.uploaded_identity_handoff import uploaded_target_binding_required
    if not uploaded_target_binding_required(state, current):
        return False
    inspection_done = any(
        isinstance(todo, dict)
        and str(todo.get("todo_type") or (todo.get("context") or {}).get("todo_type") or "")
        == "upload_inspection"
        and str(todo.get("status") or "") == "done"
        for todo in state.get("todos") or []
    )
    return inspection_done


def route_from_planner(state: AgentState) -> str:
    """Select the route after `planner_agent`.

    Planner-triggered tool calls remain in the planner loop. Otherwise, control
    must cross the review boundary before todo execution may begin.
    """
    logger.info("[route_from_planner] >>> ENTER")
    if not state["steps"]:
        logger.info("[route_from_planner] No steps, returning 'planner_agent'")
        return "planner_agent"

    last = state["steps"][-1]
    result_summary = last.get("result_summary")
    logger.debug(f"[route_from_planner] last step result_summary: {result_summary}")

    if _has_running_tool(last):
        logger.info("[route_from_planner] <<< EXIT, returning 'planner_tools'")
        return "planner_tools"

    if biosafety_is_blocked(state.get("biosafety")):
        logger.info("[route_from_planner] <<< EXIT, returning 'select_next_todo' for biosafety block")
        return "select_next_todo"

    if _has_pending_clarification(state):
        logger.info("[route_from_planner] <<< EXIT, returning 'wait_for_review'")
        return "wait_for_review"

    if biosafety_requires_confirmation(state.get("biosafety")):
        logger.info("[route_from_planner] <<< EXIT, returning 'wait_for_review' for biosafety")
        return "wait_for_review"

    if last.get("_planner_incomplete") is True:
        logger.warning(
            "[route_from_planner] Planner output was incomplete; returning to "
            "planner regeneration instead of reviewing historical Todos"
        )
        return "planner_agent"

    if _plan_skips_review(state):
        logger.info("[route_from_planner] <<< EXIT, returning 'select_next_todo' for plan with skip_plan_review")
        return "select_next_todo"

    if state.get("automatic_phase_continuation") is True:
        logger.info(
            "[route_from_planner] <<< EXIT, returning 'select_next_todo' for "
            "deterministic automation phase continuation"
        )
        return "select_next_todo"

    if _has_reviewable_plan(state):
        logger.info("[route_from_planner] <<< EXIT, returning 'wait_for_review'")
        return "wait_for_review"

    logger.warning(
        "[route_from_planner] Planner produced neither running tool, "
        "clarification, nor todos; returning 'planner_agent' for regeneration"
    )
    return "planner_agent"


def route_after_review(
    state: AgentState,
) -> Literal["planner_agent", "select_next_todo"]:
    """Select the route after the human-review boundary.

    Returns:
        Literal["planner_agent", "select_next_todo"]: Return to the planner
        when the user supplied feedback; otherwise continue to execution.
    """
    messages = state.get("messages", [])
    if messages and isinstance(messages[-1], HumanMessage):
        last_msg = messages[-1]
        content = last_msg.content
        if isinstance(content, str) and content.startswith("User Feedback:"):
            return "planner_agent"
    return "select_next_todo"


def route_after_select_todo(state: AgentState) -> str:
    """Select the route after the scheduler chooses the next todo."""
    if state["current_todo"] is not None:
        if _upload_inspection_needs_replan(state):
            logger.info(
                "[route_after_select_todo] upload inspection completed; "
                "rebinding the next sequence phase through planner"
            )
            return "planner_agent"
        return "todo_agent"

    if pending_lab_automation_transition(state) is not None:
        logger.info(
            "[route_after_select_todo] Approved automation endpoint is not "
            "reached; returning to the planner for the direct next phase"
        )
        return "planner_agent"

    if pending_gene_assembly_automation_entry(state) is not None:
        logger.info(
            "[route_after_select_todo] Approved full-scope gene order is "
            "entering the canonical AlphaTool preparation chain"
        )
        return "planner_agent"

    return "summarize"


def route_after_tools(state: AgentState) -> str:
    """Select the route after the tool-execution node.

    Mixed tool batches checkpoint completed ordinary tools first. Only while
    `request_expert_review` remains running does the graph loop back to `tools`,
    allowing the interrupt to occur in the next replayable node invocation. An
    approved expert review alone skips the next executor LLM call; all other
    tool results return to `todo_agent`.
    """
    if _has_pending_clarification(state):
        return "wait_for_review"

    repair_request = state.get("review_repair_request")
    if (
        isinstance(repair_request, dict)
        and repair_request.get("status") == "pending_planner_revision"
    ):
        logger.info(
            "[route_after_tools] rejected review findings require a "
            "Planner-authored same-phase revision"
        )
        return "planner_agent"

    if state.get("current_todo") is None:
        return "select_next_todo"

    if not state["steps"]:
        return "todo_agent"

    last = state["steps"][-1]
    tool_runs = last.get("tool_runs") or []

    if isinstance(last.get("_pending_tool_review"), dict):
        logger.info(
            "[route_after_tools] checkpointed tool-level review remains "
            "→ tools (checkpoint barrier)"
        )
        return "tools"

    running_runs = [run for run in tool_runs if run.get("status") == "running"]
    if (
        running_runs
        and all(
            run.get("name") == "request_expert_review" for run in running_runs
        )
        and all(
            run.get("status") in {"done", "running"} for run in tool_runs
        )
    ):
        logger.info(
            "[route_after_tools] only expert_review remains running "
            "→ tools (checkpoint barrier)"
        )
        return "tools"

    for run in tool_runs:
        if run.get("name") == "request_expert_review" and run.get("status") == "done":
            output = run.get("output", "")
            review_card = run.get("input")
            review_card = review_card if isinstance(review_card, dict) else None
            if _review_output_is_approved(output, review_card=review_card):
                logger.info("[route_after_tools] expert_review approved → select_next_todo (skip LLM)")
                return "select_next_todo"
            else:
                logger.info(f"[route_after_tools] expert_review not approved ({output[:50]}) → todo_agent")
                return "todo_agent"

    return "todo_agent"


def route_from_todo_agent(state: AgentState) -> str:
    """Select the route after the executor node.

    A step with tool calls proceeds to `tools`; once the executor reaches a
    completed decision, control returns to the scheduler.
    """
    if not state["steps"]:
        return "todo_agent"

    last = state["steps"][-1]
    if _has_running_tool(last):
        return "tools"
    return "select_next_todo"


def route_from_router(state: AgentState) -> str:
    """Enter the task or chat flow based on the intent classification."""

    if biosafety_is_blocked(state.get("biosafety")) or biosafety_requires_confirmation(
        state.get("biosafety")
    ):
        return "planner_agent"

    if state.get("intent") == "TASK":
        return "planner_agent"
    return "chat"
