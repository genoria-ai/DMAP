"""Helpers for the DBTL memory state capsule.

This module only owns the in-checkpoint data shape. Runtime capture, context
injection, review gating, and retry control are layered on in later stages.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from typing import Any, Iterable, MutableMapping

from contracts.state import (
    DBTLAttemptRecord,
    DBTLMemory,
    DBTLMemorySlot,
    DBTLMetricTrendSummary,
    DBTLTaskFrame,
)


DBTL_MEMORY_SCHEMA_VERSION = "1.0"
DEFAULT_CONTEXT_MAX_CHARS = 8000
DEFAULT_TEXT_FIELD_MAX_CHARS = 500


def _positive_int_env(name: str, default: int) -> int:
    """Return a positive operational budget without weakening the hard bound."""

    try:
        return max(1, int(os.getenv(name, "").strip() or default))
    except ValueError:
        return default


DEFAULT_MAX_ITERATIONS_PER_TODO = _positive_int_env(
    "DBTL_MAX_ITERATIONS_PER_TODO", 30
)
_ITERABLE_STATUSES = {"warn", "fail", "error", "unknown"}
_REVIEW_READY_STATUSES = {"pass", "requires_input", "requires_review"}
# STICKY readiness (carried by best_status across iterations) must NOT include
# requires_input: "needs input" is a transient blocked state, not a good artifact.
# Once input is provided and the todo resumes iterating (latest_status fail/warn,
# budget remaining), a PAST requires_input must not force the review gate to fire on
# a still-failing artifact. requires_input still surfaces when it is the LATEST
# status (via _REVIEW_READY_STATUSES below).
_STICKY_REVIEW_READY_STATUSES = {"pass", "requires_review"}
_NON_ITERATION_TOOLS = {"read_skill_file", "request_expert_review"}
_BUDGET_OPERATION_KINDS = {"validation", "checkpoint"}
_CONTROL_OPERATION_KINDS = {"control", "preparation"}
_TREND_OPERATION_KINDS = {"generation", "validation", "checkpoint", "unknown"}
_TREND_LABELS = {
    "cai": "CAI",
    "cai_score": "CAI",
    "gc": "GC%",
    "gc_content": "GC%",
    "gc_global": "GC%",
    "tm": "Tm",
    "melting_temperature": "Tm",
    "oligo_count": "Oligo count",
    "homopolymer_max": "Longest homopolymer",
    "length": "Length",
    "score": "Score",
}
_TREND_PRIORITY = {
    "cai": 100,
    "cai_score": 100,
    "gc_content": 95,
    "gc": 94,
    "gc_global": 93,
    "tm": 85,
    "melting_temperature": 85,
    "oligo_count": 80,
    "homopolymer_max": 75,
    "length": 70,
    "score": 60,
}


def new_dbtl_memory() -> DBTLMemory:
    """Return an empty DBTL memory capsule with all top-level buckets present."""

    return {
        "schema_version": DBTL_MEMORY_SCHEMA_VERSION,
        "task_frames": {},
        "latest": {},
        "best": {},
        "attempts": {},
        "raw_audit": {},
        "belief_delta": {},
        "stopped_reasons": {},
        "accepted_warnings": {},
        "review_evidence_blocks": {},
    }


def normalize_dbtl_memory(memory: DBTLMemory | None) -> DBTLMemory:
    """Return a complete DBTL memory object without mutating the input."""

    normalized = new_dbtl_memory()
    if not isinstance(memory, dict):
        return normalized

    normalized.update(deepcopy(memory))
    normalized.setdefault("schema_version", DBTL_MEMORY_SCHEMA_VERSION)
    normalized.setdefault("task_frames", {})
    normalized.setdefault("latest", {})
    normalized.setdefault("best", {})
    normalized.setdefault("attempts", {})
    normalized.setdefault("raw_audit", {})
    normalized.setdefault("belief_delta", {})
    normalized.setdefault("stopped_reasons", {})
    normalized.setdefault("accepted_warnings", {})
    normalized.setdefault("review_evidence_blocks", {})
    return normalized


def mark_todo_stopped(
    memory: DBTLMemory | None,
    todo_id: str | None,
    reason: str,
) -> DBTLMemory:
    """Persist a stop reason for a todo so the next iteration short-circuits.

    Mutates the input memory in place (matching `record_attempt` semantics) so
    downstream code that already holds a reference picks up the new state.
    Returns the same memory dict for caller convenience.
    """

    if not isinstance(memory, dict):
        memory = new_dbtl_memory()
    key = str(todo_id or "__unknown__")
    stopped = memory.setdefault("stopped_reasons", {})
    if not isinstance(stopped, dict):
        stopped = {}
        memory["stopped_reasons"] = stopped
    stopped[key] = str(reason)
    return memory  # type: ignore[return-value]


def get_stop_reason(memory: DBTLMemory | None, todo_id: str | None) -> str | None:
    """Return the recorded stop reason for a todo, if any."""

    if not isinstance(memory, dict):
        return None
    stopped = memory.get("stopped_reasons") or {}
    if not isinstance(stopped, dict):
        return None
    key = str(todo_id or "__unknown__")
    value = stopped.get(key)
    return str(value) if value else None


def record_review_evidence_block(
    memory: DBTLMemory | None,
    todo_id: str | None,
    missing_evidence: Iterable[Any],
) -> dict[str, Any]:
    """Record one fail-closed review preflight rejection.

    The counter advances only when the same deterministic missing-evidence
    signature is seen with no intervening substantive tool attempt. Control
    operations such as reading a skill or asking for review are not progress;
    a generation, validation, inspection, or failed checkpoint is progress
    because it supplies a new runtime observation for the next preflight.
    """

    if not isinstance(memory, dict):
        memory = new_dbtl_memory()
    key = str(todo_id or "__unknown__")
    normalized_missing = sorted(
        {
            str(item).strip()
            for item in missing_evidence or []
            if str(item).strip()
        }
    )
    signature_payload = json.dumps(
        normalized_missing,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    signature = "sha256:" + hashlib.sha256(
        signature_payload.encode("utf-8")
    ).hexdigest()

    progress_attempt: dict[str, Any] | None = None
    attempts = (memory.get("attempts") or {}).get(key) or []
    for attempt in reversed(attempts):
        if not isinstance(attempt, dict):
            continue
        tool_name = _attempt_tool_name(attempt)
        operation_kind = _attempt_operation_kind(attempt)
        if (
            tool_name in _NON_ITERATION_TOOLS
            or operation_kind in _CONTROL_OPERATION_KINDS
        ):
            continue
        progress_attempt = attempt
        break

    progress_token = str(
        (progress_attempt or {}).get("attempt_id") or "no_substantive_attempt"
    )
    bucket = memory.setdefault("review_evidence_blocks", {})
    if not isinstance(bucket, dict):
        bucket = {}
        memory["review_evidence_blocks"] = bucket
    previous = bucket.get(key) if isinstance(bucket.get(key), dict) else {}
    repeated_without_progress = bool(
        previous.get("signature") == signature
        and previous.get("progress_token") == progress_token
    )
    count = int(previous.get("count") or 0) + 1 if repeated_without_progress else 1
    record = {
        "signature": signature,
        "missing_evidence": normalized_missing,
        "progress_token": progress_token,
        "count": count,
        "repeated_without_progress": repeated_without_progress,
        "latest_substantive_attempt": (
            {
                "attempt_id": progress_attempt.get("attempt_id"),
                "tool_name": _attempt_tool_name(progress_attempt),
                "operation_kind": _attempt_operation_kind(progress_attempt),
                "status": progress_attempt.get("status"),
                "summary": str(progress_attempt.get("summary") or "")[:500],
            }
            if progress_attempt is not None
            else None
        ),
    }
    bucket[key] = record
    return deepcopy(record)


def record_accepted_warnings(
    memory: DBTLMemory | None,
    todo_id: str | None,
    warnings: Iterable[str],
) -> DBTLMemory:
    """Persist soft warnings a user knowingly accepted when approving a review.

    When an expert review is approved while non-blocking (soft) warnings still
    stand, the warnings must not silently vanish — they are recorded into the
    DBTL trace under ``accepted_warnings`` keyed by todo id, for audit / trace
    consumers. Mutates the input memory in place (matching ``mark_todo_stopped``
    semantics) and returns it for caller convenience.
    """

    if not isinstance(memory, dict):
        memory = new_dbtl_memory()
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in warnings or []:
        text = str(item or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        cleaned.append(text)
    if not cleaned:
        return memory  # type: ignore[return-value]
    key = str(todo_id or "__unknown__")
    bucket = memory.setdefault("accepted_warnings", {})
    if not isinstance(bucket, dict):
        bucket = {}
        memory["accepted_warnings"] = bucket
    existing = bucket.get(key)
    if not isinstance(existing, list):
        existing = []
    for text in cleaned:
        if text not in existing:
            existing.append(text)
    bucket[key] = existing
    return memory  # type: ignore[return-value]


def get_accepted_warnings(
    memory: DBTLMemory | None, todo_id: str | None
) -> list[str]:
    """Return the accepted soft warnings recorded for a todo, if any."""

    if not isinstance(memory, dict):
        return []
    bucket = memory.get("accepted_warnings") or {}
    if not isinstance(bucket, dict):
        return []
    value = bucket.get(str(todo_id or "__unknown__"))
    return [str(v) for v in value] if isinstance(value, list) else []


def ensure_dbtl_memory(state: MutableMapping[str, Any]) -> DBTLMemory:
    """Ensure a mutable AgentState-like mapping has a DBTL memory capsule."""

    memory = normalize_dbtl_memory(state.get("dbtl_memory"))
    state["dbtl_memory"] = memory
    return memory


def upsert_task_frame(
    memory: DBTLMemory,
    *,
    todo: MutableMapping[str, Any] | None,
    goal: str | None = None,
) -> None:
    """Persist the stable task frame for a todo if enough context is available."""

    if not isinstance(todo, dict):
        return

    todo_id = str(todo.get("id") or "").strip()
    if not todo_id:
        return

    frames = memory.setdefault("task_frames", {})
    existing = frames.get(todo_id, {})
    frame: DBTLTaskFrame = {
        **existing,
        "todo_id": todo_id,
        "phase_id": todo.get("phase_id"),
        "stage_skill": todo.get("stage_skill")
        or _first_value(todo.get("skills")),
        "goal": str(
            todo.get("description")
            or todo.get("name")
            or goal
            or ""
        ),
        "upstream_context": todo.get("dependencies") or todo.get("input"),
    }

    context = todo.get("context")
    if isinstance(context, dict):
        user_constraints = context.get("user_constraints")
        rubrics = context.get("rubrics")
        max_iterations = context.get("max_iterations")
        if isinstance(user_constraints, list):
            frame["user_constraints"] = [str(item) for item in user_constraints]
        if isinstance(rubrics, list):
            frame["rubrics"] = [
                item for item in rubrics if isinstance(item, dict)
            ]
        if isinstance(max_iterations, int):
            frame["max_iterations"] = max_iterations

    frames[todo_id] = frame


def record_attempt(memory: DBTLMemory, attempt: DBTLAttemptRecord) -> DBTLMemory:
    """Append an attempt and update latest/best compressed views."""

    todo_id = str(attempt.get("todo_id") or "").strip()
    if not todo_id:
        todo_id = "__unknown__"
        attempt["todo_id"] = todo_id

    attempts = memory.setdefault("attempts", {})
    todo_attempts = attempts.setdefault(todo_id, [])
    if not attempt.get("iteration"):
        attempt["iteration"] = len(todo_attempts) + 1
    if not attempt.get("attempt_id"):
        attempt["attempt_id"] = f"{todo_id}:{attempt['iteration']}"

    todo_attempts.append(deepcopy(attempt))

    if _attempt_updates_signal(attempt):
        latest_slot = _attempt_to_slot(
            attempt,
            selection_reason="latest recorded tool attempt",
        )
        memory.setdefault("latest", {})[todo_id] = latest_slot

        # Stage 2 does not score candidates yet. Only explicit pass can update
        # `best`; warn/fail/error remain visible through latest + attempts.
        if attempt.get("status") == "pass":
            best = memory.setdefault("best", {})
            best[todo_id] = _attempt_to_slot(
                attempt,
                selection_reason="latest passing attempt",
            )

    raw_audit_id = attempt.get("raw_audit_id")
    if raw_audit_id:
        artifact_paths = [
            str(item.get("path"))
            for item in attempt.get("artifacts", [])
            if isinstance(item, dict) and item.get("path")
        ]
        memory.setdefault("raw_audit", {})[raw_audit_id] = {
            "audit_id": raw_audit_id,
            "todo_id": todo_id,
            "attempt_id": attempt.get("attempt_id"),
            "event_ids": [],
            "tool_run_ids": [str(attempt.get("attempt_id"))],
            "artifact_paths": artifact_paths,
        }

    return memory


def next_iteration(memory: DBTLMemory, todo_id: str | None) -> int:
    """Return the next 1-based validation/checkpoint iteration for a todo."""

    return int(get_todo_iteration_state(memory, todo_id)["next_iteration"])


def render_dbtl_memory_context(
    memory: DBTLMemory | None,
    *,
    focus_todo_id: str | None = None,
    max_todos: int = 8,
    max_attempts_per_todo: int = 2,
    max_chars: int = DEFAULT_CONTEXT_MAX_CHARS,
) -> str:
    """Render compressed DBTL memory for LLM context injection.

    The rendered block intentionally favors task frames, latest state, best
    passing state, and a small tail of attempts. It does not dump raw tool
    outputs, so failed iteration history stays auditable without dominating
    downstream context.
    """

    normalized = normalize_dbtl_memory(memory)
    todo_ids = _ordered_todo_ids(normalized, focus_todo_id=focus_todo_id)
    if not todo_ids:
        return ""

    lines: list[str] = [
        "<dbtl_memory_context>",
        "<purpose>Compressed DBTL iteration memory. Read latest, best, and task_frame first; consult raw_audit only when a full failure audit is necessary.</purpose>",
        "<usage>If latest does not satisfy the active goal or rubrics, iterate from the most recent failure evidence. Do not let older failures override a newer successful artifact.</usage>",
    ]

    emitted = 0
    for todo_id in todo_ids:
        if emitted >= max_todos:
            break
        section = _render_todo_memory_section(
            normalized,
            todo_id,
            max_attempts=max_attempts_per_todo,
        )
        if section:
            lines.extend(section)
            emitted += 1

    lines.append("</dbtl_memory_context>")
    rendered = "\n".join(lines)
    return _truncate(rendered, max_chars)


def append_dbtl_memory_context(
    base_context: str,
    memory: DBTLMemory | None,
    *,
    focus_todo_id: str | None = None,
    max_todos: int = 8,
    max_attempts_per_todo: int = 2,
    max_chars: int = DEFAULT_CONTEXT_MAX_CHARS,
) -> str:
    """Append rendered DBTL memory to an existing prompt context."""

    dbtl_context = render_dbtl_memory_context(
        memory,
        focus_todo_id=focus_todo_id,
        max_todos=max_todos,
        max_attempts_per_todo=max_attempts_per_todo,
        max_chars=max_chars,
    )
    if not dbtl_context:
        return base_context
    if not base_context:
        return dbtl_context
    return f"{base_context}\n\n{dbtl_context}"


def get_todo_iteration_state(
    memory: DBTLMemory | None,
    todo_id: str | None,
    *,
    default_max_iterations: int = DEFAULT_MAX_ITERATIONS_PER_TODO,
) -> dict[str, Any]:
    """Return lightweight retry-policy facts for one todo.

    This function intentionally avoids domain thresholds. It only reports
    observed status and iteration budget so the executor can reason from skill
    docs, validator output, and current task context.
    """

    normalized = normalize_dbtl_memory(memory)
    key = str(todo_id or "__unknown__")
    attempts = [
        item
        for item in normalized.setdefault("attempts", {}).get(key, [])
        if isinstance(item, dict)
    ]
    frame = normalized.get("task_frames", {}).get(key)
    latest = normalized.get("latest", {}).get(key)
    best = normalized.get("best", {}).get(key)

    max_iterations = default_max_iterations
    if isinstance(frame, dict):
        frame_max = frame.get("max_iterations")
        if isinstance(frame_max, int) and frame_max > 0:
            max_iterations = frame_max

    budget_attempts = [item for item in attempts if _attempt_counts_against_budget(item)]
    attempt_count = len(budget_attempts)
    observed_tool_events = len(attempts)
    remaining = max(0, max_iterations - attempt_count)
    latest_status = str((latest or {}).get("status") or "none")
    best_status = str((best or {}).get("status") or "none")

    return {
        "todo_id": key,
        "attempt_count": attempt_count,
        "budget_counted_attempts": attempt_count,
        "observed_tool_events": observed_tool_events,
        "next_iteration": attempt_count + 1,
        "max_iterations": max_iterations,
        "remaining_iterations": remaining,
        "latest_status": latest_status,
        "best_status": best_status,
        # Once ANY iteration has produced a review-ready artifact (best_status in
        # _STICKY_REVIEW_READY_STATUSES = {pass, requires_review}), stop deferring the
        # expert review even if the LATEST step left latest_status=unknown (e.g.
        # read-only prep like inspect_workspace_file produces no validator status).
        # Otherwise the review gate defers indefinitely on a good-but-latest-unknown
        # artifact and the human-confirmation card never fires. requires_input is
        # deliberately NOT sticky (see _STICKY_REVIEW_READY_STATUSES).
        "should_prioritize_iteration": (
            latest_status in _ITERABLE_STATUSES
            and remaining > 0
            and best_status not in _STICKY_REVIEW_READY_STATUSES
        ),
        "review_ready": (
            latest_status in _REVIEW_READY_STATUSES
            or best_status in _STICKY_REVIEW_READY_STATUSES
            or remaining <= 0
        ),
    }


def build_dbtl_metric_trends(
    memory: DBTLMemory | None,
    todo_id: str | None,
    *,
    max_series: int = 6,
    max_points_per_series: int = 40,
) -> DBTLMetricTrendSummary | None:
    """Build a UI-safe metric trajectory from recorded DBTL attempts.

    This is derived data for rendering and auditability. It does not decide
    whether a result is good enough; thresholds remain in skills, validators,
    and user context.
    """

    if not todo_id:
        return None

    normalized = normalize_dbtl_memory(memory)
    key = str(todo_id)
    attempts = [
        item
        for item in normalized.setdefault("attempts", {}).get(key, [])
        if isinstance(item, dict)
    ]
    if not attempts:
        return None

    series_by_name: dict[str, dict[str, Any]] = {}
    for attempt in attempts:
        operation_kind = _attempt_operation_kind(attempt) or "unknown"
        if operation_kind not in _TREND_OPERATION_KINDS:
            continue

        iteration = _safe_int(attempt.get("iteration"))
        if iteration is None:
            continue

        metrics = attempt.get("metrics") or []
        if not isinstance(metrics, list):
            continue

        for metric in metrics:
            if not isinstance(metric, dict):
                continue
            raw_name = str(metric.get("name") or "").strip()
            metric_value = _coerce_numeric_metric(metric.get("value"))
            if not raw_name or metric_value is None:
                continue

            name = _canonical_metric_name(raw_name)
            point = {
                "iteration": iteration,
                "value": metric_value,
                "status": metric.get("status") or attempt.get("status"),
                "summary": metric.get("summary") or attempt.get("summary"),
                "attempt_id": attempt.get("attempt_id"),
                "tool_name": _attempt_tool_name(attempt),
                "operation_kind": operation_kind,
                "created_at": attempt.get("created_at"),
            }

            series = series_by_name.setdefault(
                name,
                {
                    "name": name,
                    "label": _metric_label(name, raw_name),
                    "unit": metric.get("unit"),
                    "target": metric.get("target"),
                    "comparator": metric.get("comparator"),
                    "points_by_iteration": {},
                },
            )
            if metric.get("target") is not None:
                series["target"] = metric.get("target")
            if metric.get("comparator") is not None:
                series["comparator"] = metric.get("comparator")
            if metric.get("unit") is not None:
                series["unit"] = metric.get("unit")

            # Multiple tool events can report the same metric in one iteration.
            # Keep the latest event for that iteration so the chart reflects the
            # final validator/generator state rather than an earlier partial.
            series["points_by_iteration"][iteration] = point

    rendered_series = []
    for series in series_by_name.values():
        points = [
            point
            for _, point in sorted(
                series["points_by_iteration"].items(),
                key=lambda item: item[0],
            )
        ][-max_points_per_series:]
        if not points:
            continue
        rendered_series.append(
            {
                "name": series["name"],
                "label": series["label"],
                "unit": series.get("unit"),
                "target": series.get("target"),
                "comparator": series.get("comparator"),
                "points": points,
            }
        )

    rendered_series.sort(
        key=lambda item: (
            -_TREND_PRIORITY.get(str(item.get("name") or ""), 0),
            -len(item.get("points") or []),
            str(item.get("label") or item.get("name") or ""),
        )
    )
    rendered_series = rendered_series[:max_series]
    if not rendered_series:
        return None

    return {
        "todo_id": key,
        "attempt_count": len(attempts),
        "series": rendered_series,
    }


def render_dbtl_iteration_policy(
    memory: DBTLMemory | None,
    todo_id: str | None,
    *,
    default_max_iterations: int = DEFAULT_MAX_ITERATIONS_PER_TODO,
    max_chars: int = 3000,
) -> str:
    """Render retry/review gating guidance for the active todo."""

    if not todo_id:
        return ""

    state = get_todo_iteration_state(
        memory,
        todo_id,
        default_max_iterations=default_max_iterations,
    )
    lines = [
        f"<dbtl_iteration_policy todo_id={json.dumps(state['todo_id'], ensure_ascii=False)}>",
        f"<attempt_count>{state['attempt_count']}</attempt_count>",
        f"<budget_counted_attempts>{state['budget_counted_attempts']}</budget_counted_attempts>",
        f"<observed_tool_events>{state['observed_tool_events']}</observed_tool_events>",
        f"<next_iteration>{state['next_iteration']}</next_iteration>",
        f"<max_iterations>{state['max_iterations']}</max_iterations>",
        f"<remaining_iterations>{state['remaining_iterations']}</remaining_iterations>",
        f"<latest_status>{state['latest_status']}</latest_status>",
        f"<best_status>{state['best_status']}</best_status>",
        f"<should_prioritize_iteration>{str(state['should_prioritize_iteration']).lower()}</should_prioritize_iteration>",
        f"<review_ready>{str(state['review_ready']).lower()}</review_ready>",
        "<review_gate>",
        "- remaining_iterations counts validation loops and failed checkpoints. A successful generation event does not consume budget by itself.",
        "- When latest_status is warn, fail, error, or unknown and budget remains, inspect metrics, failure_modes, artifacts, and the skill instructions before changing parameters or inputs and rerunning the generator or validator.",
        "- Every parameter change must cite recent_attempts, including the prior tool input, latest/best metrics, and failure mode. State what changed and why. Never repeat an identical command/argument set or make unsupported random changes.",
        "- If results plateau, the same failure recurs, or another iteration would violate a higher-priority constraint, present best/latest evidence and failure modes through request_expert_review so the user can accept the tradeoff, relax a constraint, or choose another strategy.",
        "- Do not request expert review immediately after warn, fail, or error unless essential user input is missing, the tool/environment failure is unrecoverable, further iteration would violate a higher-priority constraint, or no reasonable repair path remains.",
        "- Use request_expert_review or final_answer only when the validator/skill result satisfies the current objective, latest_status is pass/requires_input/requires_review, or the iteration budget is exhausted.",
        "- Prefer latest and best during iteration. Earlier failures identify failure modes but must not override a newer passing artifact.",
        "</review_gate>",
        "</dbtl_iteration_policy>",
    ]
    return _truncate("\n".join(lines), max_chars)


def append_dbtl_iteration_policy(
    base_context: str,
    memory: DBTLMemory | None,
    todo_id: str | None,
    *,
    default_max_iterations: int = DEFAULT_MAX_ITERATIONS_PER_TODO,
    max_chars: int = 3000,
) -> str:
    """Append active-todo retry/review guidance to prompt context."""

    policy = render_dbtl_iteration_policy(
        memory,
        todo_id,
        default_max_iterations=default_max_iterations,
        max_chars=max_chars,
    )
    if not policy:
        return base_context
    if not base_context:
        return policy
    return f"{base_context}\n\n{policy}"


def _attempt_to_slot(
    attempt: DBTLAttemptRecord,
    *,
    selection_reason: str,
) -> DBTLMemorySlot:
    return {
        "attempt_id": str(attempt.get("attempt_id") or ""),
        "status": str(attempt.get("status") or "unknown"),
        "summary": str(attempt.get("summary") or ""),
        "metrics": deepcopy(attempt.get("metrics") or []),
        "artifacts": deepcopy(attempt.get("artifacts") or []),
        "failure_modes": list(attempt.get("failure_modes") or []),
        "next_action": attempt.get("next_action"),
        "selection_reason": selection_reason,
        "updated_at": attempt.get("created_at"),
    }


def _first_value(value: Any) -> str | None:
    if isinstance(value, list) and value:
        return str(value[0])
    if isinstance(value, str):
        return value
    return None


def _ordered_todo_ids(
    memory: DBTLMemory,
    *,
    focus_todo_id: str | None = None,
) -> list[str]:
    buckets: Iterable[MutableMapping[str, Any]] = (
        memory.get("task_frames", {}),
        memory.get("latest", {}),
        memory.get("best", {}),
        memory.get("attempts", {}),
        memory.get("belief_delta", {}),
    )
    seen: set[str] = set()
    ordered: list[str] = []

    focus = str(focus_todo_id or "").strip()
    if focus:
        seen.add(focus)
        ordered.append(focus)

    for bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        for key in bucket.keys():
            todo_id = str(key)
            if todo_id not in seen:
                seen.add(todo_id)
                ordered.append(todo_id)
    return ordered


def _render_todo_memory_section(
    memory: DBTLMemory,
    todo_id: str,
    *,
    max_attempts: int,
) -> list[str]:
    frame = memory.get("task_frames", {}).get(todo_id)
    latest = memory.get("latest", {}).get(todo_id)
    best = memory.get("best", {}).get(todo_id)
    attempts = memory.get("attempts", {}).get(todo_id, [])
    belief_delta = memory.get("belief_delta", {}).get(todo_id, [])

    if not any((frame, latest, best, attempts, belief_delta)):
        return []

    lines = [f"<todo_memory id={json.dumps(todo_id, ensure_ascii=False)}>"]
    if isinstance(frame, dict):
        lines.extend(
            [
                "<task_frame>",
                *_render_optional_line("goal", frame.get("goal")),
                *_render_optional_line("phase_id", frame.get("phase_id")),
                *_render_optional_line("stage_skill", frame.get("stage_skill")),
                *_render_list("user_constraints", frame.get("user_constraints")),
                *_render_rubrics(frame.get("rubrics")),
                *_render_optional_line("max_iterations", frame.get("max_iterations")),
                *_render_optional_line(
                    "upstream_context",
                    frame.get("upstream_context"),
                    max_chars=600,
                ),
                "</task_frame>",
            ]
        )

    if isinstance(latest, dict):
        lines.extend(_render_slot("latest", latest))
    if isinstance(best, dict):
        lines.extend(_render_slot("best", best))

    if attempts:
        attempt_limit = max(0, max_attempts)
        recent_attempts = attempts[-attempt_limit:] if attempt_limit else []
        if recent_attempts:
            lines.append("<recent_attempts>")
            for attempt in recent_attempts:
                if isinstance(attempt, dict):
                    lines.extend(_render_attempt(attempt))
            lines.append("</recent_attempts>")

    if isinstance(belief_delta, list) and belief_delta:
        lines.extend(_render_list("belief_delta", belief_delta, max_items=6))

    lines.append("</todo_memory>")
    return lines


def _render_slot(name: str, slot: DBTLMemorySlot) -> list[str]:
    return [
        f"<{name}>",
        *_render_optional_line("attempt_id", slot.get("attempt_id")),
        *_render_optional_line("status", slot.get("status")),
        *_render_optional_line("summary", slot.get("summary")),
        *_render_metrics(slot.get("metrics")),
        *_render_artifacts(slot.get("artifacts")),
        *_render_list("failure_modes", slot.get("failure_modes"), max_items=6),
        *_render_optional_line("next_action", slot.get("next_action")),
        *_render_optional_line("selection_reason", slot.get("selection_reason")),
        f"</{name}>",
    ]


def _render_attempt(attempt: DBTLAttemptRecord) -> list[str]:
    return [
        "<attempt>",
        *_render_optional_line("attempt_id", attempt.get("attempt_id")),
        *_render_optional_line("tool_name", _attempt_tool_name(attempt)),
        *_render_optional_line("operation_kind", _attempt_operation_kind(attempt)),
        *_render_optional_line("iteration", attempt.get("iteration")),
        *_render_optional_line("status", attempt.get("status")),
        *_render_optional_line("tool_input", attempt.get("tool_input"), max_chars=900),
        *_render_optional_line("summary", attempt.get("summary")),
        *_render_metrics(attempt.get("metrics")),
        *_render_artifacts(attempt.get("artifacts")),
        *_render_list("failure_modes", attempt.get("failure_modes"), max_items=4),
        *_render_optional_line("next_action", attempt.get("next_action")),
        "</attempt>",
    ]


def _attempt_tool_name(attempt: MutableMapping[str, Any]) -> str:
    explicit = attempt.get("tool_name")
    if explicit:
        return str(explicit)
    attempt_id = str(attempt.get("attempt_id") or "")
    if not attempt_id:
        return ""
    parts = attempt_id.split(":")
    if len(parts) >= 3:
        return parts[-1]
    return ""


def _attempt_operation_kind(attempt: MutableMapping[str, Any]) -> str:
    explicit = attempt.get("operation_kind")
    return str(explicit or "").strip().lower()


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _coerce_numeric_metric(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("%"):
            text = text[:-1].strip()
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _canonical_metric_name(name: str) -> str:
    return (
        name.strip()
        .lower()
        .replace(" ", "_")
        .replace("-", "_")
        .replace("%", "")
    )


def _metric_label(canonical_name: str, fallback: str) -> str:
    return _TREND_LABELS.get(canonical_name, fallback)


def _attempt_updates_signal(attempt: MutableMapping[str, Any]) -> bool:
    tool_name = _attempt_tool_name(attempt)
    if tool_name in _NON_ITERATION_TOOLS:
        return False

    operation_kind = _attempt_operation_kind(attempt)
    if operation_kind in _CONTROL_OPERATION_KINDS:
        return False
    if operation_kind == "generation":
        return False
    return True


def _attempt_counts_against_budget(attempt: MutableMapping[str, Any]) -> bool:
    tool_name = _attempt_tool_name(attempt)
    if tool_name in _NON_ITERATION_TOOLS:
        return False

    operation_kind = _attempt_operation_kind(attempt)
    if operation_kind in _CONTROL_OPERATION_KINDS:
        return False
    if operation_kind in _BUDGET_OPERATION_KINDS:
        return True
    if operation_kind == "generation":
        # A generation tool that already failed is a failed checkpoint; do not
        # let repeated broken generation calls loop forever without budget cost.
        return str(attempt.get("status") or "").lower() in {"fail", "error"}

    # Backward compatibility for older records without operation_kind.
    return True


def _render_optional_line(
    name: str,
    value: Any,
    *,
    max_chars: int = DEFAULT_TEXT_FIELD_MAX_CHARS,
) -> list[str]:
    if value is None or value == "":
        return []
    return [f"<{name}>{_truncate(str(value), max_chars)}</{name}>"]


def _render_list(
    name: str,
    value: Any,
    *,
    max_items: int = 8,
    max_chars: int = DEFAULT_TEXT_FIELD_MAX_CHARS,
) -> list[str]:
    if not isinstance(value, list) or not value:
        return []
    lines = [f"<{name}>"]
    for item in value[:max_items]:
        lines.append(f"- {_truncate(str(item), max_chars)}")
    if len(value) > max_items:
        lines.append(f"- ... ({len(value) - max_items} more)")
    lines.append(f"</{name}>")
    return lines


def _render_rubrics(value: Any) -> list[str]:
    if not isinstance(value, list) or not value:
        return []
    lines = ["<rubrics>"]
    for item in value[:8]:
        if isinstance(item, dict):
            lines.append(
                "- "
                + _truncate(
                    json.dumps(item, ensure_ascii=False, sort_keys=True),
                    DEFAULT_TEXT_FIELD_MAX_CHARS,
                )
            )
    if len(value) > 8:
        lines.append(f"- ... ({len(value) - 8} more)")
    lines.append("</rubrics>")
    return lines


def _render_metrics(value: Any) -> list[str]:
    if not isinstance(value, list) or not value:
        return []
    lines = ["<metrics>"]
    for item in value[:12]:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        metric_value = item.get("value")
        unit = item.get("unit")
        target = item.get("target")
        status = item.get("status")
        parts = []
        if name:
            parts.append(f"name={name}")
        if metric_value is not None:
            parts.append(f"value={metric_value}")
        if unit:
            parts.append(f"unit={unit}")
        if target is not None:
            parts.append(f"target={target}")
        if status:
            parts.append(f"status={status}")
        if parts:
            lines.append("- " + _truncate(", ".join(parts), DEFAULT_TEXT_FIELD_MAX_CHARS))
    if len(value) > 12:
        lines.append(f"- ... ({len(value) - 12} more)")
    lines.append("</metrics>")
    return lines


def _render_artifacts(value: Any) -> list[str]:
    if not isinstance(value, list) or not value:
        return []
    lines = ["<artifacts>"]
    for item in value[:12]:
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        artifact_type = item.get("type")
        label = item.get("label")
        summary = item.get("summary")
        parts = []
        if path:
            parts.append(f"path={path}")
        if artifact_type:
            parts.append(f"type={artifact_type}")
        if label:
            parts.append(f"label={label}")
        if summary:
            parts.append(f"summary={summary}")
        if parts:
            lines.append("- " + _truncate(", ".join(parts), DEFAULT_TEXT_FIELD_MAX_CHARS))
    if len(value) > 12:
        lines.append(f"- ... ({len(value) - 12} more)")
    lines.append("</artifacts>")
    return lines


def _truncate(value: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(value) <= max_chars:
        return value
    omitted = len(value) - max_chars
    keep = max(0, max_chars - 32)
    return f"{value[:keep]}... (truncated {omitted} chars)"
