"""Isolate Langfuse tracing context for each `Run`.

Each `_execute_run` receives an independent `CallbackHandler` and metadata
dictionary that injects `session_id`, `user_id`, and tags through
`config["metadata"]`.

In Langfuse v3, per-run context travels through LangChain config metadata using
special keys including `langfuse_session_id`, `langfuse_user_id`,
`langfuse_tags`。
"""

from typing import Any
import os

from dotenv import load_dotenv
from loguru import logger

load_dotenv()  # Load LANGFUSE_* variables from .env before SDK initialization.

# Langfuse is optional; degrade silently when it is not configured.
_langfuse_available = False
_langfuse_enabled = os.getenv("LANGFUSE_ENABLED", "").lower() == "true"

try:
    if _langfuse_enabled:
        from langfuse.langchain import CallbackHandler

        _langfuse_available = True
    else:
        logger.info("[langfuse] tracing disabled; set LANGFUSE_ENABLED=true to enable")
except ImportError:
    logger.info("[langfuse] langfuse package not installed, tracing disabled")


def create_run_langfuse_handler(
    *,
    run_id: str,
    session_id: str,
    user_id: str,
    goal: str,
    state_metadata: dict[str, Any] | None = None,
):
    """Create the Langfuse handler and metadata for one `Run`.

    Returns:
        A `(handler, metadata_dict, trace_name)` tuple. `handler` is `None`
        when Langfuse is not configured.

    Notes:
        In Langfuse v3, session and user context is set through `langfuse_*`
        keys in `config["metadata"]`, not through `CallbackHandler` constructor
        arguments.
    """
    if not _langfuse_available:
        return None, {}, "bio-agent"

    try:
        handler = CallbackHandler(update_trace=True)
        session_short = session_id[:8]
        run_short = run_id[:8]
        trace_name = f"bio-agent:{session_short}:{run_short}"
        metadata = {
            "langfuse_session_id": session_id,
            "langfuse_user_id": user_id,
            "langfuse_tags": [
                "bio-agent",
                f"session:{session_short}",
                f"run:{run_short}",
            ],
            "session_id": session_id,
            "run_id": run_id,
            "conversation_url": f"/c/{session_id}",
            "goal": (goal or "")[:500],
        }
        if state_metadata:
            metadata.update(state_metadata)
        logger.debug(
            f"[langfuse] Created per-run handler: run={run_id[:8]}, "
            f"session={session_id[:8]}, user={user_id[:8]}, trace={trace_name}"
        )
        return handler, metadata, trace_name
    except Exception as e:
        # Langfuse SDK initialization failures must not block agent execution.
        logger.warning(f"[langfuse] Failed to create handler, tracing disabled: {e}")
        return None, {}, "bio-agent"


def close_langfuse_handler(handler, *, status_message: str | None = None) -> None:
    """Close open Langfuse observations before an interrupt/terminal return.

    LangGraph interrupt can return control before the root chain span receives
    `on_chain_end`. Langfuse exports spans when they end, so flushing alone is
    not enough for interrupt-waiting runs.
    """
    if not handler:
        return

    detach = getattr(handler, "_detach_observation", None)
    run_ids = list(getattr(handler, "runs", {}).keys())
    for run_id in reversed(run_ids):
        try:
            observation = detach(run_id) if callable(detach) else None
            if observation is None:
                continue
            try:
                observation.update(status_message=status_message)
            except Exception:
                pass
            observation.end()
        except Exception as e:
            logger.debug(f"[langfuse] Failed to close observation: {e}")


def start_langfuse_run_context(
    *,
    trace_name: str,
    metadata: dict,
    goal: str,
):
    """Start an explicit run-level trace context.

    The Langfuse LangChain callback uses OpenTelemetry current context. Keeping
    a deterministic parent span per run prevents consecutive worker runs from
    accidentally reusing the previous trace context.
    """
    if not _langfuse_available:
        return None

    try:
        from langfuse import get_client

        client = get_client()
        trace_id = client.create_trace_id(seed=str(metadata.get("run_id", trace_name)))
        context_manager = client.start_as_current_span(
            trace_context={"trace_id": trace_id},
            name=trace_name,
            input=compact_langfuse_trace_input(goal=goal, metadata=metadata),
            metadata=metadata,
            end_on_exit=True,
        )
        span = context_manager.__enter__()
        client.update_current_trace(
            name=trace_name,
            user_id=metadata.get("langfuse_user_id"),
            session_id=metadata.get("langfuse_session_id"),
            tags=metadata.get("langfuse_tags"),
            input=compact_langfuse_trace_input(goal=goal, metadata=metadata),
            metadata=metadata,
        )
        logger.debug(f"[langfuse] Started run trace context: {trace_name} {trace_id}")
        return {
            "context_manager": context_manager,
            "span": span,
            "trace_id": trace_id,
        }
    except Exception as e:
        logger.debug(f"[langfuse] Failed to start run trace context: {e}")
        return None


def close_langfuse_run_context(
    run_context,
    *,
    status_message: str | None = None,
    output=None,
) -> None:
    """Close the explicit run-level trace context."""
    if not run_context:
        return

    try:
        span = run_context.get("span")
        if span is not None:
            try:
                span.update(status_message=status_message, output=output)
            except Exception:
                pass

        context_manager = run_context.get("context_manager")
        if context_manager is not None:
            context_manager.__exit__(None, None, None)
    except Exception as e:
        logger.debug(f"[langfuse] Failed to close run trace context: {e}")


def compact_langfuse_state_metadata(
    state_values: dict[str, Any] | None,
    *,
    fallback_goal: str = "",
    is_resume: bool | None = None,
    resume_value: Any = None,
) -> dict[str, Any]:
    """Build small trace metadata from checkpoint state.

    Langfuse should make a run searchable by session/run/goal/phase without
    dumping the entire checkpoint into metadata. The full checkpoint remains
    available through normal trace output when enabled.
    """

    values = state_values if isinstance(state_values, dict) else {}
    todos = values.get("todos") if isinstance(values.get("todos"), list) else []
    phase_plan = values.get("phase_plan") if isinstance(values.get("phase_plan"), list) else []
    current_todo_id = values.get("current_todo")
    active_phase = values.get("active_phase")
    current_todo = _find_todo(todos, current_todo_id)
    active_phase_item = _find_phase(phase_plan, active_phase)
    goal = str(values.get("goal") or fallback_goal or "")

    metadata: dict[str, Any] = {
        "goal": goal[:500],
        "goal_present": bool(goal.strip()),
        "is_resume": bool(is_resume),
        "resume_value": _compact_scalar(resume_value),
        "intent": _compact_scalar(values.get("intent")),
        "routing_mode": _compact_scalar(values.get("routing_mode")),
        "plan_action": _compact_scalar(
            values.get("plan_action")
            or (current_todo or {}).get("plan_action")
            or (active_phase_item or {}).get("plan_action")
        ),
        "current_todo": _compact_scalar(current_todo_id),
        "active_phase": _compact_scalar(active_phase),
        "workflow_name": _compact_scalar(
            values.get("workflow_name")
            or values.get("active_workflow")
            or (current_todo or {}).get("workflow")
            or (active_phase_item or {}).get("workflow_name")
        ),
        "todos_count": len(todos),
        "phase_plan_count": len(phase_plan),
    }

    biosafety = values.get("biosafety") if isinstance(values.get("biosafety"), dict) else {}
    if biosafety:
        metadata.update(
            {
                "biosafety_risk_level": _compact_scalar(biosafety.get("risk_level")),
                "biosafety_risk_source": _compact_scalar(biosafety.get("risk_source")),
                "biosafety_risk_category": _compact_scalar(
                    biosafety.get("risk_category")
                ),
                "biosafety_requires_confirmation": bool(
                    biosafety.get("requires_confirmation")
                ),
                "biosafety_confirmed": bool(biosafety.get("confirmed")),
                "biosafety_blocked_action": _compact_scalar(
                    biosafety.get("blocked_action")
                ),
                "biosafety_risk_reasons": _compact_scalar(
                    "; ".join(str(item) for item in biosafety.get("risk_reasons") or []),
                    max_chars=240,
                ),
            }
        )

    if current_todo:
        metadata.update(
            {
                "current_todo_name": _compact_scalar(current_todo.get("name")),
                "current_todo_status": _compact_scalar(current_todo.get("status")),
                "current_todo_stage_skill": _compact_scalar(current_todo.get("stage_skill")),
                "current_todo_validation_status": _compact_scalar(
                    current_todo.get("validation_status")
                ),
            }
        )
    if active_phase_item:
        metadata.update(
            {
                "active_phase_name": _compact_scalar(active_phase_item.get("phase_name")),
                "active_phase_index": active_phase_item.get("phase_index"),
                "active_phase_total": active_phase_item.get("phase_total"),
                "active_phase_status": _compact_scalar(active_phase_item.get("phase_status")),
                "active_phase_stage_skill": _compact_scalar(active_phase_item.get("stage_skill")),
                "active_phase_validation_status": _compact_scalar(
                    active_phase_item.get("validation_status")
                ),
            }
        )

    dbtl = values.get("dbtl_memory") if isinstance(values.get("dbtl_memory"), dict) else {}
    latest = dbtl.get("latest") if isinstance(dbtl.get("latest"), dict) else {}
    if current_todo_id and isinstance(latest, dict):
        latest_slot = latest.get(str(current_todo_id))
        if isinstance(latest_slot, dict):
            metadata["dbtl_latest_status"] = _compact_scalar(latest_slot.get("status"))
            metadata["dbtl_latest_summary"] = _compact_scalar(
                latest_slot.get("summary"),
                max_chars=240,
            )

    return {key: value for key, value in metadata.items() if value not in (None, "")}


def compact_langfuse_trace_input(*, goal: str, metadata: dict[str, Any]) -> dict[str, Any]:
    """Return searchable run input without copying large checkpoint fields."""

    keys = (
        "goal",
        "is_resume",
        "resume_value",
        "intent",
        "routing_mode",
        "workflow_name",
        "current_todo",
        "current_todo_name",
        "active_phase",
        "active_phase_name",
        "active_phase_index",
        "active_phase_total",
        "dbtl_latest_status",
    )
    payload = {"goal": goal or metadata.get("goal") or ""}
    for key in keys:
        if key in metadata:
            payload[key] = metadata[key]
    return payload


def compact_langfuse_trace_output(
    *,
    status: str,
    state_values: dict[str, Any] | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """Return compact terminal trace output for explicit run span."""

    metadata = compact_langfuse_state_metadata(state_values)
    payload = {"status": status, **metadata}
    if error:
        payload["error"] = _compact_scalar(error, max_chars=500)
    return payload


def _find_todo(todos: list[Any], todo_id: Any) -> dict[str, Any] | None:
    if todo_id is None:
        return None
    for item in todos:
        if isinstance(item, dict) and str(item.get("id")) == str(todo_id):
            return item
    return None


def _find_phase(phases: list[Any], phase_id: Any) -> dict[str, Any] | None:
    if phase_id is None:
        return None
    for item in phases:
        if isinstance(item, dict) and str(item.get("phase_id")) == str(phase_id):
            return item
    return None


def _compact_scalar(value: Any, *, max_chars: int = 160) -> Any:
    if value is None:
        return None
    if isinstance(value, (int, float, bool)):
        return value
    text = str(value)
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}..."


def flush_langfuse():
    """Flush all pending Langfuse events to the service.

    Call at the end of each `Run` to minimize tracing-event loss.
    """
    if not _langfuse_available:
        return

    try:
        from langfuse import get_client
        client = get_client()
        client.flush()
    except Exception as e:
        logger.debug(f"[langfuse] Flush failed (non-critical): {e}")
