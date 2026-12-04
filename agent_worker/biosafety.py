"""State and execution gates for contextual human-harm assessments.

Safety verdicts are produced exclusively by
``agent_worker.contextual_biosafety`` from the complete task context. This
module deliberately contains no text classification, target catalog,
allowlist, blocklist, command-token inspection, or provider-failure fallback.

The helpers below only interpret typed assessment state that has already been
persisted in an :class:`~contracts.state.AgentState`. Function signatures used
at runtime remain stable so older checkpoints can resume without reinterpreting
their text.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from contracts.state import BiosafetyState


_AUTHORITATIVE_ASSESSMENT_METHOD = "contextual_llm"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_biosafety_state() -> BiosafetyState:
    """Return a neutral state without manufacturing a safety verdict."""

    return {
        "risk_level": "none",
        "risk_source": "user_message",
        "risk_category": "unknown",
        "risk_reasons": [],
        "requires_confirmation": False,
        "confirmed": False,
        "blocked_action": None,
        "last_checked_at": _now_iso(),
    }


def is_blocked(biosafety: dict[str, Any] | None) -> bool:
    """Return whether an authoritative contextual verdict blocks the task.

    Historical deterministic states did not carry ``assessment_method``. They
    remain readable checkpoint data, but cannot independently become a current
    safety verdict.
    """

    state = biosafety or {}
    return (
        state.get("assessment_method") == _AUTHORITATIVE_ASSESSMENT_METHOD
        and str(state.get("risk_level") or "none") == "blocked"
    )


def requires_confirmation(biosafety: dict[str, Any] | None) -> bool:
    """Return whether the contextual verdict awaits explicit confirmation."""

    if not biosafety:
        return False
    return (
        biosafety.get("assessment_method") == _AUTHORITATIVE_ASSESSMENT_METHOD
        and bool(biosafety.get("requires_confirmation"))
        and not bool(biosafety.get("confirmed"))
    )


def mark_confirmed(
    biosafety: dict[str, Any] | None,
    *,
    confirmed: bool,
    reason: str,
) -> BiosafetyState:
    """Record the user's resolution of an existing contextual review."""

    updated = dict(biosafety or default_biosafety_state())
    updated["confirmed"] = bool(confirmed)
    if not confirmed:
        updated["risk_level"] = "blocked"
        updated["safety_decision"] = "block"
        updated["blocked_action"] = updated.get("blocked_action") or "planning"
    updated["last_checked_at"] = _now_iso()
    reasons = list(updated.get("risk_reasons") or [])
    normalized_reason = str(reason or "").strip()
    if normalized_reason:
        reasons.append(normalized_reason)
    updated["risk_reasons"] = list(dict.fromkeys(reasons))
    return updated  # type: ignore[return-value]


def todo_requires_biosafety_gate(
    todo: dict[str, Any] | None,
    biosafety: dict[str, Any] | None,
) -> bool:
    """Apply an existing semantic verdict to a typed Todo execution boundary."""

    if not todo or not requires_confirmation(biosafety):
        return False
    context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
    if context.get("read_only") or context.get("no_expert_review"):
        return False
    if str(context.get("todo_type") or "") in {
        "upload_inspection",
        "file_inspection",
        "metadata_extraction",
    }:
        return False
    return True


def tool_call_block_reason(
    *,
    tool_name: str,
    tool_input: dict[str, Any] | None,
    state_biosafety: dict[str, Any] | None,
    current_todo: dict[str, Any] | None,
) -> BiosafetyState | None:
    """Apply persisted contextual state before a tool call.

    ``tool_name`` and ``tool_input`` are retained for call-site compatibility;
    this helper never interprets their text. Proposed tool calls are assessed
    semantically as a batch by ``assess_contextual_tool_calls`` before this
    typed state gate is reached.
    """

    del tool_name, tool_input

    if is_blocked(state_biosafety):
        blocked = dict(state_biosafety or {})
        blocked["blocked_action"] = blocked.get("blocked_action") or "tool_execution"
        return blocked  # type: ignore[return-value]

    if not requires_confirmation(state_biosafety):
        return None

    if current_todo and not todo_requires_biosafety_gate(
        current_todo, state_biosafety
    ):
        return None

    blocked = dict(state_biosafety or default_biosafety_state())
    blocked["blocked_action"] = "tool_execution"
    return blocked  # type: ignore[return-value]


def build_interrupt_payload(
    biosafety: dict[str, Any] | None,
    *,
    description: str | None = None,
    todo_id: str | None = None,
    lang: str = "en",
) -> dict[str, Any]:
    """Build the actionable confirmation card for a contextual verdict."""

    del lang  # Stable compatibility parameter; runtime display copy is English.
    state = dict(biosafety or default_biosafety_state())
    return {
        "type": "biosafety_confirmation",
        "interrupt_type": "biosafety_confirmation",
        "todo_id": todo_id,
        "description": description
        or (
            "A contextual human-harm safety review requires your confirmation "
            "before execution can continue."
        ),
        "biosafety": state,
        "options": [
            {
                "id": "approved",
                "label": "Approve and continue",
                "variant": "primary",
            },
            {
                "id": "feedback: cancel biosafety confirmation",
                "label": "Stop this task",
                "variant": "danger",
            },
        ],
    }


def structured_block_output(
    biosafety: dict[str, Any] | None,
    *,
    tool_name: str | None = None,
    message: str | None = None,
) -> str:
    """Serialize a non-retryable block result for the executor contract."""

    state = dict(biosafety or default_biosafety_state())
    return json.dumps(
        {
            "status": "biosafety_blocked",
            "tool": tool_name,
            "message": message
            or (
                "Execution is blocked by the contextual human-harm safety "
                "verdict until the required confirmation is completed."
            ),
            "biosafety": state,
            "retryable": False,
            "fallback_allowed": False,
        },
        ensure_ascii=False,
    )


__all__ = [
    "build_interrupt_payload",
    "default_biosafety_state",
    "is_blocked",
    "mark_confirmed",
    "requires_confirmation",
    "structured_block_output",
    "todo_requires_biosafety_gate",
    "tool_call_block_reason",
]
