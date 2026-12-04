"""Shared helpers for keeping todo and phase-plan status in sync."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any, Iterable, Mapping

from contracts.state import AgentState, PhasePlanItem, Todo
from agent_worker.host_confirmation import (
    confirmed_host_from_review_response,
    is_host_confirmation_todo,
    latest_approved_sequence_identity_evidence,
)
from agent_worker.gene_assembly_phase_contract import (
    gene_assembly_phase_contract,
    gene_assembly_phase_context_bindings,
    gene_assembly_phase_contract_identity,
    load_gene_assembly_phase_contract,
)
from agent_worker.review_decision import (
    review_decision_action_id,
    review_decision_is_approved,
)
from agent_worker.sequence_panel_selection import (
    retained_sequence_panel_identity_rows,
    apply_sequence_panel_selection_gates,
    materialize_sequence_panel_control_todo,
    sequence_panel_is_explicitly_requested,
    sequence_panel_todo_is_blocked,
    valid_persisted_sequence_panel_receipt,
)
from agent_worker.sequence_candidate_set import (
    valid_persisted_sequence_candidate_set_receipt,
)
from agent_worker.review_integrity import review_evidence_preflight


ACTIVE_TODO_STATUSES = {"pending", "running"}
TERMINAL_TODO_STATUSES = {"done", "failed", "cancelled", "superseded"}
ACTIVE_PHASE_STATUSES = {"pending", "running"}
TERMINAL_PHASE_STATUSES = {"done", "failed", "cancelled", "superseded"}
_TODO_RESULT_TEXT_FIELDS = ("message", "summary", "error", "error_type")
_SEQUENCE_IDENTITY_PHASE_ID = "sequence-identity:multisource"
_SEQUENCE_DISCOVERY_ROLE = "initial_discovery"
_SEQUENCE_CANDIDATE_CONTROL_ROLE = "candidate_set_control"
_SEQUENCE_SELECTED_IDENTITY_ROLE = "selected_identity"
_HOST_SELECTED_IDENTITY_ROLE = "selected_identity_host_confirmation"
_CODON_SELECTED_IDENTITY_ROLE = "selected_identity_codon_optimization"
_SEQUENCE_COHORT_GATE_CODE = "sequence_candidate_cohort_incomplete"
_PHASE01_TERMINAL_GATE_CODE = "sequence_candidate_phase01_boundary"
_PHASE02_TERMINAL_GATE_CODE = "sequence_candidate_phase02_boundary"
_PHASE03_TERMINAL_GATE_CODE = "sequence_candidate_phase03_boundary"
_PHASE04_TERMINAL_GATE_CODE = "sequence_candidate_phase04_boundary"
_PHASE05_TERMINAL_GATE_CODE = "sequence_candidate_phase05_boundary"
_PHASE06_TERMINAL_GATE_CODE = "sequence_candidate_phase06_boundary"
_PHASE07_TERMINAL_GATE_CODE = "sequence_candidate_phase07_boundary"
_HOST_CONFIRMATION_PHASE_ID = "host-confirmation"
_CODON_OPTIMIZATION_PHASE_ID = "codon-optimization"
_VECTOR_FRAME_PHASE_ID = "vector-frame-validation"
_PRIMER_PHASE_ID = "assembly-primer-design"
_STRATEGY_PHASE_ID = "assembly-strategy-comparison"
_ERROR_CORRECTION_PHASE_ID = "error-correction"
_OLIGO_ORDER_PHASE_ID = "oligo-order-review"
_DOWNSTREAM_PHASE_IDS = (
    _VECTOR_FRAME_PHASE_ID,
    _PRIMER_PHASE_ID,
    _ERROR_CORRECTION_PHASE_ID,
    _OLIGO_ORDER_PHASE_ID,
)
_DOWNSTREAM_IDENTITY_ROLE = "selected_identity_downstream"
_STRICT_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _normalize_todo_result(value: Any) -> str | None:
    """Return the display-summary string required by the shared Todo contract.

    Runtime failures keep their full structured payload in tool and error
    events. ``Todo.result`` is the compact transcript summary, so structured
    compatibility values prefer a human-facing field and otherwise use stable
    JSON instead of leaking an object into SSE/history consumers.
    """

    if value is None or isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, dict):
        for field in _TODO_RESULT_TEXT_FIELDS:
            candidate = value.get(field)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()

    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError, RecursionError):
        return str(value)


def normalize_todos(raw_todos: Iterable[Any] | None) -> list[Todo]:
    """Return mutable Todo dictionaries with contract-compatible summaries."""

    normalized: list[Todo] = []
    for todo in list(raw_todos or []):
        item = dict(todo) if isinstance(todo, dict) else todo.model_dump()
        if "result" in item:
            item["result"] = _normalize_todo_result(item.get("result"))
        normalized.append(item)
    return normalized


def _todo_phase_id(todo: dict[str, Any]) -> str | None:
    phase_id = todo.get("phase_id")
    if phase_id:
        return str(phase_id)

    context = todo.get("context")
    if isinstance(context, dict) and context.get("phase_id"):
        return str(context["phase_id"])
    return None


def _machine_phase_binding(
    todo: dict[str, Any],
) -> tuple[str, dict[str, Any]] | None:
    """Resolve a phase through its versioned machine contract.

    Current Todos bind by ``phase_id``.  A phase may additionally declare an
    unambiguous ``legacy_todo_types`` alias so old checkpoints that predate
    phase IDs can still resume without teaching the scheduler stage names.
    """

    context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
    workflow = str(todo.get("workflow") or context.get("workflow") or "").strip()
    if workflow and workflow != "gene-assembly-workflow":
        return None

    phase_id = _todo_phase_id(todo)
    if phase_id:
        contract = gene_assembly_phase_contract(phase_id)
        if contract is not None:
            return phase_id, contract

    todo_type = str(todo.get("todo_type") or context.get("todo_type") or "").strip()
    if not todo_type:
        return None
    for candidate_phase_id, contract in load_gene_assembly_phase_contract()[
        "phases"
    ].items():
        if todo_type in contract.get("legacy_todo_types", []):
            return str(candidate_phase_id), dict(contract)
    return None


def _context_matches(
    todo: dict[str, Any], expected: dict[str, Any] | None
) -> bool:
    if not expected:
        return False
    context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
    return all(
        (todo.get(key) if todo.get(key) is not None else context.get(key)) == value
        for key, value in expected.items()
    )


def canonical_phase_status(todo: dict[str, Any]) -> str:
    """Derive the phase status from the authoritative todo status."""

    status = str(todo.get("status") or "planned")
    phase_status = str(todo.get("phase_status") or status)

    if status in TERMINAL_TODO_STATUSES:
        return status
    if status in ACTIVE_TODO_STATUSES:
        return "running" if status == "running" else "pending"
    if phase_status in TERMINAL_PHASE_STATUSES:
        return phase_status
    return status


def derive_active_phase(todos: Iterable[dict[str, Any]]) -> str | None:
    """Only running or pending todos may own an active phase."""

    for todo in todos:
        if str(todo.get("status") or "") not in ACTIVE_TODO_STATUSES:
            continue
        phase_id = _todo_phase_id(todo)
        if phase_id:
            return phase_id
    return None


def _unique_running_todo_or_raise(
    todos: Iterable[dict[str, Any]],
) -> dict[str, Any] | None:
    """Return the sole running Todo and fail closed on scheduler corruption."""

    running = [todo for todo in todos if todo.get("status") == "running"]
    if len(running) > 1:
        running_ids = ",".join(
            str(todo.get("id") or "<missing>") for todo in running
        )
        raise RuntimeError(
            "multiple_active_todos: scheduler requires at most one running Todo; "
            f"found {len(running)} ({running_ids})"
        )
    return running[0] if running else None


def normalize_todo_phase_statuses(todos: Iterable[dict[str, Any]]) -> None:
    """Mutate todos so phase_status does not contradict terminal todo status."""

    for todo in todos:
        if _todo_phase_id(todo):
            todo["phase_status"] = canonical_phase_status(todo)


def _latest_review_run_with_todo(
    state: AgentState,
) -> tuple[dict[str, Any], str] | None:
    """Return the latest completed review together with its owning todo id."""

    for step in reversed(list(state.get("steps") or [])):
        todo_id = str(step.get("todo_id") or "")
        for run in reversed(list(step.get("tool_runs") or [])):
            if run.get("name") == "request_expert_review" and run.get("status") == "done":
                return run, todo_id
    return None


def _confirmed_host_from_latest_review(
    state: AgentState,
) -> tuple[str, str, str] | None:
    """Parse an explicit host choice from an exact host-confirmation review.

    Returns ``(host, review_tool_call_id, todo_id)``.  Suggested values and
    generic approval tokens are intentionally ignored: only the user's selected
    option (including a value from the installed-species selector) can cross
    this gate.
    """

    latest = _latest_review_run_with_todo(state)
    if not latest:
        return None
    run, todo_id = latest
    review_input = run.get("input") if isinstance(run.get("input"), dict) else {}
    if (
        str(review_input.get("review_type") or "").strip().lower()
        != "host_confirmation"
    ):
        return None

    host = confirmed_host_from_review_response(review_input, run.get("output"))
    return (host, str(run.get("id") or ""), todo_id) if host else None


def _declared_review_selection_source(
    review_type: str,
) -> tuple[str, dict[str, Any], dict[str, Any]] | None:
    """Resolve one review type through the installed phase machine contract."""

    matches: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for phase_id, phase_contract in load_gene_assembly_phase_contract()[
        "phases"
    ].items():
        selection_contract = phase_contract.get("review_selection")
        if not isinstance(selection_contract, dict):
            continue
        if review_type not in selection_contract.get("review_type_aliases", []):
            continue
        matches.append((str(phase_id), phase_contract, selection_contract))
    return matches[0] if len(matches) == 1 else None


def _approved_declared_selection_from_latest_review(
    todos: list[dict[str, Any]], state: AgentState
) -> dict[str, Any] | None:
    """Read one exact approved record using only Skill-declared field bindings."""

    latest = _latest_review_run_with_todo(state)
    if not latest:
        return None
    run, review_todo_id = latest
    review_input = run.get("input") if isinstance(run.get("input"), dict) else {}
    declared_source = _declared_review_selection_source(
        str(review_input.get("review_type") or "").strip()
    )
    if declared_source is None:
        return None
    source_phase_id, _phase_contract, selection_contract = declared_source

    source_todos = [
        todo for todo in todos if str(todo.get("id") or "") == review_todo_id
    ]
    if len(source_todos) != 1:
        return None
    source_binding = _machine_phase_binding(source_todos[0])
    if source_binding is None or source_binding[0] != source_phase_id:
        return None

    output = run.get("output")
    if not review_decision_is_approved(output, review_card=review_input):
        return None
    action_id = review_decision_action_id(output)
    if not action_id:
        return None

    action_binding = selection_contract["action_binding"]
    raw_options = review_input.get(action_binding["option_collection_field"])
    if not isinstance(raw_options, list):
        return None
    matched_options = [
        option
        for option in raw_options
        if isinstance(option, dict)
        and str(option.get(action_binding["option_id_field"]) or "").strip()
        == action_id
        and str(option.get(action_binding["option_value_field"]) or "").strip()
        == action_id
        and str(option.get(action_binding["approval_effect_field"]) or "").strip()
        == action_binding["approval_effect_value"]
    ]
    if len(matched_options) != 1:
        return None
    raw_selection = matched_options[0].get(action_binding["selection_field"])
    if not isinstance(raw_selection, dict) or str(
        raw_selection.get(action_binding["selection_kind_field"]) or ""
    ).strip() != action_binding["selection_kind_value"]:
        return None
    selection_id = str(
        raw_selection.get(action_binding["selection_id_field"]) or ""
    ).strip()
    if not selection_id:
        return None

    data_binding = selection_contract["data_binding"]
    raw_data = review_input.get(data_binding["container_field"])
    if not isinstance(raw_data, dict):
        return None
    raw_candidates = raw_data.get(data_binding["candidate_collection_field"])
    if not isinstance(raw_candidates, list):
        return None
    matched_records = [
        dict(candidate)
        for candidate in raw_candidates
        if isinstance(candidate, dict)
        and str(candidate.get(data_binding["candidate_id_field"]) or "").strip()
        == selection_id
    ]
    if len(matched_records) != 1:
        return None
    raw_evidence = raw_data.get(data_binding["evidence_field"])
    evidence = dict(raw_evidence) if isinstance(raw_evidence, dict) else {}
    return {
        "source_phase_id": source_phase_id,
        "source_todo": source_todos[0],
        "selection_contract": selection_contract,
        "selection_id": selection_id,
        "selected_record": matched_records[0],
        "evidence": evidence,
    }


def _todo_matches_declared_release_target(
    todo: dict[str, Any], release_gate: dict[str, Any]
) -> bool:
    phase_binding = _machine_phase_binding(todo)
    downstream_flag = str(release_gate["downstream_phase_boolean_field"])
    if phase_binding and phase_binding[1].get(downstream_flag) is True:
        return True
    context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
    todo_type = str(todo.get("todo_type") or context.get("todo_type") or "")
    return todo_type in release_gate.get("legacy_todo_types", [])


def _selection_recipient_context(
    context: dict[str, Any],
    recipient: dict[str, Any],
    selected: dict[str, Any],
) -> dict[str, Any]:
    """Project reviewed values according to one recipient-owned contract."""

    values = {
        "approval": True,
        "evidence": dict(selected["evidence"]),
        "selected_record": dict(selected["selected_record"]),
        "selection_id": str(selected["selection_id"]),
    }
    projected = dict(context)
    for source, target in recipient["context_bindings"].items():
        projected[target] = values[source]
    for source, target in recipient[
        "selected_record_object_field_bindings"
    ].items():
        value = selected["selected_record"].get(source)
        projected[target] = dict(value) if isinstance(value, dict) else {}
    for source, target in recipient["evidence_boolean_field_bindings"].items():
        projected[target] = selected["evidence"].get(source) is True
    return projected


def _propagate_declared_review_selection(
    todos: list[dict[str, Any]], state: AgentState
) -> bool:
    selected = _approved_declared_selection_from_latest_review(todos, state)
    if not selected:
        return False

    changed = False
    for todo in todos:
        phase_binding = _machine_phase_binding(todo)
        recipient = (
            phase_binding[1].get("selection_recipient")
            if phase_binding is not None
            else None
        )
        if not isinstance(recipient, dict) or recipient.get(
            "source_phase_id"
        ) != selected["source_phase_id"]:
            continue
        context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
        projected = _selection_recipient_context(context, recipient, selected)
        if projected != context:
            todo["context"] = projected
            changed = True

    release_gate = selected["selection_contract"]["release_gate"]
    release_allowed = (
        selected["evidence"].get(
            release_gate["required_evidence_boolean_field"]
        )
        is True
    )
    if release_allowed:
        return changed
    denied_updates = release_gate["denied_todo_updates"]
    for todo in todos:
        if todo.get("status") in TERMINAL_TODO_STATUSES:
            continue
        if not _todo_matches_declared_release_target(todo, release_gate):
            continue
        for field, value in denied_updates.items():
            if todo.get(field) != value:
                todo[field] = value
                changed = True
    return changed


def _todo_workflow_target_scope(
    todo: dict[str, Any],
) -> tuple[str, str, frozenset[str]]:
    """Return stable fields that prevent cross-workflow host propagation."""

    context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
    workflow = str(todo.get("workflow") or context.get("workflow") or "").strip()
    workflow_instance = str(
        todo.get("workflow_instance_id")
        or context.get("workflow_instance_id")
        or ""
    ).strip()
    raw_targets: list[Any] = [
        todo.get("target"),
        todo.get("requested_target"),
        todo.get("requested_variant"),
        context.get("target"),
        context.get("requested_target"),
        context.get("requested_variant"),
    ]
    for source in (todo.get("targets"), context.get("targets")):
        if isinstance(source, list):
            raw_targets.extend(source)
    targets = frozenset(
        str(value).strip().casefold()
        for value in raw_targets
        if str(value or "").strip()
    )
    return workflow, workflow_instance, targets


def _same_host_propagation_scope(
    source: dict[str, Any],
    candidate: dict[str, Any],
) -> bool:
    source_workflow, source_instance, source_targets = _todo_workflow_target_scope(
        source
    )
    candidate_workflow, candidate_instance, candidate_targets = (
        _todo_workflow_target_scope(candidate)
    )
    if (source_workflow or candidate_workflow) and source_workflow != candidate_workflow:
        return False
    if (source_instance or candidate_instance) and source_instance != candidate_instance:
        return False
    if source_targets and candidate_targets and source_targets.isdisjoint(candidate_targets):
        return False
    return True


def _close_confirmed_host_phase(todos: list[dict[str, Any]], state: AgentState) -> bool:
    confirmation = _confirmed_host_from_latest_review(state)
    if not confirmation:
        return False

    host, review_tool_call_id, review_todo_id = confirmation
    changed = False
    confirmed_index: int | None = None
    for index, todo in enumerate(todos):
        context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
        if not is_host_confirmation_todo(todo):
            continue
        if sequence_panel_todo_is_blocked(todo):
            continue
        # A stale approval from another step or workflow must not close this gate.
        if not review_todo_id or str(todo.get("id") or "") != review_todo_id:
            continue
        if todo.get("status") in TERMINAL_TODO_STATUSES:
            continue
        todo["context"] = {
            **context,
            "expression_host": host,
            "confirmed_expression_host": host,
            "expression_host_confirmation": {
                "source": "explicit_host_review",
                "review_tool_call_id": review_tool_call_id,
            },
        }
        todo["status"] = "done"
        todo["phase_status"] = "done"
        todo["result"] = f"Expression host explicitly confirmed: {host}."
        confirmed_index = index
        changed = True
        break

    if confirmed_index is None:
        return changed

    # Carry the exact user selection through the artifact-sequential plan.  Do
    # not reinterpret the host from a gene/vector name in later phases, and do
    # not leak it into an unrelated workflow or target that merely appears
    # later in the same conversation.
    confirmed_todo = todos[confirmed_index]
    for todo in todos[confirmed_index + 1 :]:
        if todo.get("status") in TERMINAL_TODO_STATUSES:
            continue
        if not _same_host_propagation_scope(confirmed_todo, todo):
            continue
        context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
        todo["context"] = {
            **context,
            "expression_host": host,
            "confirmed_expression_host": host,
            "expression_host_confirmation": {
                "source": "explicit_host_review",
                "review_tool_call_id": review_tool_call_id,
            },
        }
        changed = True
    return changed


def close_confirmed_host_phase(state: AgentState) -> dict[str, Any] | None:
    """Close and propagate one exact host review without activating downstream.

    ``tools_node`` uses this immediately after the semantic choice is resumed.
    The next scheduler pass remains responsible for materializing the codon
    optimization phase, preserving the existing phase/SSE boundary.
    """

    todos = normalize_todos(state.get("todos"))
    if not _close_confirmed_host_phase(todos, state):
        return None
    normalize_todo_phase_statuses(todos)
    cancel_downstream_after_first_failure(todos)
    normalize_todo_phase_statuses(todos)
    active_phase = derive_active_phase(todos)
    return {
        "todos": todos,
        "current_todo": None,
        "active_phase": active_phase,
        "phase_plan": sync_phase_plan(
            todos,
            state.get("phase_plan") or [],
            active_phase=active_phase,
        ),
    }


def _safe_scope_component(value: Any, *, fallback: str) -> str:
    raw = str(value or fallback).strip() or fallback
    slug = re.sub(r"[^a-z0-9]+", "-", raw.casefold()).strip("-") or fallback
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    return f"{slug[:40]}-{digest}"


def _workflow_target_output_scope(
    todo: dict[str, Any],
    context: dict[str, Any],
    *,
    workspace_subdirectory: str,
) -> dict[str, str]:
    workflow_instance = str(
        todo.get("workflow_instance_id")
        or context.get("workflow_instance_id")
        or f"legacy-{todo.get('id') or 'todo'}"
    ).strip()
    targets = context.get("targets")
    first_target = (
        next((str(value).strip() for value in targets if str(value).strip()), "")
        if isinstance(targets, list)
        else ""
    )
    target = str(
        todo.get("target")
        or todo.get("requested_target")
        or context.get("target")
        or context.get("requested_target")
        or first_target
        or "target"
    ).strip()
    instance_component = _safe_scope_component(
        workflow_instance, fallback="legacy-workflow"
    )
    target_component = _safe_scope_component(target, fallback="target")
    return {
        "workflow_instance_id": workflow_instance,
        "target": target,
        "output_dir": (
            f"/home/user/bucket/{workspace_subdirectory}/"
            f"{instance_component}/{target_component}"
        ),
    }


def _apply_materialization_runtime_bindings(
    todo: dict[str, Any],
    context: dict[str, Any],
    phase_contract: dict[str, Any],
    context_bindings: dict[str, Any],
    command_contracts: dict[str, dict[str, Any]],
) -> None:
    """Evaluate only runtime binding kinds declared by the phase contract."""

    for binding in phase_contract.get("runtime_bindings") or []:
        if binding.get("kind") != "workflow_target_output_scope":
            # The loader rejects unsupported kinds.  This guard keeps a stale
            # in-memory manifest fail-closed if validation changes later.
            continue
        scope = _workflow_target_output_scope(
            todo,
            context,
            workspace_subdirectory=str(binding["workspace_subdirectory"]),
        )
        context_bindings[str(binding["context_key"])] = scope
        command_contract = command_contracts[str(binding["command_contract_key"])]
        command_contract[str(binding["command_field"])] = scope["output_dir"]


def _apply_bound_dependency_command_fields(
    context: dict[str, Any],
    phase_contract: dict[str, Any],
    command_contracts: dict[str, dict[str, Any]],
) -> None:
    """Copy already-verified artifact refs into declared command contracts."""

    for dependency in phase_contract.get("activation_dependencies") or []:
        command_binding = dependency.get("command_binding")
        if not isinstance(command_binding, dict):
            continue
        artifact = context.get(str(dependency["context_artifact_key"]))
        if not isinstance(artifact, dict):
            continue
        contract_key = str(command_binding["contract_key"])
        command_contract = command_contracts[contract_key]
        command_contract[str(command_binding["artifact_field"])] = dict(artifact)
        required_args = [
            str(value)
            for value in command_contract.get("required_args") or []
            if str(value).strip()
        ]
        for required in command_binding.get("extend_required_args") or []:
            if required not in required_args:
                required_args.append(required)
        command_contract["required_args"] = required_args


def _materialize_plan_only_phase(todo: dict[str, Any]) -> bool:
    """Bind one model-authored phase Todo to its installed machine contract.

    The planner owns user-visible names, descriptions, rationale, and scientific
    choices. This scheduler only freezes structural fields, tool boundaries,
    required artifact roles, and CLI invariants from the versioned skill
    manifest.
    """

    context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
    if context.get("plan_only") is not True:
        return False

    phase_id = str(todo.get("phase_id") or context.get("phase_id") or "").strip()
    phase_contract = gene_assembly_phase_contract(phase_id)
    if phase_contract is None:
        return False

    workflow = str(
        todo.get("workflow") or context.get("workflow") or "gene-assembly-workflow"
    ).strip()
    if workflow != "gene-assembly-workflow":
        return False

    context_bindings = gene_assembly_phase_context_bindings(phase_id, context=context)
    command_contracts: dict[str, dict[str, Any]] = {}
    for key, canonical in dict(
        phase_contract.get("command_contracts") or {}
    ).items():
        existing = context.get(key)
        command_contracts[key] = {
            **(dict(existing) if isinstance(existing, dict) else {}),
            **dict(canonical),
        }

    _apply_materialization_runtime_bindings(
        todo,
        context,
        phase_contract,
        context_bindings,
        command_contracts,
    )
    _apply_bound_dependency_command_fields(
        context,
        phase_contract,
        command_contracts,
    )

    contract_identity = gene_assembly_phase_contract_identity()
    review_type = phase_contract.get("review_type")
    updated_context = {
        **context,
        **context_bindings,
        **command_contracts,
        "plan_only": False,
        "todo_type": phase_contract["todo_type"],
        "stage": phase_contract["stage"],
        "stage_skill": phase_contract["stage_skill"],
        "workflow": workflow,
        "phase_id": phase_id,
        "phase_name": todo.get("phase_name") or context.get("phase_name"),
        "phase_index": todo.get("phase_index") or context.get("phase_index"),
        "phase_total": todo.get("phase_total") or context.get("phase_total"),
        "must_call_tools": True,
        "expected_outputs": list(phase_contract["expected_outputs"]),
        "activation_source": "versioned_phase_contract",
        "phase_contract_binding": {
            **contract_identity,
            "phase_id": phase_id,
        },
    }
    if review_type is None:
        updated_context.pop("review_type", None)
    else:
        updated_context["review_type"] = review_type

    todo["context"] = updated_context
    todo["todo_type"] = phase_contract["todo_type"]
    todo["stage"] = phase_contract["stage"]
    todo["stage_skill"] = phase_contract["stage_skill"]
    todo["skills"] = list(phase_contract["skills"])
    todo["tools"] = list(phase_contract["tools"])
    todo["status"] = "pending"
    todo["phase_status"] = "pending"
    return True


_STRICT_ARTIFACT_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _verified_artifact(
    todo: dict[str, Any],
    *,
    selector: dict[str, Any],
) -> dict[str, str] | None:
    """Read one exact path+hash ref from persisted runtime lineage, never a glob."""

    roles = {str(value).lower() for value in selector.get("roles") or []}
    exact_filenames = {
        str(value).lower() for value in selector.get("exact_filenames") or []
    }
    filename_suffixes = tuple(
        str(value).lower() for value in selector.get("filename_suffixes") or []
    )
    canonical_role = str(selector["canonical_role"])
    context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
    candidates: list[Any] = []
    for key in ("produced_artifacts", "artifact_lineage"):
        records = context.get(key)
        if isinstance(records, list):
            candidates.extend(records)

    for candidate in reversed(candidates):
        if not isinstance(candidate, dict):
            continue
        path = str(
            candidate.get("path")
            or candidate.get("artifact_path")
            or candidate.get("file_path")
            or ""
        ).strip()
        sha256 = str(
            candidate.get("sha256") or candidate.get("artifact_sha256") or ""
        ).strip().lower()
        role = str(candidate.get("role") or "").strip().lower()
        normalized_path = path.replace("\\", "/")
        basename = normalized_path.rsplit("/", 1)[-1].lower()
        safe_path = bool(
            normalized_path
            and ".." not in normalized_path.split("/")
            and re.fullmatch(r"[A-Za-z0-9._/\-]+", normalized_path)
        )
        if (
            safe_path
            and (
                role in roles
                or basename in exact_filenames
                or basename.endswith(filename_suffixes)
            )
            and _STRICT_ARTIFACT_SHA256_RE.fullmatch(sha256)
        ):
            return {
                "path": normalized_path,
                "sha256": sha256,
                "role": canonical_role,
            }
    return None


def _latest_same_chain_dependency(
    todos: list[dict[str, Any]],
    downstream: dict[str, Any],
    *,
    phase_id: str,
    scope_policy: str,
) -> dict[str, Any] | None:
    try:
        downstream_index = next(
            index for index, item in enumerate(todos) if item is downstream
        )
    except StopIteration:
        return None

    dependencies: list[dict[str, Any]] = []
    for candidate in todos[:downstream_index]:
        binding = _machine_phase_binding(candidate)
        if not binding or binding[0] != phase_id:
            continue
        if str(candidate.get("status") or "") == "superseded":
            continue
        if scope_policy == "same_workflow_target":
            source_workflow, source_instance, source_targets = (
                _todo_workflow_target_scope(candidate)
            )
            target_workflow, target_instance, target_targets = (
                _todo_workflow_target_scope(downstream)
            )
            same_scope = bool(
                source_workflow
                and source_workflow == target_workflow
                and source_instance
                and source_instance == target_instance
                and (
                    not source_targets
                    and not target_targets
                    or bool(source_targets.intersection(target_targets))
                )
            )
        else:
            same_scope = _same_host_propagation_scope(candidate, downstream)
        if same_scope:
            dependencies.append(candidate)
    return dependencies[-1] if dependencies else None


def _todo_context_value(todo: dict[str, Any], key: str) -> Any:
    context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
    return todo.get(key) if todo.get(key) is not None else context.get(key)


def declared_phase_completion_blocker(
    todo: dict[str, Any],
) -> dict[str, str] | None:
    """Return a Skill-declared completion failure without knowing its domain.

    Phase contracts own the required context fields and artifact selectors.
    Runtime code only verifies the current Todo's exact lineage and reports the
    declared stable codes; it never derives a requirement from a phase name,
    Skill name, output filename, or prose final answer.
    """

    binding = _machine_phase_binding(todo)
    requirements = binding[1].get("completion_requirements") if binding else None
    if not isinstance(requirements, dict) or _context_matches(
        todo, requirements.get("skip_if_context_equals")
    ):
        return None

    for requirement in requirements.get("context_fields") or []:
        if not str(
            _todo_context_value(todo, str(requirement["key"])) or ""
        ).strip():
            return {
                "validation_code": str(requirements["validation_code"]),
                "code": str(requirement["missing_code"]),
                "owner": str(requirement["owner"]),
            }
    artifact_selector = requirements.get("artifact")
    if isinstance(artifact_selector, dict) and _verified_artifact(
        todo, selector=artifact_selector
    ) is None:
        return {
            "validation_code": str(requirements["validation_code"]),
            "code": str(requirements["artifact_missing_code"]),
            "owner": str(requirements["artifact_owner"]),
        }
    return None


def _reopen_incomplete_declared_phases(todos: list[dict[str, Any]]) -> bool:
    """Reopen a completed phase when its declared evidence is incomplete."""

    changed = False
    for todo in todos:
        if str(todo.get("status") or "") != "done":
            continue
        binding = _machine_phase_binding(todo)
        requirements = binding[1].get("completion_requirements") if binding else None
        if not isinstance(requirements, dict):
            continue
        context = dict(todo.get("context")) if isinstance(todo.get("context"), dict) else {}
        blocker = declared_phase_completion_blocker(todo)
        if blocker is None:
            if context.pop("completion_gate", None) is not None:
                todo["context"] = context
                changed = True
            continue

        todo["status"] = "planned"
        todo["phase_status"] = "planned"
        todo["validation_status"] = "unknown"
        todo["validation_summary"] = blocker["validation_code"]
        context["completion_gate"] = {
            "status": "blocked",
            "code": blocker["code"],
            "owner": blocker["owner"],
        }
        todo["context"] = context
        changed = True
    return changed


def _prepare_declared_dependencies(
    todos: list[dict[str, Any]],
    todo: dict[str, Any],
) -> tuple[bool, str | None, str | None]:
    """Validate and bind every activation dependency declared by a phase."""

    phase_binding = _machine_phase_binding(todo)
    if not phase_binding:
        return True, None, None
    _, phase_contract = phase_binding
    dependencies = phase_contract.get("activation_dependencies") or []
    if not dependencies:
        return True, None, None

    context = dict(todo.get("context")) if isinstance(todo.get("context"), dict) else {}
    for declared in dependencies:
        if _context_matches(todo, declared.get("skip_if_context_equals")):
            continue
        required_phase = str(declared["phase_id"])
        dependency = _latest_same_chain_dependency(
            todos,
            todo,
            phase_id=required_phase,
            scope_policy=str(declared["scope_policy"]),
        )
        if dependency is None:
            if declared.get("optional_when_absent") is True:
                continue
            return False, str(declared["gate_code"]), required_phase
        if str(dependency.get("status") or "") != "done":
            return False, str(declared["gate_code"]), required_phase

        artifact = _verified_artifact(
            dependency,
            selector=dict(declared["artifact"]),
        )
        if artifact is None:
            return False, str(declared["gate_code"]), required_phase

        context[str(declared["context_artifact_key"])] = artifact
        context[str(declared["context_dependency_key"])] = {
            "todo_id": str(dependency.get("id") or ""),
            "phase_id": required_phase,
            "status": "done",
        }

        input_mode = str(declared.get("input_artifacts_mode") or "none")
        if input_mode == "replace":
            context["input_artifacts"] = [artifact["path"]]
        elif input_mode == "append":
            raw_inputs = context.get("input_artifacts")
            if isinstance(raw_inputs, list):
                input_artifacts = [
                    str(path) for path in raw_inputs if str(path).strip()
                ]
            elif isinstance(raw_inputs, str) and raw_inputs.strip():
                input_artifacts = [raw_inputs.strip()]
            else:
                input_artifacts = []
            if artifact["path"] not in input_artifacts:
                input_artifacts.append(artifact["path"])
            context["input_artifacts"] = input_artifacts

        command_binding = declared.get("command_binding")
        if isinstance(command_binding, dict):
            contract_key = str(command_binding["contract_key"])
            canonical = dict(
                (phase_contract.get("command_contracts") or {}).get(
                    contract_key, {}
                )
            )
            existing = context.get(contract_key)
            command_contract = {
                **(dict(existing) if isinstance(existing, dict) else {}),
                **canonical,
            }
            command_contract[str(command_binding["artifact_field"])] = artifact
            required_args = [
                str(value)
                for value in command_contract.get("required_args") or []
                if str(value).strip()
            ]
            for required in command_binding.get("extend_required_args") or []:
                if required not in required_args:
                    required_args.append(required)
            command_contract["required_args"] = required_args
            context[contract_key] = command_contract

    context.pop("dependency_gate", None)
    todo["context"] = context
    return True, None, None


def _hold_behind_dependency(
    todo: dict[str, Any], *, code: str, required_phase: str
) -> None:
    if str(todo.get("status") or "") == "pending":
        todo["status"] = "planned"
        todo["phase_status"] = "planned"
    context = dict(todo.get("context")) if isinstance(todo.get("context"), dict) else {}
    context["dependency_gate"] = {
        "status": "blocked",
        "code": code,
        "required_phase": required_phase,
    }
    todo["context"] = context


def _declared_dependencies_ready(
    todos: list[dict[str, Any]], todo: dict[str, Any]
) -> bool:
    ready, code, required_phase = _prepare_declared_dependencies(todos, todo)
    if ready:
        return True
    _hold_behind_dependency(
        todo,
        code=str(code or "declared_dependency_incomplete"),
        required_phase=str(required_phase or "declared_dependency"),
    )
    return False


def _awaits_declared_review_selection(todo: dict[str, Any]) -> bool:
    context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
    phase_binding = _machine_phase_binding(todo)
    recipient = (
        phase_binding[1].get("selection_recipient")
        if phase_binding is not None
        else None
    )
    if not isinstance(recipient, dict):
        return False
    if not all(
        context.get(field) is True
        for field in recipient["required_true_context_fields"]
    ):
        return False
    selected_context_field = recipient["context_bindings"]["selection_id"]
    return not str(context.get(selected_context_field) or "").strip()


def _todo_failure_scope(todo: dict[str, Any]) -> tuple[str, ...]:
    """Return the artifact-sequential scope in which failure may propagate."""

    context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
    workflow = str(todo.get("workflow") or context.get("workflow") or "").strip()
    if not workflow:
        # Pre-phase legacy todos have no workflow metadata.  They retain their
        # historical sequential behavior, but cannot affect workflow-scoped
        # plans (or vice versa).
        return ("legacy",)
    workflow_instance = str(
        todo.get("workflow_instance_id")
        or context.get("workflow_instance_id")
        or ""
    ).strip()
    return ("workflow", workflow, workflow_instance)


def cancel_downstream_after_first_failure(todos: list[dict[str, Any]]) -> bool:
    """Cancel later todos after a failure in the same workflow instance.

    The agent workflow is artifact-sequential: downstream todos must consume
    approved upstream artifacts, not synthesize missing facts after a failure.
    Historical failures from a superseded target are outside the new target's
    artifact chain and must never cancel it.
    """

    failed_scopes: set[tuple[str, ...]] = set()
    changed = False
    for todo in todos:
        status = str(todo.get("status") or "")
        if status == "failed":
            failed_scopes.add(_todo_failure_scope(todo))
            continue
        if (
            _todo_failure_scope(todo) not in failed_scopes
            or status in TERMINAL_TODO_STATUSES
        ):
            continue

        todo["status"] = "cancelled"
        todo["phase_status"] = "cancelled"
        todo["validation_status"] = "fail"
        todo["validation_summary"] = "blocked_by_failed_dependency"
        todo["result"] = (
            "This step was not executed because an upstream Todo failed and "
            "no approved artifact or identity is available. Downstream "
            "experimental design cannot continue."
        )
        changed = True
    return changed


def sync_phase_plan(
    todos: Iterable[dict[str, Any]],
    phase_plan: Iterable[dict[str, Any]] | None,
    *,
    active_phase: str | None = None,
) -> list[PhasePlanItem]:
    """Synchronize phase-plan rows from todo state without auto-activating planned phases."""

    active_phase = str(active_phase) if active_phase else None
    phase_status_by_id: dict[str, str] = {}
    validation_status_by_id: dict[str, str] = {}
    validation_summary_by_id: dict[str, str] = {}
    for todo in todos:
        phase_id = _todo_phase_id(todo)
        if not phase_id:
            continue
        phase_status_by_id[phase_id] = canonical_phase_status(todo)
        if todo.get("validation_status"):
            validation_status_by_id[phase_id] = str(todo["validation_status"])
        if todo.get("validation_summary"):
            validation_summary_by_id[phase_id] = str(todo["validation_summary"])

    synced: list[PhasePlanItem] = []
    for item in list(phase_plan or []):
        updated = dict(item)
        phase_id = updated.get("phase_id")
        phase_key = str(phase_id) if phase_id else None
        if phase_key and phase_key in phase_status_by_id:
            updated["phase_status"] = phase_status_by_id[phase_key]
        if phase_key and phase_key in validation_status_by_id:
            updated["validation_status"] = validation_status_by_id[phase_key]
        if phase_key and phase_key in validation_summary_by_id:
            updated["validation_summary"] = validation_summary_by_id[phase_key]

        is_active = bool(
            phase_key
            and active_phase
            and phase_key == active_phase
            and updated.get("phase_status") in ACTIVE_PHASE_STATUSES
        )
        updated["is_active"] = is_active
        synced.append(updated)
    return synced


def close_idle_phase_state(state: AgentState) -> dict[str, Any]:
    """Clear stale active phase markers when no todo is actively running/pending."""

    todos = normalize_todos(state.get("todos"))
    normalize_todo_phase_statuses(todos)
    cancel_downstream_after_first_failure(todos)
    normalize_todo_phase_statuses(todos)
    active_phase = derive_active_phase(todos)
    phase_plan = sync_phase_plan(
        todos,
        state.get("phase_plan") or [],
        active_phase=active_phase,
    )
    return {
        "todos": todos,
        "current_todo": state.get("current_todo") if active_phase else None,
        "active_phase": active_phase,
        "phase_plan": phase_plan,
    }


def mark_todo_done_and_close_phase(
    state: AgentState,
    *,
    todo_id: str | None,
    result: Any = None,
    validation_status: str | None = None,
    validation_summary: str | None = None,
    selection_receipt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Mark one todo done, close its phase, and clear phase activity if the run is idle.

    ``selection_receipt`` is an optional control-plane audit object.  It is
    copied into the closed Todo context so the ordinary ``todo_upsert`` event
    persists the complete reviewed selection for history replay.  Keeping this
    data on the Todo (rather than only in process-local DBTL memory) is
    important for checkpointed tool-level resumes, which do not emit a second
    synthetic ``tool_call_end`` event.
    """

    todos = normalize_todos(state.get("todos"))
    if todo_id is not None:
        for todo in todos:
            if str(todo.get("id")) != str(todo_id):
                continue
            todo["status"] = "done"
            todo["phase_status"] = "done"
            normalized_result = _normalize_todo_result(result)
            if normalized_result:
                todo["result"] = normalized_result
            if isinstance(selection_receipt, Mapping):
                todo_context = (
                    dict(todo.get("context"))
                    if isinstance(todo.get("context"), dict)
                    else {}
                )
                todo_context["selection_receipt"] = copy.deepcopy(
                    dict(selection_receipt)
                )
                todo["context"] = todo_context
            if validation_status:
                todo["validation_status"] = validation_status
            if validation_summary:
                todo["validation_summary"] = validation_summary
            break

    normalize_todo_phase_statuses(todos)
    cancel_downstream_after_first_failure(todos)
    normalize_todo_phase_statuses(todos)
    active_phase = derive_active_phase(todos)
    phase_plan = sync_phase_plan(
        todos,
        state.get("phase_plan") or [],
        active_phase=active_phase,
    )
    return {
        "todos": todos,
        "current_todo": None,
        "active_phase": active_phase,
        "phase_plan": phase_plan,
    }


def mark_todo_failed_and_close_phase(
    state: AgentState,
    *,
    todo_id: str | None,
    result: Any = None,
    validation_summary: str | None = None,
) -> dict[str, Any]:
    """Mark one todo failed, close its phase, and clear activity if idle."""

    todos = normalize_todos(state.get("todos"))
    if todo_id is not None:
        for todo in todos:
            if str(todo.get("id")) != str(todo_id):
                continue
            todo["status"] = "failed"
            todo["phase_status"] = "failed"
            normalized_result = _normalize_todo_result(result)
            if normalized_result:
                todo["result"] = normalized_result
            todo["validation_status"] = "fail"
            if validation_summary:
                todo["validation_summary"] = validation_summary
            break

    normalize_todo_phase_statuses(todos)
    cancel_downstream_after_first_failure(todos)
    normalize_todo_phase_statuses(todos)
    active_phase = derive_active_phase(todos)
    phase_plan = sync_phase_plan(
        todos,
        state.get("phase_plan") or [],
        active_phase=active_phase,
    )
    return {
        "todos": todos,
        "current_todo": None,
        "active_phase": active_phase,
        "phase_plan": phase_plan,
    }


def _sequence_phase_role(todo: Mapping[str, Any]) -> str:
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    return str(context.get("sequence_phase_role") or "").strip()


def _workflow_run_id(todo: Mapping[str, Any]) -> str:
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    return str(
        todo.get("workflow_run_id") or context.get("workflow_run_id") or ""
    ).strip()


def _selected_identity_child_key(item: Mapping[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(item.get("requested_target") or "").strip(),
        str(item.get("candidate_id") or "").strip(),
        str(item.get("accession") or "").strip(),
        str(item.get("sequence_sha256") or "").strip().lower(),
    )


def materialize_sequence_candidate_control_todo(
    state: AgentState,
    *,
    aggregate: Mapping[str, Any],
) -> dict[str, Any]:
    """Persist exactly one review-only control for a completed discovery cohort.

    The aggregate bytes are produced and immutably written by ``tools_node``;
    this helper only projects their already-validated private binding into the
    durable Todo state. Replays may present the same aggregate again, but a
    conflicting second control for one workflow Run is control-plane
    corruption and fails closed.
    """

    todos = normalize_todos(state.get("todos"))
    run_id = str(aggregate.get("workflow_run_id") or "").strip()
    workflow_instance_id = str(
        aggregate.get("workflow_instance_id") or ""
    ).strip()
    requested_targets = aggregate.get("requested_targets")
    private_review = aggregate.get("review_input")
    artifact_binding = aggregate.get("candidate_set_artifacts")
    if (
        not run_id
        or not workflow_instance_id
        or not isinstance(requested_targets, list)
        or not requested_targets
        or any(not str(target or "").strip() for target in requested_targets)
        or len({str(target).strip() for target in requested_targets})
        != len(requested_targets)
        or not isinstance(private_review, Mapping)
        or not isinstance(artifact_binding, Mapping)
    ):
        raise RuntimeError("invalid_sequence_candidate_cohort_aggregate")
    normalized_targets = [str(target).strip() for target in requested_targets]
    review_artifact = artifact_binding.get("review_payload")
    review_sha256 = str(
        review_artifact.get("sha256")
        if isinstance(review_artifact, Mapping)
        else ""
    ).strip().lower()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", review_sha256):
        raise RuntimeError("invalid_sequence_candidate_cohort_review_binding")
    review_reference = review_sha256.removeprefix("sha256:")

    discoveries = [
        todo
        for todo in todos
        if _workflow_run_id(todo) == run_id
        and _sequence_phase_role(todo) == _SEQUENCE_DISCOVERY_ROLE
    ]
    if not discoveries or any(
        str(todo.get("status") or "") != "done"
        or not isinstance(
            (
                todo.get("context")
                if isinstance(todo.get("context"), Mapping)
                else {}
            ).get("sequence_candidate_discovery"),
            Mapping,
        )
        for todo in discoveries
    ):
        raise RuntimeError("sequence_candidate_discovery_cohort_incomplete")
    discovery_targets = [
        str(
            todo.get("requested_target")
            or (
                todo.get("context")
                if isinstance(todo.get("context"), Mapping)
                else {}
            ).get("requested_target")
            or ""
        ).strip()
        for todo in discoveries
    ]
    if discovery_targets != normalized_targets:
        raise RuntimeError("sequence_candidate_discovery_target_order_mismatch")

    existing_controls = [
        todo
        for todo in todos
        if _workflow_run_id(todo) == run_id
        and _sequence_phase_role(todo) == _SEQUENCE_CANDIDATE_CONTROL_ROLE
    ]
    if len(existing_controls) > 1:
        raise RuntimeError("multiple_sequence_candidate_control_todos")
    if existing_controls:
        existing = existing_controls[0]
        context = (
            existing.get("context")
            if isinstance(existing.get("context"), Mapping)
            else {}
        )
        if (
            existing.get("workflow_instance_id") != workflow_instance_id
            or context.get("requested_targets") != normalized_targets
            or context.get("candidate_set_artifacts") != artifact_binding
            or context.get("candidate_set_private_review") != private_review
            or context.get("candidate_set_review_reference_sha256")
            != review_reference
        ):
            raise RuntimeError("conflicting_sequence_candidate_control_todo")
        normalize_todo_phase_statuses(todos)
        active_phase = derive_active_phase(todos)
        return {
            "todos": todos,
            "current_todo": state.get("current_todo"),
            "active_phase": active_phase,
            "phase_plan": sync_phase_plan(
                todos,
                state.get("phase_plan") or [],
                active_phase=active_phase,
            ),
        }

    template = discoveries[0]
    template_context = (
        dict(template.get("context"))
        if isinstance(template.get("context"), Mapping)
        else {}
    )
    for field in (
        "requested_target",
        "requested_target_raw",
        "target",
        "target_slug",
        "sequence_candidate_discovery",
        "selection_receipt",
        "selected_identity_authority",
    ):
        template_context.pop(field, None)
    control_id_digest = hashlib.sha256(
        json.dumps(
            {
                "workflow_run_id": run_id,
                "workflow_instance_id": workflow_instance_id,
                "requested_targets": normalized_targets,
                "review_reference": review_reference,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    context = {
        **template_context,
        "workflow": "gene-assembly-workflow",
        "workflow_run_id": run_id,
        "workflow_instance_id": workflow_instance_id,
        "phase_id": _SEQUENCE_IDENTITY_PHASE_ID,
        "stage": "sequence_candidate_selection",
        "stage_skill": "multi-source-sequence-search",
        "todo_type": "sequence_candidate_set_control",
        "review_type": "sequence_selection",
        "requires_sequence_selection_review": True,
        "must_call_tools": True,
        "sequence_resolution_mode": "candidate_set_selection",
        "sequence_phase_role": _SEQUENCE_CANDIDATE_CONTROL_ROLE,
        "requested_targets": normalized_targets,
        "sequence_candidate_requested_targets": normalized_targets,
        "source_discovery_todo_ids": [
            str(todo.get("id") or "") for todo in discoveries
        ],
        "candidate_set_artifacts": copy.deepcopy(dict(artifact_binding)),
        "candidate_set_private_review": copy.deepcopy(dict(private_review)),
        "candidate_set_review_reference_sha256": review_reference,
    }
    control: dict[str, Any] = {
        "id": f"sequence-candidate-control-{control_id_digest[:20]}",
        "name": "Select public sequence candidates",
        "description": (
            "Review the immutable public sequence candidate cohort and select "
            "one or more eligible rows. Every selected row remains an "
            "independent sequence identity."
        ),
        "workflow": "gene-assembly-workflow",
        "workflow_run_id": run_id,
        "workflow_instance_id": workflow_instance_id,
        "phase_id": _SEQUENCE_IDENTITY_PHASE_ID,
        "phase_name": "Select exact public sequence candidates",
        "phase_index": template.get("phase_index") or 1,
        "phase_total": template.get("phase_total") or 1,
        "stage": "sequence_candidate_selection",
        "stage_skill": "multi-source-sequence-search",
        "todo_type": "sequence_candidate_set_control",
        # The delegated uniprot-search interaction is authorized by the exact
        # multi-source execution contract; do not expand the assigned Skill set.
        "skills": ["multi-source-sequence-search"],
        "tools": ["request_expert_review"],
        "review_type": "sequence_selection",
        "requested_targets": normalized_targets,
        "status": "planned",
        "phase_status": "planned",
        "result": None,
        "validation_status": "unknown",
        "context": context,
    }
    insert_at = max(todos.index(todo) for todo in discoveries) + 1
    todos.insert(insert_at, control)
    normalize_todo_phase_statuses(todos)
    active_phase = derive_active_phase(todos)
    return {
        "todos": todos,
        "current_todo": state.get("current_todo"),
        "active_phase": active_phase,
        "phase_plan": sync_phase_plan(
            todos,
            state.get("phase_plan") or [],
            active_phase=active_phase,
        ),
    }


def materialize_sequence_candidate_identity_todos(
    state: AgentState,
    todos: list[dict[str, Any]],
) -> bool:
    """Fan one reviewed cohort row into one exact selected-identity Todo."""

    changed = False
    controls = [
        todo
        for todo in todos
        if _sequence_phase_role(todo) == _SEQUENCE_CANDIDATE_CONTROL_ROLE
        and str(todo.get("status") or "") == "done"
    ]
    for control in controls:
        receipt = valid_persisted_sequence_candidate_set_receipt(control)
        if receipt is None:
            continue
        selected = receipt.get("selected_target_identity_set")
        if not isinstance(selected, list) or not selected:
            continue
        run_id = str(receipt.get("workflow_run_id") or "").strip()
        discovery_by_target: dict[str, dict[str, Any]] = {}
        for candidate in todos:
            if (
                _workflow_run_id(candidate) == run_id
                and _sequence_phase_role(candidate) == _SEQUENCE_DISCOVERY_ROLE
            ):
                context = (
                    candidate.get("context")
                    if isinstance(candidate.get("context"), Mapping)
                    else {}
                )
                target = str(
                    candidate.get("requested_target")
                    or context.get("requested_target")
                    or ""
                ).strip()
                if target and target not in discovery_by_target:
                    discovery_by_target[target] = candidate
        existing_keys = {
            _selected_identity_child_key(
                (todo.get("context") or {}).get("selected_identity_authority")
            )
            for todo in todos
            if _workflow_run_id(todo) == run_id
            and _sequence_phase_role(todo) == _SEQUENCE_SELECTED_IDENTITY_ROLE
            and isinstance(todo.get("context"), Mapping)
            and isinstance(
                todo["context"].get("selected_identity_authority"), Mapping
            )
        }
        children: list[dict[str, Any]] = []
        for selected_row in selected:
            if not isinstance(selected_row, Mapping):
                continue
            key = _selected_identity_child_key(selected_row)
            if not all(key) or key in existing_keys:
                continue
            target = key[0]
            template = discovery_by_target.get(target)
            if template is None:
                continue
            child = copy.deepcopy(template)
            context = (
                dict(child.get("context"))
                if isinstance(child.get("context"), Mapping)
                else {}
            )
            candidate_digest = hashlib.sha256(
                json.dumps(
                    {
                        "requested_target": key[0],
                        "candidate_id": key[1],
                        "accession": key[2],
                        "sequence_sha256": key[3],
                        "workflow_instance_id": selected_row.get(
                            "workflow_instance_id"
                        ),
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            target_slug = re.sub(r"[^A-Za-z0-9]+", "_", target).strip("_").lower()
            output_slug = f"{target_slug or 'target'}_{candidate_digest[:16]}"
            child_id = f"sequence-selected-{candidate_digest[:20]}"
            child["id"] = child_id
            child["name"] = f"Resolve selected {target} identity ({key[2]})"
            child["description"] = (
                "Resolve the exact candidate-set row into one hash-bound "
                "sequence_identity.v3 artifact. The candidate-set receipt is the "
                "sole approval only when every selected-row and resolver binding "
                "matches exactly; otherwise final identity review remains required."
            )
            child["status"] = "planned"
            child["phase_status"] = "planned"
            child["result"] = None
            child["validation_status"] = "unknown"
            child.pop("validation_summary", None)
            child["workflow_instance_id"] = str(
                selected_row.get("workflow_instance_id") or ""
            )
            child["workflow_run_id"] = run_id
            child["requested_target"] = target
            for stale_key in (
                "sequence_candidate_discovery",
                "candidate_set_artifacts",
                "selection_receipt",
                "completion_gate",
                "dependency_gate",
            ):
                context.pop(stale_key, None)
            authority = {
                "candidate_id": key[1],
                "accession": key[2],
                "sequence_sha256": key[3],
                "requested_target": target,
                "workflow_run_id": run_id,
                "workflow_instance_id": child["workflow_instance_id"],
                "source_control_todo_id": str(control.get("id") or ""),
                "source_receipt_sha256": str(
                    receipt.get("receipt_sha256") or ""
                ),
            }
            context.update(
                {
                    "workflow": "gene-assembly-workflow",
                    "workflow_run_id": run_id,
                    "workflow_instance_id": child["workflow_instance_id"],
                    "requested_target": target,
                    "requested_target_raw": target,
                    "target": target,
                    "requested_sequence_accession": key[2],
                    "requested_sequence_accessions": [key[2]],
                    "sequence_resolution_mode": "selected_identity",
                    "sequence_phase_role": _SEQUENCE_SELECTED_IDENTITY_ROLE,
                    "selected_sequence_accession": key[2],
                    "selected_sequence_candidate_id": key[1],
                    "selected_sequence_sha256": key[3],
                    # Candidate-set rows are already bound to an exact ENA/
                    # INSDC accession.  The selected-identity child must
                    # continue through the direct ENA fetch branch; rerunning
                    # the UniProt bridge here both violates the accession
                    # authority and leaves the canonical route ambiguous.
                    "phase01_uniprot_route": "ena_direct",
                    "sequence_output_slug": output_slug,
                    "selected_identity_authority": authority,
                    "requires_sequence_selection_review": True,
                    "must_call_tools": True,
                }
            )
            child["context"] = context
            children.append(child)
            existing_keys.add(key)
        if not children:
            continue
        control_index = todos.index(control)
        todos[control_index + 1 : control_index + 1] = children
        changed = True
    return changed


def apply_sequence_candidate_cohort_gates(
    todos: list[dict[str, Any]],
) -> bool:
    """Hold every Phase 02+ Todo until the entire Phase 01 cohort is approved."""

    changed = False
    run_ids = {
        _workflow_run_id(todo)
        for todo in todos
        if _workflow_run_id(todo)
        and _sequence_phase_role(todo) == _SEQUENCE_DISCOVERY_ROLE
    }
    for run_id in run_ids:
        cohort = [todo for todo in todos if _workflow_run_id(todo) == run_id]
        discoveries = [
            todo
            for todo in cohort
            if _sequence_phase_role(todo) == _SEQUENCE_DISCOVERY_ROLE
        ]
        controls = [
            todo
            for todo in cohort
            if _sequence_phase_role(todo) == _SEQUENCE_CANDIDATE_CONTROL_ROLE
        ]
        selected = [
            todo
            for todo in cohort
            if _sequence_phase_role(todo) == _SEQUENCE_SELECTED_IDENTITY_ROLE
        ]
        discovery_ready = bool(discoveries) and all(
            str(todo.get("status") or "") == "done"
            and isinstance(
                (
                    todo.get("context")
                    if isinstance(todo.get("context"), Mapping)
                    else {}
                ).get("sequence_candidate_discovery"),
                Mapping,
            )
            for todo in discoveries
        )
        control_ready = len(controls) == 1 and (
            valid_persisted_sequence_candidate_set_receipt(controls[0])
            is not None
        )
        expected_selected_count = 0
        if control_ready:
            receipt = valid_persisted_sequence_candidate_set_receipt(controls[0])
            expected_selected_count = len(
                (receipt or {}).get("selected_target_identity_set") or []
            )
        selected_ready = bool(expected_selected_count) and (
            len(selected) == expected_selected_count
            and all(str(todo.get("status") or "") == "done" for todo in selected)
        )
        cohort_ready = discovery_ready and control_ready and selected_ready
        for todo in cohort:
            role = _sequence_phase_role(todo)
            if role in {
                _SEQUENCE_DISCOVERY_ROLE,
                _SEQUENCE_CANDIDATE_CONTROL_ROLE,
                _SEQUENCE_SELECTED_IDENTITY_ROLE,
            }:
                continue
            if _todo_phase_id(todo) == _SEQUENCE_IDENTITY_PHASE_ID:
                continue
            context = (
                dict(todo.get("context"))
                if isinstance(todo.get("context"), Mapping)
                else {}
            )
            gate = context.get("sequence_candidate_cohort_gate")
            if cohort_ready:
                if gate is not None:
                    context.pop("sequence_candidate_cohort_gate", None)
                    todo["context"] = context
                    changed = True
                continue
            projected = {
                "status": "blocked",
                "code": _SEQUENCE_COHORT_GATE_CODE,
                "workflow_run_id": run_id,
            }
            if gate != projected:
                context["sequence_candidate_cohort_gate"] = projected
                todo["context"] = context
                changed = True
            if str(todo.get("status") or "") == "pending":
                todo["status"] = "planned"
                todo["phase_status"] = "planned"
                changed = True
    return changed


def sequence_candidate_cohort_todo_is_blocked(todo: Mapping[str, Any]) -> bool:
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    gate = context.get("sequence_candidate_cohort_gate")
    return bool(
        isinstance(gate, Mapping)
        and gate.get("status") == "blocked"
        and gate.get("code") == _SEQUENCE_COHORT_GATE_CODE
    )


def phase01_terminal_todo_is_blocked(todo: Mapping[str, Any]) -> bool:
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    gate = context.get("phase01_terminal_gate")
    return bool(
        isinstance(gate, Mapping)
        and gate.get("status") == "blocked"
        and gate.get("code") == _PHASE01_TERMINAL_GATE_CODE
    )


def _selected_identity_authority_key(
    authority: Mapping[str, Any] | None,
) -> tuple[str, str, str, str, str]:
    """Return the immutable candidate-set row key carried by one identity."""

    value = authority if isinstance(authority, Mapping) else {}
    return (
        str(value.get("workflow_instance_id") or "").strip(),
        str(value.get("requested_target") or "").strip(),
        str(value.get("candidate_id") or "").strip(),
        str(value.get("accession") or "").strip(),
        str(value.get("sequence_sha256") or "").strip().lower(),
    )


def _selected_receipt_row_key(row: Mapping[str, Any] | None) -> tuple[str, str, str, str, str]:
    """Return the same key for one persisted candidate-set receipt row."""

    value = row if isinstance(row, Mapping) else {}
    return (
        str(value.get("workflow_instance_id") or "").strip(),
        str(value.get("requested_target") or "").strip(),
        str(value.get("candidate_id") or "").strip(),
        str(value.get("accession") or "").strip(),
        str(value.get("sequence_sha256") or "").strip().lower(),
    )


def _validated_selected_identity_cohort(
    state: AgentState,
    todos: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[tuple[str, str, str, str, str], dict[str, Any]]] | None:
    """Return the exact receipt-backed selected-identity cohort or fail closed.

    This is the only bridge from Phase 01 to Phase 02.  A selected identity is
    eligible only after its own resolver has recorded a materialized V3
    approval.  Matching merely by target would merge same-target multi-select
    rows, so the candidate ID, accession, sequence digest, workflow Run and
    child workflow instance all participate in the key.
    """

    controls = [
        todo
        for todo in todos
        if _sequence_phase_role(todo) == _SEQUENCE_CANDIDATE_CONTROL_ROLE
        and str(todo.get("status") or "") == "done"
    ]
    if len(controls) != 1:
        return None
    control = controls[0]
    receipt = valid_persisted_sequence_candidate_set_receipt(control)
    if receipt is None:
        return None
    selected_raw = receipt.get("selected_target_identity_set")
    run_id = str(receipt.get("workflow_run_id") or "").strip()
    receipt_sha256 = str(receipt.get("receipt_sha256") or "").strip().lower()
    if (
        not run_id
        or not receipt_sha256
        or not isinstance(selected_raw, list)
        or not selected_raw
        or not all(isinstance(row, Mapping) for row in selected_raw)
    ):
        return None
    selected = [dict(row) for row in selected_raw]
    row_keys = [_selected_receipt_row_key(row) for row in selected]
    if any(not all(key) for key in row_keys) or len(set(row_keys)) != len(row_keys):
        return None

    children = [
        todo
        for todo in todos
        if _workflow_run_id(todo) == run_id
        and _sequence_phase_role(todo) == _SEQUENCE_SELECTED_IDENTITY_ROLE
    ]
    if len(children) != len(selected) or any(
        str(todo.get("status") or "") != "done" for todo in children
    ):
        return None
    children_by_key: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    for child in children:
        context = (
            child.get("context") if isinstance(child.get("context"), Mapping) else {}
        )
        authority = context.get("selected_identity_authority")
        key = _selected_identity_authority_key(authority)
        if (
            not all(key)
            or key in children_by_key
            or not isinstance(authority, Mapping)
            or str(authority.get("workflow_run_id") or "").strip() != run_id
            or str(authority.get("source_receipt_sha256") or "").strip().lower()
            != receipt_sha256
            or str(child.get("workflow_instance_id") or "").strip() != key[0]
        ):
            return None
        children_by_key[key] = child
    if set(children_by_key) != set(row_keys):
        return None

    evidence_state = {**dict(state), "todos": todos}
    for row, key in zip(selected, row_keys, strict=True):
        child = children_by_key[key]
        evidence = latest_approved_sequence_identity_evidence(evidence_state, child)
        review = evidence.get("review_data")
        source = review.get("source") if isinstance(review, Mapping) else None
        sequence = review.get("selected_sequence") if isinstance(review, Mapping) else None
        if (
            str(evidence.get("source_review_todo_id") or "")
            != str(child.get("id") or "")
            or not isinstance(review, Mapping)
            or not isinstance(source, Mapping)
            or not isinstance(sequence, Mapping)
            or str(review.get("requested_target") or "").strip() != key[1]
            or str(source.get("accession_version") or source.get("accession") or "").strip()
            != key[3]
            or str(sequence.get("sha256") or "").strip().lower()
            not in {key[4], key[4].removeprefix("sha256:")}
        ):
            return None
    retained = retained_sequence_panel_identity_rows(todos, selected, run_id)
    if retained is None:
        return None
    return control, receipt, retained, {
        _selected_receipt_row_key(row): children_by_key[_selected_receipt_row_key(row)]
        for row in retained
    }


def _selected_identity_panel_is_pending(
    todos: list[dict[str, Any]],
    run_id: str,
) -> bool:
    """Return whether a requested panel still owns the next approval boundary.

    Candidate-set selection and panel selection are deliberately distinct
    receipts.  A selected identity can be complete enough for Phase 02 while
    the user still has to narrow the panel.  Never fan that identity into host
    or downstream Todos until the panel's own receipt is valid.
    """

    selected_children = [
        todo
        for todo in todos
        if _workflow_run_id(todo) == run_id
        and _sequence_phase_role(todo) == _SEQUENCE_SELECTED_IDENTITY_ROLE
    ]
    if not selected_children or not any(
        sequence_panel_is_explicitly_requested(todo)
        for todo in selected_children
    ):
        return False
    panels = [
        todo
        for todo in todos
        if _workflow_run_id(todo) == run_id
        and str(
            todo.get("todo_type")
            or (
                todo.get("context", {}).get("todo_type")
                if isinstance(todo.get("context"), Mapping)
                else ""
            )
            or ""
        )
        == "sequence_panel_selection"
    ]
    return len(panels) != 1 or valid_persisted_sequence_panel_receipt(panels[0]) is None


def _phase02_host_authority(
    *,
    control: Mapping[str, Any],
    receipt: Mapping[str, Any],
    selected_row: Mapping[str, Any],
    source_identity_todo: Mapping[str, Any],
) -> dict[str, str]:
    """Create the immutable lineage attached to one host-confirmation child."""

    key = _selected_receipt_row_key(selected_row)
    return {
        "workflow_run_id": str(receipt.get("workflow_run_id") or "").strip(),
        "workflow_instance_id": key[0],
        "requested_target": key[1],
        "candidate_id": key[2],
        "accession": key[3],
        "sequence_sha256": key[4],
        "source_control_todo_id": str(control.get("id") or "").strip(),
        "source_receipt_sha256": str(receipt.get("receipt_sha256") or "").strip(),
        "source_identity_todo_id": str(source_identity_todo.get("id") or "").strip(),
    }


def _selected_identity_output_slug(source_identity_todo: Mapping[str, Any]) -> str | None:
    """Return the exact instance-scoped filename slug minted in Phase 01.

    A target label is not unique: a candidate-set review may select two GFP
    records.  The Phase-01 child therefore owns the only safe output namespace
    for its approved identity and every downstream per-identity child must
    retain that namespace rather than reconstructing ``target_slug``.
    """

    context = (
        source_identity_todo.get("context")
        if isinstance(source_identity_todo.get("context"), Mapping)
        else {}
    )
    slug = str(context.get("sequence_output_slug") or "").strip()
    return slug if re.fullmatch(r"[a-z0-9][a-z0-9_]{0,127}", slug) else None


def _host_authority_key(authority: Mapping[str, Any] | None) -> tuple[str, str, str, str, str]:
    """Use the candidate-set identity tuple for a Phase-02 child."""

    return _selected_identity_authority_key(authority)


def materialize_selected_identity_host_confirmation_todos(
    state: AgentState,
    todos: list[dict[str, Any]],
) -> bool:
    """Fan receipt-backed selected identities into exact Phase-02 host Todos.

    The planner-owned host Todo is an unbound parent placeholder.  It is never
    allowed to consume a selected child approval.  Once *all* selected child
    identities are validated, it is superseded and replaced by one sequential
    host decision Todo per identity.  The scheduler's one-running-Todo rule
    then naturally presents the cards one at a time.
    """

    cohort = _validated_selected_identity_cohort(state, todos)
    if cohort is None:
        return False
    control, receipt, selected, children_by_key = cohort
    run_id = str(receipt.get("workflow_run_id") or "").strip()
    if _selected_identity_panel_is_pending(todos, run_id):
        # The explicit panel is a user narrowing boundary after the public
        # candidate-set receipt.  Do not replace it with host confirmations.
        return False

    host_children = [
        todo
        for todo in todos
        if _workflow_run_id(todo) == run_id
        and isinstance(todo.get("context"), Mapping)
        and todo["context"].get("host_confirmation_role")
        == _HOST_SELECTED_IDENTITY_ROLE
    ]
    expected_authorities = {
        _selected_receipt_row_key(row): _phase02_host_authority(
            control=control,
            receipt=receipt,
            selected_row=row,
            source_identity_todo=children_by_key[_selected_receipt_row_key(row)],
        )
        for row in selected
    }
    if host_children:
        existing: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        for host in host_children:
            context = host.get("context") if isinstance(host.get("context"), Mapping) else {}
            authority = context.get("host_confirmation_authority")
            key = _host_authority_key(authority)
            if (
                not all(key)
                or key in existing
                or not isinstance(authority, Mapping)
                or dict(authority) != expected_authorities.get(key)
                or str(host.get("workflow_instance_id") or "").strip() != key[0]
                or str(host.get("requested_target") or "").strip() != key[1]
            ):
                return False
            existing[key] = host
        # A partial persisted fan-out is corrupt, not a cue to append a new
        # child against ambiguous review lineage.
        return False if set(existing) != set(expected_authorities) else False

    parent_hosts = [
        todo
        for todo in todos
        if _workflow_run_id(todo) in {"", run_id}
        and _todo_phase_id(todo) == _HOST_CONFIRMATION_PHASE_ID
        and not (
            isinstance(todo.get("context"), Mapping)
            and todo["context"].get("host_confirmation_role")
            == _HOST_SELECTED_IDENTITY_ROLE
        )
        and str(todo.get("status") or "") not in TERMINAL_TODO_STATUSES
    ]
    # A single-target plan has one unbound host template.  A grouped plan may
    # instead contain one planner-owned template per target/workflow instance.
    # Never choose arbitrarily between the latter: an ambiguous or foreign
    # parent could attach an expression-host decision to the wrong identity.
    if not parent_hosts or any(
        str(parent.get("status") or "") in ACTIVE_TODO_STATUSES
        for parent in parent_hosts
    ):
        return False

    selected_by_target: dict[str, list[dict[str, Any]]] = {}
    for row in selected:
        target = str(row.get("requested_target") or "").strip()
        if not target:
            return False
        selected_by_target.setdefault(target, []).append(row)

    parent_for_target: dict[str, dict[str, Any]] = {}
    if len(parent_hosts) == 1:
        # Preserve the legacy single parent template: it may have been created
        # before target-scoped host Todos were introduced, so its own target
        # text is not authority for the receipt-bound child.
        parent_for_target = {
            target: parent_hosts[0] for target in selected_by_target
        }
    else:
        for parent in parent_hosts:
            parent_context = (
                parent.get("context")
                if isinstance(parent.get("context"), Mapping)
                else {}
            )
            target = str(
                parent.get("requested_target")
                or parent_context.get("requested_target")
                or parent_context.get("target")
                or ""
            ).strip()
            if not target or target not in selected_by_target or target in parent_for_target:
                return False
            # Planner target templates and receipt-fanned selected identities
            # intentionally use different workflow-instance namespaces.  The
            # parent supplies only the target-scoped phase template; the child
            # below receives its immutable instance/candidate/hash authority
            # from the selected receipt.  Requiring equal instance ids here
            # would reject every valid grouped plan.
            parent_for_target[target] = parent
        if set(parent_for_target) != set(selected_by_target):
            return False

    children: list[dict[str, Any]] = []
    children_by_parent_id: dict[str, list[dict[str, Any]]] = {}
    for row in selected:
        key = _selected_receipt_row_key(row)
        authority = expected_authorities[key]
        source_output_slug = _selected_identity_output_slug(children_by_key[key])
        if source_output_slug is None:
            # Do not fall back to target_slug: it would alias same-target
            # selected identities and can overwrite a separately approved
            # identity artifact.
            return False
        parent = parent_for_target.get(authority["requested_target"])
        if parent is None:
            return False
        digest = hashlib.sha256(
            json.dumps(authority, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        child = copy.deepcopy(parent)
        context = (
            dict(child.get("context")) if isinstance(child.get("context"), Mapping) else {}
        )
        # Parent-scope host values and Phase-01-only gates must never become
        # an implicit selection for this distinct identity.
        for field in (
            "expression_host",
            "confirmed_expression_host",
            "expression_host_confirmation",
            "phase01_terminal_gate",
            "sequence_candidate_cohort_gate",
            # The planner-owned parent may also carry a global sequence-panel
            # request.  That panel is a distinct user interaction over the
            # parent's discovery scope, not an approval prerequisite for one
            # receipt-bound identity.  Copying its pending gate into a host
            # child makes the scheduler silently skip every child (and then
            # report an unfinished host Todo).  A child must own no panel
            # control-plane state at all.
            "sequence_panel_requested",
            "sequence_panel_request_source",
            "sequence_panel_gate",
            "sequence_panel_selection",
            "sequence_panel_sources",
            "sequence_panel_candidate_workflow_bindings",
            "sequence_panel_candidates_output_path",
            "sequence_panel_candidates_artifact_key",
            "sequence_panel_candidates_artifact",
            "sequence_panel_review_output_path",
            "sequence_panel_review_artifact_key",
            "sequence_panel_review_artifact",
        ):
            context.pop(field, None)
        # Panel bindings include dynamically named fields (for example
        # ``sequence_panel_source_1``).  Remove the entire namespaced family
        # rather than maintaining a fragile allowlist and accidentally
        # re-establishing parent panel scope on a host child.
        for field in list(context):
            if field.startswith("sequence_panel_"):
                context.pop(field, None)
        context.update(
            {
                "workflow": "gene-assembly-workflow",
                "workflow_run_id": run_id,
                "workflow_instance_id": authority["workflow_instance_id"],
                "requested_target": authority["requested_target"],
                "requested_target_raw": authority["requested_target"],
                "requested_variant": authority["requested_target"],
                "target": authority["requested_target"],
                "targets": [authority["requested_target"]],
                "requested_sequence_accession": authority["accession"],
                "requested_sequence_accessions": [authority["accession"]],
                "selected_sequence_accession": authority["accession"],
                "selected_sequence_candidate_id": authority["candidate_id"],
                "selected_sequence_sha256": authority["sequence_sha256"],
                "sequence_output_slug": source_output_slug,
                "host_confirmation_role": _HOST_SELECTED_IDENTITY_ROLE,
                "host_confirmation_authority": authority,
                "phase02_scope": "selected_identity",
                "must_call_tools": True,
            }
        )
        child.update(
            {
                "id": f"host-selected-{digest[:20]}",
                "name": (
                    "Confirm expression host for selected "
                    f"{authority['requested_target']} ({authority['accession']})"
                ),
                "description": (
                    "Choose the expression host for this one receipt-bound selected "
                    "identity. This choice applies only to the accession and sequence "
                    "digest shown here."
                ),
                "workflow": "gene-assembly-workflow",
                "workflow_run_id": run_id,
                "workflow_instance_id": authority["workflow_instance_id"],
                "requested_target": authority["requested_target"],
                "status": "planned",
                "phase_status": "planned",
                "result": None,
                "validation_status": "unknown",
                "context": context,
            }
        )
        child.pop("validation_summary", None)
        children.append(child)
        parent_id = str(parent.get("id") or "").strip()
        if not parent_id:
            return False
        children_by_parent_id.setdefault(parent_id, []).append(child)

    for parent in parent_hosts:
        parent_id = str(parent.get("id") or "").strip()
        parent_children = children_by_parent_id.get(parent_id)
        if not parent_children:
            return False
        parent_context = (
            dict(parent.get("context"))
            if isinstance(parent.get("context"), Mapping)
            else {}
        )
        parent_context.pop("phase01_terminal_gate", None)
        parent_context["phase02_host_fanout"] = {
            "status": "superseded",
            "workflow_run_id": run_id,
            "source_control_todo_id": str(control.get("id") or ""),
            "source_receipt_sha256": str(receipt.get("receipt_sha256") or ""),
            "selected_count": len(parent_children),
            "selected_host_todo_ids": [
                str(child.get("id") or "") for child in parent_children
            ],
        }
        parent["context"] = parent_context
        parent["status"] = "superseded"
        parent["phase_status"] = "superseded"
        parent["result"] = (
            "Replaced by receipt-bound expression-host confirmations for each "
            "selected sequence identity."
        )

    # Keep each child immediately after its own planner template.  This retains
    # the plan's target order while the scheduler still enforces one running
    # Todo at a time.
    materialized: list[dict[str, Any]] = []
    for todo in todos:
        materialized.append(todo)
        materialized.extend(
            children_by_parent_id.get(str(todo.get("id") or "").strip(), [])
        )
    todos[:] = materialized
    return True


def _phase03_codon_authority(
    host_todo: Mapping[str, Any],
) -> dict[str, str] | None:
    """Return the immutable identity-and-host boundary for one codon child."""

    context = host_todo.get("context") if isinstance(host_todo.get("context"), Mapping) else {}
    source = context.get("host_confirmation_authority")
    receipt = context.get("expression_host_confirmation")
    if not isinstance(source, Mapping) or not isinstance(receipt, Mapping):
        return None
    required = (
        "workflow_run_id",
        "workflow_instance_id",
        "requested_target",
        "candidate_id",
        "accession",
        "sequence_sha256",
        "source_control_todo_id",
        "source_receipt_sha256",
        "source_identity_todo_id",
    )
    if any(not str(source.get(field) or "").strip() for field in required):
        return None
    host = str(
        context.get("confirmed_expression_host") or context.get("expression_host") or ""
    ).strip()
    sequence_output_slug = str(context.get("sequence_output_slug") or "").strip()
    review_tool_call_id = str(receipt.get("review_tool_call_id") or "").strip()
    if (
        not host
        or re.fullmatch(r"[a-z0-9][a-z0-9_]{0,127}", sequence_output_slug) is None
        or context.get("confirmed_expression_host") != host
        or context.get("expression_host") != host
        or receipt.get("source") != "explicit_host_review"
        or not review_tool_call_id
    ):
        return None
    authority = {field: str(source[field]).strip() for field in required}
    authority["sequence_sha256"] = authority["sequence_sha256"].lower()
    authority.update(
        {
            "source_host_todo_id": str(host_todo.get("id") or "").strip(),
            "confirmed_expression_host": host,
            "sequence_output_slug": sequence_output_slug,
            "host_review_tool_call_id": review_tool_call_id,
        }
    )
    return authority if all(authority.values()) else None


def _phase03_authority_key(
    authority: Mapping[str, Any] | None,
) -> tuple[str, str, str, str, str]:
    return _selected_identity_authority_key(authority)


def _host_review_receipt_is_current(
    state: AgentState,
    host_todo: Mapping[str, Any],
    authority: Mapping[str, Any],
) -> bool:
    """Verify the persisted host review rather than trusting copied context."""

    for step in reversed(list(state.get("steps") or [])):
        if str(step.get("todo_id") or "") != authority["source_host_todo_id"]:
            continue
        for run in reversed(list(step.get("tool_runs") or [])):
            review_input = run.get("input") if isinstance(run.get("input"), Mapping) else {}
            if (
                run.get("name") != "request_expert_review"
                or str(run.get("id") or "") != authority["host_review_tool_call_id"]
                or str(run.get("status") or "") != "done"
                or str(review_input.get("review_type") or "").strip().lower()
                != "host_confirmation"
            ):
                continue
            return confirmed_host_from_review_response(review_input, run.get("output")) == (
                authority["confirmed_expression_host"]
            )
    return False


def _validated_phase02_host_cohort(
    state: AgentState,
    todos: list[dict[str, Any]],
) -> tuple[
    Mapping[str, Any],
    Mapping[str, Any],
    list[dict[str, Any]],
    dict[tuple[str, str, str, str, str], dict[str, Any]],
] | None:
    """Return one completed, receipt-bound host Todo for every selected row."""

    cohort = _validated_selected_identity_cohort(state, todos)
    if cohort is None:
        return None
    control, receipt, selected, identities = cohort
    run_id = str(receipt.get("workflow_run_id") or "").strip()
    expected = {
        _selected_receipt_row_key(row): _phase02_host_authority(
            control=control,
            receipt=receipt,
            selected_row=row,
            source_identity_todo=identities[_selected_receipt_row_key(row)],
        )
        for row in selected
    }
    hosts: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    for todo in todos:
        context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
        if (
            _workflow_run_id(todo) != run_id
            or context.get("host_confirmation_role") != _HOST_SELECTED_IDENTITY_ROLE
        ):
            continue
        source = context.get("host_confirmation_authority")
        key = _host_authority_key(source)
        codon_authority = _phase03_codon_authority(todo)
        if (
            str(todo.get("status") or "") != "done"
            or not all(key)
            or key in hosts
            or not isinstance(source, Mapping)
            or dict(source) != expected.get(key)
            or codon_authority is None
            or str(todo.get("workflow_instance_id") or "") != key[0]
            or str(todo.get("requested_target") or "") != key[1]
            or not _host_review_receipt_is_current(state, todo, codon_authority)
        ):
            return None
        hosts[key] = todo
    return (control, receipt, selected, hosts) if set(hosts) == set(expected) else None


def materialize_selected_identity_codon_optimization_todos(
    state: AgentState,
    todos: list[dict[str, Any]],
) -> bool:
    """Fan a complete Phase-02 cohort into one exact Phase-03 Todo each."""

    cohort = _validated_phase02_host_cohort(state, todos)
    if cohort is None:
        return False
    control, receipt, selected, hosts_by_key = cohort
    run_id = str(receipt.get("workflow_run_id") or "").strip()
    expected = {
        key: _phase03_codon_authority(host)
        for key, host in hosts_by_key.items()
    }
    if any(value is None for value in expected.values()):
        return False

    children = [
        todo
        for todo in todos
        if _workflow_run_id(todo) == run_id
        and isinstance(todo.get("context"), Mapping)
        and todo["context"].get("codon_optimization_role")
        == _CODON_SELECTED_IDENTITY_ROLE
    ]
    if children:
        existing: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        for child in children:
            context = child.get("context") if isinstance(child.get("context"), Mapping) else {}
            authority = context.get("codon_optimization_authority")
            key = _phase03_authority_key(authority)
            if (
                not all(key)
                or key in existing
                or not isinstance(authority, Mapping)
                or dict(authority) != expected.get(key)
                or str(child.get("workflow_instance_id") or "") != key[0]
                or str(child.get("requested_target") or "") != key[1]
            ):
                return False
            existing[key] = child
        return False

    parents = [
        todo
        for todo in todos
        if _workflow_run_id(todo) in {"", run_id}
        and _todo_phase_id(todo) == _CODON_OPTIMIZATION_PHASE_ID
        and not (
            isinstance(todo.get("context"), Mapping)
            and todo["context"].get("codon_optimization_role")
            == _CODON_SELECTED_IDENTITY_ROLE
        )
        and str(todo.get("status") or "") not in TERMINAL_TODO_STATUSES
    ]
    if not parents or any(str(parent.get("status") or "") in ACTIVE_TODO_STATUSES for parent in parents):
        return False

    selected_by_target: dict[str, list[dict[str, Any]]] = {}
    for row in selected:
        target = str(row.get("requested_target") or "").strip()
        if not target:
            return False
        selected_by_target.setdefault(target, []).append(row)
    by_target: dict[str, dict[str, Any]] = {}
    if len(parents) == 1:
        by_target = {target: parents[0] for target in selected_by_target}
    else:
        for parent in parents:
            context = parent.get("context") if isinstance(parent.get("context"), Mapping) else {}
            target = str(
                parent.get("requested_target") or context.get("requested_target")
                or context.get("target") or ""
            ).strip()
            if not target or target not in selected_by_target or target in by_target:
                return False
            by_target[target] = parent
        if set(by_target) != set(selected_by_target):
            return False

    children_by_parent: dict[str, list[dict[str, Any]]] = {}
    for key, authority in expected.items():
        assert authority is not None
        parent = by_target.get(authority["requested_target"])
        if parent is None:
            return False
        digest = hashlib.sha256(
            json.dumps(authority, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        child = copy.deepcopy(parent)
        context = dict(child.get("context")) if isinstance(child.get("context"), Mapping) else {}
        for field in list(context):
            if field.startswith("sequence_panel_") or field in {
                "expression_host",
                "confirmed_expression_host",
                "expression_host_confirmation",
                "phase01_terminal_gate",
                "phase02_terminal_gate",
                "phase03_terminal_gate",
                "phase04_terminal_gate",
                "phase05_terminal_gate",
                "phase06_terminal_gate",
                "phase07_terminal_gate",
                "sequence_candidate_cohort_gate",
            }:
                context.pop(field, None)
        context.update(
            {
                "workflow": "gene-assembly-workflow",
                "workflow_run_id": run_id,
                "workflow_instance_id": authority["workflow_instance_id"],
                "requested_target": authority["requested_target"],
                "requested_target_raw": authority["requested_target"],
                "requested_variant": authority["requested_target"],
                "target": authority["requested_target"],
                "targets": [authority["requested_target"]],
                "requested_sequence_accession": authority["accession"],
                "requested_sequence_accessions": [authority["accession"]],
                "selected_sequence_accession": authority["accession"],
                "selected_sequence_candidate_id": authority["candidate_id"],
                "selected_sequence_sha256": authority["sequence_sha256"],
                # This is deliberately Phase-01 instance-scoped, not a
                # target-only fallback. The canonical DNAChisel contract uses
                # it for the approved identity input and both output paths.
                "sequence_output_slug": authority["sequence_output_slug"],
                "expression_host": authority["confirmed_expression_host"],
                "confirmed_expression_host": authority["confirmed_expression_host"],
                "expression_host_confirmation": {
                    "source": "explicit_host_review",
                    "review_tool_call_id": authority["host_review_tool_call_id"],
                },
                "codon_optimization_role": _CODON_SELECTED_IDENTITY_ROLE,
                "codon_optimization_authority": authority,
                "phase03_scope": "selected_identity",
                "must_call_tools": True,
            }
        )
        child.update(
            {
                "id": f"codon-selected-{digest[:20]}",
                "name": (
                    "Codon-optimize selected "
                    f"{authority['requested_target']} ({authority['accession']})"
                ),
                "description": (
                    "Optimize this one approved sequence only for its explicitly "
                    "confirmed expression host, then request optimization review."
                ),
                "workflow": "gene-assembly-workflow",
                "workflow_run_id": run_id,
                "workflow_instance_id": authority["workflow_instance_id"],
                "requested_target": authority["requested_target"],
                "status": "planned",
                "phase_status": "planned",
                "result": None,
                "validation_status": "unknown",
                # Keep the child replay/UI input aligned with its own
                # receipt-bound host; never inherit a sibling/parent value.
                "input": (
                    "Expression host explicitly confirmed: "
                    f"{authority['confirmed_expression_host']}."
                ),
                "context": context,
            }
        )
        child.pop("validation_summary", None)
        parent_id = str(parent.get("id") or "").strip()
        if not parent_id:
            return False
        children_by_parent.setdefault(parent_id, []).append(child)

    for parent in parents:
        parent_id = str(parent.get("id") or "").strip()
        parent_children = children_by_parent.get(parent_id)
        if not parent_children:
            return False
        context = dict(parent.get("context")) if isinstance(parent.get("context"), Mapping) else {}
        context.pop("phase01_terminal_gate", None)
        context.pop("phase02_terminal_gate", None)
        context["phase03_codon_fanout"] = {
            "status": "superseded",
            "workflow_run_id": run_id,
            "source_control_todo_id": str(control.get("id") or ""),
            "source_receipt_sha256": str(receipt.get("receipt_sha256") or ""),
            "selected_count": len(parent_children),
            "selected_codon_todo_ids": [str(item.get("id") or "") for item in parent_children],
        }
        parent["context"] = context
        parent["status"] = "superseded"
        parent["phase_status"] = "superseded"
        parent["result"] = (
            "Replaced by receipt-bound codon optimizations for each selected sequence identity."
        )

    materialized: list[dict[str, Any]] = []
    for todo in todos:
        materialized.append(todo)
        materialized.extend(children_by_parent.get(str(todo.get("id") or "").strip(), []))
    todos[:] = materialized
    return True


def _latest_optimization_review(
    state: AgentState,
    todo_id: str,
) -> Mapping[str, Any] | None:
    """Return the newest optimization review attempt for one Todo.

    A rejected or malformed newer review intentionally wins over an older
    approval.  This mirrors the revision policy used by the review-integrity
    layer and prevents a stale optimization from unlocking vector design.
    """

    for step in reversed(list(state.get("steps") or [])):
        if str(step.get("todo_id") or "").strip() != str(todo_id).strip():
            continue
        for run in reversed(list(step.get("tool_runs") or [])):
            if not isinstance(run, Mapping):
                continue
            review_input = run.get("input")
            if (
                run.get("name") != "request_expert_review"
                or not isinstance(review_input, Mapping)
                or str(review_input.get("review_type") or "").strip().lower()
                != "optimization_review"
            ):
                continue
            return run
    return None


def _phase03_optimization_artifacts(
    todo: Mapping[str, Any],
    review: Mapping[str, Any],
) -> dict[str, dict[str, Any]] | None:
    """Validate the exact optimized FASTA/report pair for one approved child."""

    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    raw_records: list[Any] = []
    for key in ("produced_artifacts", "artifact_lineage"):
        value = context.get(key)
        if isinstance(value, list):
            raw_records.extend(value)
    records: dict[str, dict[str, Any]] = {}
    review_id = str(review.get("id") or "").strip()
    instance = str(
        todo.get("workflow_instance_id") or context.get("workflow_instance_id") or ""
    ).strip()
    if not review_id or not instance:
        return None
    # ``produced_artifacts`` and ``artifact_lineage`` are mirrored aliases in
    # persisted Todo context.  Collapse byte-identical records from those two
    # fields, while retaining conflicting revisions so they fail closed below.
    unique_records: list[Any] = []
    seen_records: set[str] = set()
    for raw in raw_records:
        if isinstance(raw, Mapping):
            fingerprint = json.dumps(dict(raw), sort_keys=True, separators=(",", ":"), default=str)
            if fingerprint in seen_records:
                continue
            seen_records.add(fingerprint)
        unique_records.append(raw)

    for raw in unique_records:
        if not isinstance(raw, Mapping):
            continue
        role = str(raw.get("role") or "").strip().lower()
        if role not in {"optimized_sequence", "optimization_report"}:
            continue
        path = str(raw.get("path") or "").strip().replace("\\", "/")
        file_sha = str(raw.get("sha256") or "").strip().lower()
        sequence_sha = str(raw.get("sequence_sha256") or "").strip().lower()
        schema = str(raw.get("schema_version") or "").strip()
        expected_schema = {
            "optimized_sequence": "optimized_sequence_fasta.v1",
            "optimization_report": "dnachisel_optimization.v2",
        }[role]
        producer_instance = str(
            raw.get("producer_workflow_instance")
            or raw.get("producer_workflow_instance_id")
            or raw.get("workflow_instance_id")
            or ""
        ).strip()
        if (
            role in records
            or not path
            or ".." in path.split("/")
            or not _STRICT_SHA256_RE.fullmatch(file_sha)
            or not _STRICT_SHA256_RE.fullmatch(sequence_sha)
            or schema != expected_schema
            or str(raw.get("review_type") or "").strip().lower()
            != "optimization_review"
            or str(raw.get("review_tool_call_id") or "").strip() != review_id
            or producer_instance != instance
        ):
            return None
        records[role] = dict(raw)
    if set(records) != {"optimized_sequence", "optimization_report"}:
        return None
    if len(
        {
            str(value.get("sequence_sha256") or "").strip().lower()
            for value in records.values()
        }
    ) != 1:
        return None

    review_input = review.get("input")
    if not isinstance(review_input, Mapping):
        return None
    data = review_input.get("data")
    if not isinstance(data, Mapping):
        return None
    runtime = data.get("runtime_evidence")
    if not isinstance(runtime, Mapping):
        return None
    required_true = (
        "latest_producer_attempt_successful",
        "latest_artifact_revision",
        "latest_artifact_validation",
        "authority_binding",
        "receipt_backed_authority",
    )
    if any(runtime.get(field) is not True for field in required_true):
        return None
    reviewed = runtime.get("verifiable_artifacts")
    if not isinstance(reviewed, list):
        return None
    for role, artifact in records.items():
        if not any(
            isinstance(candidate, Mapping)
            and str(candidate.get("role") or "").strip().lower() == role
            and str(candidate.get("path") or "").strip().replace("\\", "/")
            == str(artifact.get("path") or "").strip().replace("\\", "/")
            and str(candidate.get("sha256") or "").strip().lower()
            == str(artifact.get("sha256") or "").strip().lower()
            and str(candidate.get("sequence_sha256") or "").strip().lower()
            == str(artifact.get("sequence_sha256") or "").strip().lower()
            for candidate in reviewed
        ):
            return None
    identity = data.get("identity_binding")
    validation = data.get("validation")
    authority = context.get("codon_optimization_authority")
    host = str(
        context.get("confirmed_expression_host")
        or context.get("expression_host")
        or ""
    ).strip()
    if (
        not isinstance(identity, Mapping)
        or not isinstance(authority, Mapping)
        or str(identity.get("selected_sequence_sha256") or "").strip().lower()
        != str(authority.get("sequence_sha256") or "").strip().lower()
        or not isinstance(validation, Mapping)
        or str(validation.get("organism") or "").strip() != host
        or str(validation.get("organism_source") or "").strip() != "explicit_cli"
    ):
        return None
    return records


def _validated_phase03_codon_cohort(
    state: AgentState,
    todos: list[dict[str, Any]],
) -> tuple[
    Mapping[str, Any],
    Mapping[str, Any],
    list[dict[str, Any]],
    dict[tuple[str, str, str, str, str], dict[str, Any]],
    dict[tuple[str, str, str, str, str], dict[str, dict[str, Any]]],
] | None:
    """Return a complete, review-approved Phase-03 cohort with artifacts."""

    cohort = _validated_phase02_host_cohort(state, todos)
    if cohort is None:
        return None
    control, receipt, selected, hosts_by_key = cohort
    run_id = str(receipt.get("workflow_run_id") or "").strip()
    expected = {
        key: _phase03_codon_authority(host)
        for key, host in hosts_by_key.items()
    }
    if any(value is None for value in expected.values()):
        return None
    codons_by_key: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    artifacts_by_key: dict[
        tuple[str, str, str, str, str], dict[str, dict[str, Any]]
    ] = {}
    for todo in todos:
        context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
        if (
            _workflow_run_id(todo) != run_id
            or context.get("codon_optimization_role")
            != _CODON_SELECTED_IDENTITY_ROLE
        ):
            continue
        authority = context.get("codon_optimization_authority")
        key = _phase03_authority_key(authority)
        if (
            not isinstance(authority, Mapping)
            or not all(key)
            or key in codons_by_key
            or dict(authority) != expected.get(key)
            or str(todo.get("status") or "") != "done"
            or str(todo.get("workflow_instance_id") or "").strip() != key[0]
            or str(todo.get("requested_target") or "").strip() != key[1]
        ):
            return None
        review = _latest_optimization_review(state, str(todo.get("id") or ""))
        if (
            not isinstance(review, Mapping)
            or str(review.get("status") or "").strip().lower() != "done"
            or not review_decision_is_approved(
                review.get("output"),
                review_card=(
                    review.get("input")
                    if isinstance(review.get("input"), Mapping)
                    else None
                ),
            )
        ):
            return None
        artifacts = _phase03_optimization_artifacts(todo, review)
        if artifacts is None:
            return None
        codons_by_key[key] = todo
        artifacts_by_key[key] = artifacts
    if set(codons_by_key) != set(expected):
        return None
    return control, receipt, selected, codons_by_key, artifacts_by_key


def _downstream_parent_for_target(
    parents: list[dict[str, Any]],
    selected_targets: set[str],
) -> dict[str, dict[str, Any]] | None:
    """Resolve planner-owned downstream templates without guessing scope."""

    if not parents:
        return None
    if len(parents) == 1:
        return {target: parents[0] for target in selected_targets}
    result: dict[str, dict[str, Any]] = {}
    for parent in parents:
        context = parent.get("context") if isinstance(parent.get("context"), Mapping) else {}
        target = str(
            parent.get("requested_target")
            or context.get("requested_target")
            or context.get("target")
            or ""
        ).strip()
        if not target or target not in selected_targets or target in result:
            return None
        result[target] = parent
    return result if set(result) == selected_targets else None


def materialize_selected_identity_downstream_todos(
    state: AgentState,
    todos: list[dict[str, Any]],
    *,
    phase_ids: tuple[str, ...] | None = None,
) -> bool:
    """Fan approved Phase-03 identities into receipt-bound downstream Todos.

    Planner Todos are templates, not identity authority.  Once every selected
    identity has an approved optimization, this helper replaces each applicable
    parent template with one selected-identity child for each requested phase.
    ``phase_ids`` is intentionally injectable so the controller can release
    only the next phase.  The historical default still materializes the full
    chain for callers that explicitly request that legacy behavior; normal
    scheduling uses :func:`materialize_selected_identity_vector_frame_todos`.
    The operation is idempotent and treats a partial or conflicting persisted
    fan-out as corruption rather than appending ambiguous work.
    """

    cohort = _validated_phase03_codon_cohort(state, todos)
    if cohort is None:
        return False
    control, receipt, selected, codons_by_key, artifacts_by_key = cohort
    run_id = str(receipt.get("workflow_run_id") or "").strip()
    selected_targets = {
        str(row.get("requested_target") or "").strip()
        for row in selected
        if isinstance(row, Mapping)
    }
    if not selected_targets or any(not target for target in selected_targets):
        return False
    mode_values = {
        str(
            (codon.get("context") if isinstance(codon.get("context"), Mapping) else {}).get(
                "assembly_mode"
            )
            or ""
        ).strip()
        for codon in codons_by_key.values()
    }
    if len(mode_values) != 1 or next(iter(mode_values)) not in {
        "vector_cloning",
        "gene_only_pca",
    }:
        return False
    assembly_mode = next(iter(mode_values))
    phases = (
        tuple(phase_ids)
        if phase_ids is not None
        else _downstream_phases_for_assembly_mode(assembly_mode)
    )
    if phases is None:
        return False
    if not phases or any(phase not in _DOWNSTREAM_PHASE_IDS for phase in phases):
        return False
    if assembly_mode == "gene_only_pca" and _VECTOR_FRAME_PHASE_ID in phases:
        return False
    scope_values = {
        str(
            (codon.get("context") if isinstance(codon.get("context"), Mapping) else {}).get(
                "workflow_scope"
            )
            or ""
        ).strip()
        for codon in codons_by_key.values()
    }
    phase04_only = phases == (_VECTOR_FRAME_PHASE_ID,)
    legacy_phase04_scope = phase04_only and scope_values == {""}
    allowed_scopes = {"assembly_only", "full_alphatool"}
    # ``vector_frame_only`` is a declared route whose terminal product is
    # Phase 04.  It may therefore materialize the vector child, but must never
    # be accepted by a later Phase-05+ release.
    if phase04_only:
        allowed_scopes.add("vector_frame_only")
    if not legacy_phase04_scope and (
        len(scope_values) != 1 or next(iter(scope_values)) not in allowed_scopes
    ):
        return False
    workflow_scope = next(iter(scope_values))

    # A complete existing fan-out is a successful no-op.  Any partial or
    # conflicting set for the *requested* release is deliberately left
    # untouched for forensic repair.  Earlier releases are expected to remain
    # beside the next phase in an artifact-sequential workflow (for example,
    # vector children remain persisted while primer children are materialized),
    # so they must not make a later phase look like a conflicting fan-out.
    requested_phase_set = set(phases)
    existing: dict[tuple[tuple[str, str, str, str, str], str], dict[str, Any]] = {}
    for todo in todos:
        context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
        if (
            _workflow_run_id(todo) != run_id
            or context.get("downstream_identity_role") != _DOWNSTREAM_IDENTITY_ROLE
        ):
            continue
        # A prior continuation may already own an earlier downstream phase.
        # That is expected when releasing the chain one phase at a time; only
        # compare children belonging to the phase set requested by this call.
        existing_phase_id = _todo_phase_id(todo) or ""
        if existing_phase_id not in requested_phase_set:
            continue
        authority = context.get("downstream_authority")
        key = _selected_identity_authority_key(authority)
        phase_id = _todo_phase_id(todo) or ""
        if phase_id not in phases:
            # This is a prior (or otherwise separately released) phase in the
            # same immutable identity chain.  Keep it as evidence, but do not
            # include it in the idempotence/conflict check for this release.
            continue
        if not all(key) or not phase_id or (key, phase_id) in existing:
            return False
        expected_codon = codons_by_key.get(key)
        if (
            expected_codon is None
            or str(authority.get("workflow_run_id") or "").strip() != run_id
            or str(authority.get("source_codon_todo_id") or "").strip()
            != str(expected_codon.get("id") or "").strip()
        ):
            return False
        existing[(key, phase_id)] = todo
    expected_existing = {(key, phase_id) for key in codons_by_key for phase_id in phases}
    if existing:
        # A complete persisted fan-out is an idempotent no-op.  A partial or
        # conflicting fan-out is deliberately left untouched and is handled by
        # the Phase-03 gate below; never append a second ambiguous child set.
        return False

    parent_by_phase: dict[str, dict[str, dict[str, Any]]] = {}
    phase_contracts: dict[str, dict[str, Any]] = {}
    for phase_id in phases:
        phase_contract = gene_assembly_phase_contract(phase_id)
        if phase_contract is None:
            # Receipt-bound children must be structurally identified by the
            # installed phase contract before they can enter the scheduler.
            # In particular, the controller relies on the canonical
            # ``stage_skill`` when it observes the Phase-07 review and decides
            # whether the AlphaTool child may be materialized.
            return False
        phase_contracts[phase_id] = phase_contract
        parents = [
            todo
            for todo in todos
            if _workflow_run_id(todo) in {"", run_id}
            and _todo_phase_id(todo) == phase_id
            and not (
                isinstance(todo.get("context"), Mapping)
                and todo["context"].get("downstream_identity_role")
                == _DOWNSTREAM_IDENTITY_ROLE
            )
            and str(todo.get("status") or "") not in TERMINAL_TODO_STATUSES
        ]
        parent_map = _downstream_parent_for_target(parents, selected_targets)
        if parent_map is None or any(
            str(parent.get("status") or "") in ACTIVE_TODO_STATUSES
            for parent in parent_map.values()
        ):
            return False
        parent_by_phase[phase_id] = parent_map

    children_by_parent: dict[str, list[dict[str, Any]]] = {}
    for key, codon in codons_by_key.items():
        authority = codon["context"]["codon_optimization_authority"]
        optimized = artifacts_by_key.get(key, {}).get("optimized_sequence")
        # A malformed/legacy checkpoint must not crash the scheduler while
        # attempting the Phase-04 release.  The Phase-03 validator owns the
        # authoritative artifact contract; if that handoff is incomplete,
        # leave the bounded Phase-03 gate in place and fail closed.
        if not isinstance(optimized, Mapping):
            return False
        target = str(authority.get("requested_target") or "").strip()
        for phase_id in phases:
            parent = parent_by_phase[phase_id].get(target)
            if parent is None:
                return False
            parent_context = (
                parent.get("context")
                if isinstance(parent.get("context"), Mapping)
                else {}
            )
            parent_mode = str(parent_context.get("assembly_mode") or "").strip()
            parent_scope = str(parent_context.get("workflow_scope") or "").strip()
            if parent_mode and parent_mode != assembly_mode:
                # A planner template carrying another route is not a generic
                # placeholder; using it would mix vector and gene-only
                # artifacts in one identity chain.
                return False
            if parent_scope and parent_scope != workflow_scope:
                return False
            child_context = copy.deepcopy(dict(parent_context))
            for field in (
                "phase01_terminal_gate",
                "phase02_terminal_gate",
                "phase03_terminal_gate",
                # Continuation gates belong to planner templates only.  A
                # receipt-bound child materialized for the next cohort must
                # not inherit the predecessor's terminal marker, otherwise
                # the scheduler will skip the child forever as "blocked".
                "phase04_terminal_gate",
                "phase05_terminal_gate",
                "phase06_terminal_gate",
                "phase07_terminal_gate",
                "sequence_candidate_cohort_gate",
                "dependency_gate",
                "completion_gate",
                "sequence_panel_gate",
                "sequence_panel_selection",
                "optimized_sequence_artifact",
                "optimized_sequence_dependency",
                "vector_design_artifact",
                "vector_frame_dependency",
                "primer_design_artifact",
                "primer_design_dependency",
                "error_correction_plan_artifact",
                "error_correction_dependency",
            ):
                child_context.pop(field, None)
            for field in list(child_context):
                if field.startswith("sequence_panel_"):
                    child_context.pop(field, None)
            child_context.update(
                {
                    "workflow": "gene-assembly-workflow",
                    "workflow_run_id": run_id,
                    "workflow_instance_id": authority["workflow_instance_id"],
                    # These route fields are immutable Phase-03 bindings.  A
                    # planner template may omit them (the runtime has already
                    # validated the cohort), so do not rely on inheritance:
                    # every receipt-bound child must carry the authoritative
                    # mode/scope used by the continuation gates.
                    "assembly_mode": assembly_mode,
                    "workflow_scope": workflow_scope,
                    "gene_assembly_workflow_scope": workflow_scope,
                    "requested_target": target,
                    "requested_target_raw": target,
                    "requested_variant": target,
                    "target": target,
                    "targets": [target],
                    "requested_sequence_accession": authority["accession"],
                    "requested_sequence_accessions": [authority["accession"]],
                    "selected_sequence_accession": authority["accession"],
                    "selected_sequence_candidate_id": authority["candidate_id"],
                    "selected_sequence_sha256": authority["sequence_sha256"],
                    "sequence_output_slug": authority["sequence_output_slug"],
                    "expression_host": authority["confirmed_expression_host"],
                    "confirmed_expression_host": authority["confirmed_expression_host"],
                    "expression_host_confirmation": {
                        "source": "explicit_host_review",
                        "review_tool_call_id": authority["host_review_tool_call_id"],
                    },
                    "optimized_sequence_artifact": copy.deepcopy(optimized),
                    "optimized_sequence_dependency": {
                        "todo_id": str(codon.get("id") or ""),
                        "phase_id": _CODON_OPTIMIZATION_PHASE_ID,
                        "status": "done",
                    },
                    "codon_optimization_authority": copy.deepcopy(dict(authority)),
                    "source_codon_todo_id": str(codon.get("id") or ""),
                    "downstream_identity_role": _DOWNSTREAM_IDENTITY_ROLE,
                    "downstream_authority": {
                        **copy.deepcopy(dict(authority)),
                        "source_codon_todo_id": str(codon.get("id") or ""),
                        "optimized_sequence_path": str(optimized.get("path") or ""),
                        "optimized_sequence_sha256": str(
                            optimized.get("sha256") or ""
                        ).strip().lower(),
                        "optimized_sequence_sequence_sha256": str(
                            optimized.get("sequence_sha256") or ""
                        ).strip().lower(),
                        "phase_id": phase_id,
                    },
                    # Do not leave the canonical phase owner to a later
                    # execution-time materializer.  Continuation gates and
                    # history/replay can inspect a freshly materialized child
                    # before it is selected, so both the top-level Todo and
                    # its context must already carry the manifest-owned
                    # stage binding.
                    "todo_type": phase_contracts[phase_id]["todo_type"],
                    "stage": phase_contracts[phase_id]["stage"],
                    "stage_skill": phase_contracts[phase_id]["stage_skill"],
                    "skills": list(phase_contracts[phase_id]["skills"]),
                    "tools": list(phase_contracts[phase_id]["tools"]),
                    "plan_only": True,
                    "must_call_tools": True,
                }
            )
            digest = hashlib.sha256(
                json.dumps(
                    {
                        "authority": authority,
                        "phase_id": phase_id,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            child = copy.deepcopy(parent)
            child.update(
                {
                    "id": f"downstream-selected-{phase_id}-{digest[:20]}",
                    "name": (
                        f"{str(parent.get('name') or phase_id).strip()} "
                        f"for selected {target} ({authority['accession']})"
                    ),
                    "workflow": "gene-assembly-workflow",
                    "workflow_run_id": run_id,
                    "workflow_instance_id": authority["workflow_instance_id"],
                    "phase_id": phase_id,
                    "todo_type": phase_contracts[phase_id]["todo_type"],
                    "stage": phase_contracts[phase_id]["stage"],
                    "stage_skill": phase_contracts[phase_id]["stage_skill"],
                    "skills": list(phase_contracts[phase_id]["skills"]),
                    "tools": list(phase_contracts[phase_id]["tools"]),
                    "requested_target": target,
                    "status": "planned",
                    "phase_status": "planned",
                    "result": None,
                    "validation_status": "unknown",
                    "context": child_context,
                }
            )
            child.pop("validation_summary", None)
            children_by_parent.setdefault(str(parent.get("id") or ""), []).append(child)

    if any(not parent_id for parent_id in children_by_parent):
        return False
    for parent in todos:
        parent_id = str(parent.get("id") or "")
        children = children_by_parent.get(parent_id)
        if not children:
            continue
        context = dict(parent.get("context")) if isinstance(parent.get("context"), Mapping) else {}
        context["selected_identity_downstream_fanout"] = {
            "status": "superseded",
            "workflow_run_id": run_id,
            "source_control_todo_id": str(control.get("id") or ""),
            "source_receipt_sha256": str(receipt.get("receipt_sha256") or ""),
            "selected_count": len(
                {
                    str(item.get("context", {}).get("workflow_instance_id") or "")
                    for item in children
                }
            ),
            "selected_downstream_todo_ids": [
                str(item.get("id") or "") for item in children
            ],
        }
        parent["context"] = context
        parent["status"] = "superseded"
        parent["phase_status"] = "superseded"
        parent["result"] = (
            "Replaced by receipt-bound downstream phases for each approved sequence identity."
        )

    materialized: list[dict[str, Any]] = []
    for todo in todos:
        materialized.append(todo)
        materialized.extend(children_by_parent.get(str(todo.get("id") or ""), []))
    todos[:] = materialized
    return True


def materialize_selected_identity_vector_frame_todos(
    state: AgentState,
    todos: list[dict[str, Any]],
) -> bool:
    """Release only Phase 04 vector/frame work after Phase 03 approval.

    The parent plan may contain later primer, correction, and order templates,
    but they are deliberately not materialized here.  This narrow release is
    the state-machine boundary that prevents a successful optimization review
    from silently activating Phase 05+.
    """

    return materialize_selected_identity_downstream_todos(
        state,
        todos,
        phase_ids=(_VECTOR_FRAME_PHASE_ID,),
    )


def _latest_phase_review(state: Mapping[str, Any], todo_id: str, review_type: str) -> Mapping[str, Any] | None:
    """Return the newest review attempt for one Todo and review boundary."""

    for step in reversed(list(state.get("steps") or [])):
        if str(step.get("todo_id") or "").strip() != str(todo_id).strip():
            continue
        for run in reversed(list(step.get("tool_runs") or [])):
            if not isinstance(run, Mapping) or run.get("name") != "request_expert_review":
                continue
            review_input = run.get("input")
            if (
                isinstance(review_input, Mapping)
                and str(review_input.get("review_type") or "").strip().lower()
                == review_type
            ):
                return run
    return None


def _phase04_vector_review_artifacts(
    state: Mapping[str, Any],
    todo: Mapping[str, Any],
) -> tuple[Mapping[str, Any], dict[str, Mapping[str, Any]]] | None:
    """Validate one approved vector-frame review and return its artifact set.

    The review-integrity preflight is the common producer/validator gate.  This
    helper adds the phase-specific requirement that every expected vector
    output is represented exactly once in the closed Todo lineage and that the
    authority role is unambiguous.
    """

    review = _latest_phase_review(state, str(todo.get("id") or ""), "vector_frame_review")
    if not isinstance(review, Mapping) or str(review.get("status") or "").lower() != "done":
        return None
    review_input = review.get("input")
    if not isinstance(review_input, Mapping) or not review_decision_is_approved(
        review.get("output"), review_card=review_input
    ):
        return None
    evidence = review_evidence_preflight(state, todo, review_input)
    if evidence.get("ok") is not True:
        return None
    runtime = review_input.get("data")
    runtime = runtime.get("runtime_evidence") if isinstance(runtime, Mapping) else None
    runtime = runtime if isinstance(runtime, Mapping) else {}
    refs = runtime.get("verifiable_artifacts")
    refs = refs if isinstance(refs, list) else []
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    todo_instance = str(
        todo.get("workflow_instance_id") or context.get("workflow_instance_id") or ""
    ).strip()
    if not todo_instance:
        return None
    by_role: dict[str, Mapping[str, Any]] = {}
    malformed_ref = False
    for raw in refs:
        if not isinstance(raw, Mapping):
            continue
        role = str(raw.get("role") or "").strip().lower()
        path = str(raw.get("path") or "").strip()
        sha = str(raw.get("sha256") or "").strip().lower()
        if role in by_role:
            # A duplicate semantic role is ambiguous even when one copy looks
            # valid.  Do not silently choose a revision from a malformed card.
            malformed_ref = True
            continue
        if (
            not role
            or not path.startswith("/home/user/bucket/")
            or ".." in path.split("/")
            or not _STRICT_SHA256_RE.fullmatch(sha)
        ):
            if role in {
                "vector_recommendation",
                "vector_source_decision",
                "resolved_vector",
                "vector_candidates",
                "vector_junction_proposal",
                "insert_frame_validation",
                "vector_assembly_design",
                "pca_assembly_target_fasta",
                "vector_frame_review_payload",
            }:
                malformed_ref = True
            continue
        review_producer = str(
            raw.get("producer_workflow_instance_id")
            or raw.get("producer_workflow_instance")
            or raw.get("workflow_instance_id")
            or ""
        ).strip()
        if review_producer and review_producer != todo_instance:
            malformed_ref = True
            continue
        by_role[role] = dict(raw)
    authority_roles = {role for role in ("vector_recommendation", "vector_source_decision") if role in by_role}
    required = {
        "resolved_vector",
        "vector_candidates",
        "vector_junction_proposal",
        "insert_frame_validation",
        "vector_assembly_design",
        "pca_assembly_target_fasta",
        "vector_frame_review_payload",
    }
    if malformed_ref or len(authority_roles) != 1 or not required.issubset(by_role):
        return None
    lineage = context.get("produced_artifacts")
    lineage = lineage if isinstance(lineage, list) else context.get("artifact_lineage")
    lineage = lineage if isinstance(lineage, list) else []
    lineage_by_role: dict[str, Mapping[str, Any]] = {}
    review_id = str(review.get("id") or "").strip()
    for raw in lineage:
        if not isinstance(raw, Mapping):
            continue
        role = str(raw.get("role") or "").strip().lower()
        if role in by_role:
            if role in lineage_by_role:
                # Two distinct lineage rows for one semantic output are an
                # unresolved revision conflict, even if one row matches the
                # review card.
                return None
            if str(raw.get("review_tool_call_id") or "").strip() != review_id:
                continue
            if str(raw.get("path") or "").strip() != str(by_role[role].get("path") or "").strip():
                continue
            if str(raw.get("sha256") or "").strip().lower() != str(by_role[role].get("sha256") or "").strip().lower():
                continue
            producer_instance = str(
                raw.get("producer_workflow_instance_id")
                or raw.get("producer_workflow_instance")
                or raw.get("workflow_instance_id")
                or ""
            ).strip()
            if producer_instance != todo_instance:
                return None
            lineage_by_role[role] = dict(raw)
    if set(lineage_by_role) != set(by_role):
        return None
    return review, lineage_by_role


def _phase04_vector_frame_cohort(
    state: Mapping[str, Any],
    todos: list[dict[str, Any]],
) -> tuple[Mapping[str, Any], Mapping[str, Any], list[Mapping[str, Any]], dict[tuple[str, str, str, str, str], dict[str, Any]], dict[tuple[str, str, str, str, str], dict[str, Mapping[str, Any]]]] | None:
    """Return every receipt-bound vector child and its approved artifacts."""

    cohort = _validated_phase03_codon_cohort(state, todos)
    if cohort is None:
        return None
    control, receipt, selected, codons, _artifacts = cohort
    run_id = str(receipt.get("workflow_run_id") or "").strip()
    expected_keys = {
        _phase03_authority_key(codon.get("context", {}).get("codon_optimization_authority"))
        for codon in codons.values()
    }
    codon_scopes = {
        str(
            (codon.get("context") if isinstance(codon.get("context"), Mapping) else {}).get(
                "workflow_scope"
            )
            or ""
        ).strip()
        for codon in codons.values()
    }
    if len(codon_scopes) != 1 or next(iter(codon_scopes)) not in {
        "",
        "vector_frame_only",
        "assembly_only",
        "full_alphatool",
    }:
        return None
    expected_scope = next(iter(codon_scopes))
    vectors: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    seen_vector_keys: set[tuple[str, str, str, str, str]] = set()
    artifact_sets: dict[tuple[str, str, str, str, str], dict[str, Mapping[str, Any]]] = {}
    for todo in todos:
        context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
        if (
            _workflow_run_id(todo) != run_id
            or _todo_phase_id(todo) != _VECTOR_FRAME_PHASE_ID
            or context.get("downstream_identity_role") != _DOWNSTREAM_IDENTITY_ROLE
        ):
            continue
        authority = context.get("downstream_authority")
        key = _selected_identity_authority_key(authority)
        if (
            not isinstance(authority, Mapping)
            or key not in expected_keys
            or key in seen_vector_keys
        ):
            return None
        seen_vector_keys.add(key)
        source_codon = codons.get(key)
        if (
            source_codon is None
            or str(authority.get("source_codon_todo_id") or "")
            != str(source_codon.get("id") or "")
            or str(authority.get("phase_id") or "") != _VECTOR_FRAME_PHASE_ID
            or str(todo.get("workflow_instance_id") or context.get("workflow_instance_id") or "").strip()
            != key[0]
            or str(todo.get("requested_target") or context.get("requested_target") or "").strip()
            != key[1]
            or str(context.get("assembly_mode") or "").strip() != "vector_cloning"
            or str(context.get("workflow_scope") or "").strip() != expected_scope
        ):
            return None
        if str(todo.get("status") or "") != "done":
            continue
        reviewed = _phase04_vector_review_artifacts(state, todo)
        if reviewed is None:
            return None
        _review, artifacts = reviewed
        vectors[key] = todo
        artifact_sets[key] = artifacts
    if set(vectors) != expected_keys:
        return None
    # The planner-owned Phase-04 template must have been replaced by the
    # receipt-bound child set.  Otherwise a stale generic parent could remain
    # executable and terminal inspection would report a false success.
    for todo in todos:
        if (
            str(todo.get("workflow") or (todo.get("context") or {}).get("workflow") or "").strip()
            == "gene-assembly-workflow"
            and _workflow_run_id(todo) in {"", run_id}
            and _todo_phase_id(todo) == _VECTOR_FRAME_PHASE_ID
            and (
                not isinstance(todo.get("context"), Mapping)
                or todo["context"].get("downstream_identity_role")
                != _DOWNSTREAM_IDENTITY_ROLE
            )
            and str(todo.get("status") or "") != "superseded"
        ):
            return None
    return control, receipt, selected, vectors, artifact_sets


def build_phase04_terminal_handoff(
    state: Mapping[str, Any],
    todos: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Build a self-hashed Phase-04 completion receipt, if fully approved."""

    cohort = _phase04_vector_frame_cohort(state, todos)
    if cohort is None:
        return None
    control, receipt, selected, vectors, artifact_sets = cohort
    rows = []
    for key in sorted(vectors):
        todo = vectors[key]
        rows.append(
            {
                "workflow_instance_id": key[0],
                "requested_target": key[1],
                "candidate_id": key[2],
                "accession": key[3],
                "sequence_sha256": key[4],
                "todo_id": str(todo.get("id") or ""),
                "artifacts": [
                    {
                        "role": role,
                        "path": str(artifact.get("path") or ""),
                        "sha256": str(artifact.get("sha256") or "").lower(),
                        "payload_sha256": str(artifact.get("payload_sha256") or "").lower(),
                    }
                    for role, artifact in sorted(artifact_sets[key].items())
                ],
            }
        )
    body = {
        "status": "complete",
        "code": _PHASE04_TERMINAL_GATE_CODE,
        "workflow_run_id": str(receipt.get("workflow_run_id") or ""),
        "control_todo_id": str(control.get("id") or ""),
        "receipt_sha256": str(receipt.get("receipt_sha256") or "").lower(),
        "selected_count": len(selected),
        "selected_vector_todo_ids": [row["todo_id"] for row in rows],
        "vector_artifact_rows": rows,
        "blocked_phase_ids": [_PRIMER_PHASE_ID, _ERROR_CORRECTION_PHASE_ID, _OLIGO_ORDER_PHASE_ID],
    }
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return {**body, "handoff_sha256": "sha256:" + digest}


def apply_selected_identity_vector_continuation_gate(
    state: Mapping[str, Any],
    todos: list[dict[str, Any]],
) -> tuple[bool, dict[str, Any] | None]:
    """Hold Phase 05+ and close the bounded Phase-04 vector boundary."""

    vector_children = [
        todo for todo in todos
        if _todo_phase_id(todo) == _VECTOR_FRAME_PHASE_ID
        and isinstance(todo.get("context"), Mapping)
        and todo["context"].get("downstream_identity_role") == _DOWNSTREAM_IDENTITY_ROLE
    ]
    if not vector_children:
        return False, None
    mode_values = {
        str((todo.get("context") or {}).get("assembly_mode") or "").strip()
        for todo in vector_children
    }
    if mode_values != {"vector_cloning"}:
        return False, None
    scope_values = {
        str(
            (todo.get("context") if isinstance(todo.get("context"), Mapping) else {}).get(
                "workflow_scope"
            )
            or ""
        ).strip()
        for todo in vector_children
    }
    if len(scope_values) > 1:
        return False, None
    if next(iter(scope_values), "") not in {
        "",
        "vector_frame_only",
        "assembly_only",
        "full_alphatool",
    }:
        return False, None
    # Legacy Phase-04 checkpoints predate the explicit workflow_scope binding;
    # preserve their bounded vector/frame behavior rather than accidentally
    # unlocking later phases.
    workflow_scope = next(iter(scope_values - {""}), "vector_frame_only")
    changed = False
    run_id = _workflow_run_id(vector_children[0])
    for todo in todos:
        if todo in vector_children or str(todo.get("status") or "") in TERMINAL_TODO_STATUSES:
            continue
        context_value = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
        # Receipt-bound continuation children own their own phase boundary.
        # The Phase-04 gate is only for planner templates that have not yet
        # been released.  Re-applying it to a Phase-05/06/07 child would
        # demote a running child back to ``planned`` on every scheduler pass.
        if (
            context_value.get("downstream_identity_role") == _DOWNSTREAM_IDENTITY_ROLE
            and _todo_phase_id(todo) in {
                _PRIMER_PHASE_ID,
                _ERROR_CORRECTION_PHASE_ID,
                _OLIGO_ORDER_PHASE_ID,
            }
        ):
            continue
        if (
            str(todo.get("workflow") or context_value.get("workflow") or "").strip() != "gene-assembly-workflow"
            or _workflow_run_id(todo) not in {"", run_id}
            or _todo_phase_id(todo) in {None, _SEQUENCE_IDENTITY_PHASE_ID, _HOST_CONFIRMATION_PHASE_ID, _CODON_OPTIMIZATION_PHASE_ID, _VECTOR_FRAME_PHASE_ID}
        ):
            continue
        context = dict(context_value)
        gate = {
            "status": "blocked",
            "code": _PHASE04_TERMINAL_GATE_CODE,
            "workflow_run_id": run_id,
            "vector_cohort_complete": False,
        }
        if context.get("phase04_terminal_gate") != gate:
            context["phase04_terminal_gate"] = gate
            todo["context"] = context
            changed = True
        if str(todo.get("status") or "") in ACTIVE_TODO_STATUSES:
            todo["status"] = "planned"
            todo["phase_status"] = "planned"
            changed = True
    handoff = build_phase04_terminal_handoff(state, todos)
    if handoff is None:
        return changed, None
    # Vector/frame-only is the sole route whose product endpoint is Phase 04.
    # Assembly-only and full AlphaTool routes keep the exact same review
    # receipt but continue into the next identity-bound child cohort.
    if workflow_scope != "vector_frame_only":
        for todo in todos:
            if todo in vector_children or str(todo.get("status") or "") in TERMINAL_TODO_STATUSES:
                continue
            context_value = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
            if _workflow_run_id(todo) not in {"", run_id} or _todo_phase_id(todo) not in {
                _PRIMER_PHASE_ID,
                _ERROR_CORRECTION_PHASE_ID,
                _OLIGO_ORDER_PHASE_ID,
            }:
                continue
            context = dict(context_value)
            if context.pop("phase04_terminal_gate", None) is not None:
                todo["context"] = context
                changed = True
        return changed, None
    for todo in todos:
        if todo in vector_children or str(todo.get("status") or "") in TERMINAL_TODO_STATUSES:
            continue
        context_value = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
        if (
            context_value.get("downstream_identity_role") == _DOWNSTREAM_IDENTITY_ROLE
            and _todo_phase_id(todo) in {
                _PRIMER_PHASE_ID,
                _ERROR_CORRECTION_PHASE_ID,
                _OLIGO_ORDER_PHASE_ID,
            }
        ):
            continue
        if _workflow_run_id(todo) not in {"", run_id} or _todo_phase_id(todo) not in {_PRIMER_PHASE_ID, _ERROR_CORRECTION_PHASE_ID, _OLIGO_ORDER_PHASE_ID}:
            continue
        context = dict(context_value)
        gate = dict(context.get("phase04_terminal_gate") or {})
        gate["vector_cohort_complete"] = True
        context["phase04_terminal_gate"] = gate
        todo["context"] = context
        if todo.get("status") in ACTIVE_TODO_STATUSES:
            todo["status"] = "planned"
            todo["phase_status"] = "planned"
            changed = True
    return changed, handoff


def _downstream_phases_for_assembly_mode(assembly_mode: str) -> tuple[str, ...] | None:
    """Return the exact Phase-04+ chain for one immutable assembly mode."""

    mode = str(assembly_mode or "").strip()
    if mode == "vector_cloning":
        return _DOWNSTREAM_PHASE_IDS
    if mode == "gene_only_pca":
        return (_PRIMER_PHASE_ID, _ERROR_CORRECTION_PHASE_ID, _OLIGO_ORDER_PHASE_ID)
    return None


# Phase-05 through Phase-07 are deliberately released one cohort at a time.
# Keeping these roles and handoff shapes here (rather than deriving them from a
# Skill name or a filename in the scheduler) gives every transition the same
# identity/revision boundary as Phase-04.
_PHASE05_ARTIFACT_ROLES = frozenset({"primer_design_json"})
_PHASE07_ARTIFACT_ROLES = frozenset(
    {"oligo_order_file", "design_report", "design_handoff"}
)
_PHASE06_ARTIFACT_ROLES = frozenset(
    {"correction_plan_json", "error_correction_plan", "error_correction_plan_json"}
)


def _downstream_lineage(todo: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return deduplicated artifact lineage records for one Todo."""

    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for field in ("produced_artifacts", "artifact_lineage"):
        values = context.get(field)
        if not isinstance(values, list):
            continue
        for raw in values:
            if not isinstance(raw, Mapping):
                continue
            record = dict(raw)
            fingerprint = json.dumps(
                record, sort_keys=True, separators=(",", ":"), default=str
            )
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            result.append(record)
    return result


def _downstream_artifact_records(
    todo: Mapping[str, Any],
    *,
    roles: frozenset[str],
    review_id: str | None = None,
    expected_schema: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]] | None:
    """Validate exact role/path/hash lineage for one downstream Todo."""

    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    instance = str(
        todo.get("workflow_instance_id") or context.get("workflow_instance_id") or ""
    ).strip()
    if not instance:
        return None
    records: dict[str, dict[str, Any]] = {}
    for raw in _downstream_lineage(todo):
        role = str(raw.get("role") or "").strip().lower()
        if role not in roles:
            continue
        path = str(raw.get("path") or "").strip().replace("\\", "/")
        digest = str(raw.get("sha256") or "").strip().lower()
        producer_instance = str(
            raw.get("producer_workflow_instance_id")
            or raw.get("producer_workflow_instance")
            or raw.get("workflow_instance_id")
            or ""
        ).strip()
        if (
            role in records
            or not path.startswith("/home/user/bucket/")
            or ".." in path.split("/")
            or not _STRICT_SHA256_RE.fullmatch(digest)
            or producer_instance != instance
            or (review_id is not None
                and str(raw.get("review_tool_call_id") or "").strip() != review_id)
        ):
            return None
        schema = str(raw.get("schema_version") or "").strip()
        required = str((expected_schema or {}).get(role) or "").strip()
        if required and schema != required:
            return None
        records[role] = dict(raw)
    if set(records) != set(roles):
        return None
    return records


def _review_matches_artifacts(
    review: Mapping[str, Any], artifacts: Mapping[str, Mapping[str, Any]]
) -> bool:
    """Require the approved card's runtime refs to name the same bytes."""

    review_input = review.get("input") if isinstance(review.get("input"), Mapping) else {}
    data = review_input.get("data") if isinstance(review_input, Mapping) else {}
    runtime = data.get("runtime_evidence") if isinstance(data, Mapping) else {}
    refs = runtime.get("verifiable_artifacts") if isinstance(runtime, Mapping) else []
    if not isinstance(refs, list):
        return False
    matched: dict[str, tuple[str, str]] = {}
    for raw in refs:
        if not isinstance(raw, Mapping):
            continue
        role = str(raw.get("role") or "").strip().lower()
        if role not in artifacts or role in matched:
            continue
        matched[role] = (
            str(raw.get("path") or "").strip().replace("\\", "/"),
            str(raw.get("sha256") or "").strip().lower(),
        )
    return all(
        matched.get(role)
        == (
            str(artifact.get("path") or "").strip().replace("\\", "/"),
            str(artifact.get("sha256") or "").strip().lower(),
        )
        for role, artifact in artifacts.items()
    )


def _downstream_child_identity_matches(
    todo: Mapping[str, Any],
    *,
    key: tuple[str, str, str, str, str],
    phase_id: str,
    run_id: str,
    expected_mode: str,
    expected_scope: str,
) -> bool:
    """Bind both top-level and context identity fields to one cohort key."""

    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    authority = context.get("downstream_authority")
    if not isinstance(authority, Mapping):
        return False
    if (
        _workflow_run_id(todo) != run_id
        or str(todo.get("workflow_instance_id") or context.get("workflow_instance_id") or "").strip()
        != key[0]
        or str(todo.get("requested_target") or context.get("requested_target") or "").strip()
        != key[1]
        or str(context.get("workflow_instance_id") or "").strip() not in {"", key[0]}
        or str(context.get("requested_target") or "").strip() not in {"", key[1]}
        or str(context.get("assembly_mode") or "").strip() != expected_mode
        or str(context.get("workflow_scope") or "").strip() != expected_scope
        or str(authority.get("phase_id") or "").strip() != phase_id
        or _selected_identity_authority_key(authority) != key
    ):
        return False
    return True


def _has_unreplaced_downstream_parent(
    todos: list[dict[str, Any]], *, phase_id: str, run_id: str
) -> bool:
    """Detect a planner template that was not superseded by identity fan-out."""

    for todo in todos:
        if _todo_phase_id(todo) != phase_id:
            continue
        context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
        if context.get("downstream_identity_role") == _DOWNSTREAM_IDENTITY_ROLE:
            continue
        workflow = str(todo.get("workflow") or context.get("workflow") or "").strip()
        if workflow != "gene-assembly-workflow":
            continue
        if _workflow_run_id(todo) not in {"", run_id}:
            continue
        if str(todo.get("status") or "").strip().lower() != "superseded":
            return True
    return False


def _downstream_identity_expected_keys(
    state: Mapping[str, Any],
    todos: list[dict[str, Any]],
    *,
    require_vector: bool,
) -> tuple[
    Mapping[str, Any],
    Mapping[str, Any],
    list[Mapping[str, Any]],
    dict[tuple[str, str, str, str, str], dict[str, Any]],
] | None:
    """Resolve the immutable identity cohort required by Phase 05+."""

    cohort = _validated_phase03_codon_cohort(state, todos)
    if cohort is None:
        return None
    control, receipt, selected, codons, _optimized = cohort
    mode = {
        str(
            (todo.get("context") if isinstance(todo.get("context"), Mapping) else {}).get(
                "assembly_mode"
            )
            or ""
        ).strip()
        for todo in codons.values()
    }
    if len(mode) != 1:
        return None
    scopes = {
        str(
            (todo.get("context") if isinstance(todo.get("context"), Mapping) else {}).get(
                "workflow_scope"
            )
            or ""
        ).strip()
        for todo in codons.values()
    }
    # A continuation cohort is one immutable route.  An absent scope is only
    # tolerated for legacy Phase-04 checkpoints; Phase-05+ must never infer a
    # terminal/AlphaTool route from a mixed or missing planner field.
    if len(scopes) != 1 or next(iter(scopes)) not in {
        "assembly_only",
        "full_alphatool",
    }:
        return None
    if require_vector and next(iter(mode)) != "vector_cloning":
        return None
    if not require_vector and next(iter(mode)) not in {"vector_cloning", "gene_only_pca"}:
        return None
    if require_vector and _phase04_vector_frame_cohort(state, todos) is None:
        return None
    return control, receipt, selected, codons


def _phase05_primer_cohort(
    state: Mapping[str, Any], todos: list[dict[str, Any]]
) -> tuple[Mapping[str, Any], Mapping[str, Any], list[Mapping[str, Any]], dict[tuple[str, str, str, str, str], dict[str, Any]], dict[tuple[str, str, str, str, str], dict[str, Mapping[str, Any]]]] | None:
    """Validate every selected identity's approved Phase-05 primer review."""

    base = _downstream_identity_expected_keys(state, todos, require_vector=False)
    if base is None:
        return None
    control, receipt, selected, codons = base
    run_id = str(receipt.get("workflow_run_id") or "").strip()
    if _has_unreplaced_downstream_parent(
        todos, phase_id=_PRIMER_PHASE_ID, run_id=run_id
    ):
        return None
    mode_values = {
        str(
            (codon.get("context") if isinstance(codon.get("context"), Mapping) else {}).get(
                "assembly_mode"
            )
            or ""
        ).strip()
        for codon in codons.values()
    }
    if mode_values == {"vector_cloning"} and _phase04_vector_frame_cohort(state, todos) is None:
        return None
    if mode_values != {"vector_cloning"} and mode_values != {"gene_only_pca"}:
        return None
    scope_values = {
        str(
            (codon.get("context") if isinstance(codon.get("context"), Mapping) else {}).get(
                "workflow_scope"
            )
            or ""
        ).strip()
        for codon in codons.values()
    }
    if len(scope_values) != 1 or next(iter(scope_values)) not in {
        "assembly_only",
        "full_alphatool",
    }:
        return None
    expected_scope = next(iter(scope_values))
    expected_mode = next(iter(mode_values))
    expected_keys = set(codons)
    children: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    artifacts: dict[tuple[str, str, str, str, str], dict[str, Mapping[str, Any]]] = {}
    for todo in todos:
        context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
        if _todo_phase_id(todo) != _PRIMER_PHASE_ID or context.get("downstream_identity_role") != _DOWNSTREAM_IDENTITY_ROLE:
            continue
        authority = context.get("downstream_authority")
        key = _selected_identity_authority_key(authority)
        if (
            not isinstance(authority, Mapping)
            or _workflow_run_id(todo) != run_id
            or str(context.get("assembly_mode") or "").strip() != expected_mode
            or str(context.get("workflow_scope") or "").strip() != expected_scope
            or key not in expected_keys
            or key in children
            or str(todo.get("workflow_instance_id") or context.get("workflow_instance_id") or "").strip()
            != key[0]
            or str(todo.get("requested_target") or context.get("requested_target") or context.get("target") or "").strip()
            != key[1]
        ):
            return None
        source = codons.get(key)
        if source is None or str(authority.get("source_codon_todo_id") or "") != str(source.get("id") or ""):
            return None
        if str(todo.get("status") or "") != "done":
            return None
        review = _latest_phase_review(state, str(todo.get("id") or ""), "assembly_review")
        if not isinstance(review, Mapping) or str(review.get("status") or "").lower() != "done":
            return None
        review_input = review.get("input") if isinstance(review.get("input"), Mapping) else None
        if not isinstance(review_input, Mapping) or not review_decision_is_approved(review.get("output"), review_card=review_input):
            return None
        evidence = review_evidence_preflight(state, todo, review_input)
        if evidence.get("ok") is not True:
            return None
        review_id = str(review.get("id") or "").strip()
        found = _downstream_artifact_records(
            todo,
            roles=_PHASE05_ARTIFACT_ROLES,
            review_id=review_id,
        )
        if found is None:
            return None
        primer_schema = str(
            found["primer_design_json"].get("schema_version") or ""
        ).strip()
        # Primerize emits v2 for vector-homology designs and v1 for the
        # explicitly supported gene-only PCA route.  A present but unknown
        # schema is never a legacy omission; it is a cross-revision artifact
        # and must fail closed.
        allowed_primer_schemas = {
            "primerize_pca.v2"
        }
        if mode_values == {"gene_only_pca"}:
            allowed_primer_schemas.add("primerize_pca.v1")
        if primer_schema not in allowed_primer_schemas:
            return None
        primer_path = str(
            found["primer_design_json"].get("path") or ""
        ).strip().replace("\\", "/").lower()
        if not (
            primer_path.endswith("/primer_design.json")
            or primer_path.endswith("_primer_design.json")
        ):
            return None
        if not _review_matches_artifacts(review, found):
            return None
        children[key] = todo
        artifacts[key] = found
    if set(children) != expected_keys:
        return None
    return control, receipt, selected, children, artifacts


def _phase06_error_correction_cohort(
    state: Mapping[str, Any], todos: list[dict[str, Any]]
) -> tuple[Mapping[str, Any], Mapping[str, Any], list[Mapping[str, Any]], dict[tuple[str, str, str, str, str], dict[str, Any]], dict[tuple[str, str, str, str, str], dict[str, Mapping[str, Any]]]] | None:
    """Validate review-free Phase-06 correction artifacts per identity."""

    base = _phase05_primer_cohort(state, todos)
    if base is None:
        return None
    control, receipt, selected, primers, primer_artifacts = base
    run_id = str(receipt.get("workflow_run_id") or "").strip()
    if _has_unreplaced_downstream_parent(
        todos, phase_id=_ERROR_CORRECTION_PHASE_ID, run_id=run_id
    ):
        return None
    expected_modes = {
        str(
            (todo.get("context") if isinstance(todo.get("context"), Mapping) else {}).get(
                "assembly_mode"
            )
            or ""
        ).strip()
        for todo in primers.values()
    }
    expected_scopes = {
        str(
            (todo.get("context") if isinstance(todo.get("context"), Mapping) else {}).get(
                "workflow_scope"
            )
            or ""
        ).strip()
        for todo in primers.values()
    }
    if len(expected_modes) != 1 or len(expected_scopes) != 1:
        return None
    expected_mode = next(iter(expected_modes))
    expected_scope = next(iter(expected_scopes))
    corrections: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    artifacts: dict[tuple[str, str, str, str, str], dict[str, Mapping[str, Any]]] = {}
    for todo in todos:
        context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
        if _todo_phase_id(todo) != _ERROR_CORRECTION_PHASE_ID or context.get("downstream_identity_role") != _DOWNSTREAM_IDENTITY_ROLE:
            continue
        authority = context.get("downstream_authority")
        key = _selected_identity_authority_key(authority)
        if (
            not isinstance(authority, Mapping)
            or _workflow_run_id(todo) != run_id
            or str(context.get("assembly_mode") or "").strip() != expected_mode
            or str(context.get("workflow_scope") or "").strip() != expected_scope
            or key not in primers
            or key in corrections
            or str(todo.get("workflow_instance_id") or context.get("workflow_instance_id") or "").strip()
            != key[0]
            or str(todo.get("requested_target") or context.get("requested_target") or context.get("target") or "").strip()
            != key[1]
        ):
            return None
        source_primer = primers[key]
        dependency = context.get("primer_design_dependency")
        dependency_todo_id = dependency.get("todo_id") if isinstance(dependency, Mapping) else ""
        expected_primer_todo_id = str(source_primer.get("id") or "")
        declared_primer_todo_id = str(context.get("source_primer_todo_id") or "")
        if (
            (declared_primer_todo_id and declared_primer_todo_id != expected_primer_todo_id)
            or (dependency_todo_id and str(dependency_todo_id) != expected_primer_todo_id)
        ):
            return None
        if str(todo.get("status") or "") != "done":
            return None
        correction_records = [
            raw for raw in _downstream_lineage(todo)
            if str(raw.get("role") or "").strip().lower() in _PHASE06_ARTIFACT_ROLES
        ]
        if len(correction_records) != 1:
            return None
        raw = correction_records[0]
        path = str(raw.get("path") or "").strip().replace("\\", "/")
        digest = str(raw.get("sha256") or "").strip().lower()
        producer_instance = str(
            raw.get("producer_workflow_instance_id")
            or raw.get("producer_workflow_instance")
            or raw.get("workflow_instance_id")
            or ""
        ).strip()
        role = str(raw.get("role") or "").strip().lower()
        if (
            not path.startswith("/home/user/bucket/")
            or ".." in path.split("/")
            or not path.endswith("/correction_plan.json")
            or not _STRICT_SHA256_RE.fullmatch(digest)
            or producer_instance != str(todo.get("workflow_instance_id") or context.get("workflow_instance_id") or "").strip()
            or str(raw.get("schema_version") or "").strip() != "error_correction_plan.v1"
        ):
            return None
        found = {role: dict(raw)}
        # Bind correction input to the exact preceding primer artifact.  This
        # rejects a sibling target or an older revision with the same filename.
        dep = context.get("primer_design_artifact")
        primer = primer_artifacts[key].get("primer_design_json")
        if not isinstance(dep, Mapping) or not isinstance(primer, Mapping) or (
            str(dep.get("path") or "").replace("\\", "/") != str(primer.get("path") or "").replace("\\", "/")
            or str(dep.get("sha256") or "").lower() != str(primer.get("sha256") or "").lower()
        ):
            return None
        corrections[key] = todo
        artifacts[key] = found
    if set(corrections) != set(primers):
        return None
    return control, receipt, selected, corrections, artifacts


def _phase07_order_cohort(
    state: Mapping[str, Any], todos: list[dict[str, Any]]
) -> tuple[Mapping[str, Any], Mapping[str, Any], list[Mapping[str, Any]], dict[tuple[str, str, str, str, str], dict[str, Any]], dict[tuple[str, str, str, str, str], dict[str, Mapping[str, Any]]]] | None:
    """Validate every approved Phase-07 order package and handoff."""

    base = _phase06_error_correction_cohort(state, todos)
    if base is None:
        return None
    control, receipt, selected, corrections, correction_artifacts = base
    run_id = str(receipt.get("workflow_run_id") or "").strip()
    if _has_unreplaced_downstream_parent(
        todos, phase_id=_OLIGO_ORDER_PHASE_ID, run_id=run_id
    ):
        return None
    expected_modes = {
        str(
            (todo.get("context") if isinstance(todo.get("context"), Mapping) else {}).get(
                "assembly_mode"
            )
            or ""
        ).strip()
        for todo in corrections.values()
    }
    expected_scopes = {
        str(
            (todo.get("context") if isinstance(todo.get("context"), Mapping) else {}).get(
                "workflow_scope"
            )
            or ""
        ).strip()
        for todo in corrections.values()
    }
    if len(expected_modes) != 1 or len(expected_scopes) != 1:
        return None
    expected_mode = next(iter(expected_modes))
    expected_scope = next(iter(expected_scopes))
    orders: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    artifacts: dict[tuple[str, str, str, str, str], dict[str, Mapping[str, Any]]] = {}
    for todo in todos:
        context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
        if _todo_phase_id(todo) != _OLIGO_ORDER_PHASE_ID or context.get("downstream_identity_role") != _DOWNSTREAM_IDENTITY_ROLE:
            continue
        authority = context.get("downstream_authority")
        key = _selected_identity_authority_key(authority)
        if (
            not isinstance(authority, Mapping)
            or _workflow_run_id(todo) != run_id
            or str(context.get("assembly_mode") or "").strip() != expected_mode
            or str(context.get("workflow_scope") or "").strip() != expected_scope
            or key not in corrections
            or key in orders
            or str(todo.get("workflow_instance_id") or context.get("workflow_instance_id") or "").strip()
            != key[0]
            or str(todo.get("requested_target") or context.get("requested_target") or context.get("target") or "").strip()
            != key[1]
        ):
            return None
        source_correction = corrections[key]
        dependency = context.get("error_correction_dependency")
        dependency_todo_id = dependency.get("todo_id") if isinstance(dependency, Mapping) else ""
        expected_correction_todo_id = str(source_correction.get("id") or "")
        declared_correction_todo_id = str(context.get("source_error_correction_todo_id") or "")
        if (
            (declared_correction_todo_id and declared_correction_todo_id != expected_correction_todo_id)
            or (dependency_todo_id and str(dependency_todo_id) != expected_correction_todo_id)
        ):
            return None
        if str(todo.get("status") or "") != "done":
            return None
        # The order phase must consume the exact correction artifact that was
        # produced by its immediately preceding identity-bound Phase 06 child.
        # A matching source Todo id alone is insufficient: a stale/sibling
        # correction_plan.json can otherwise be injected into the order
        # context while retaining the same dependency id.
        correction_dependency = context.get("error_correction_plan_artifact")
        correction_lineage = correction_artifacts.get(key)
        correction_role = next(iter(correction_lineage), "") if isinstance(correction_lineage, Mapping) else ""
        correction_ref = correction_lineage.get(correction_role) if isinstance(correction_lineage, Mapping) else None
        if (
            not isinstance(correction_dependency, Mapping)
            or not isinstance(correction_ref, Mapping)
            or str(correction_dependency.get("role") or "").strip().lower()
            not in _PHASE06_ARTIFACT_ROLES
            or correction_role not in _PHASE06_ARTIFACT_ROLES
            or str(correction_dependency.get("path") or "").strip().replace("\\", "/")
            != str(correction_ref.get("path") or "").strip().replace("\\", "/")
            or str(correction_dependency.get("sha256") or "").strip().lower()
            != str(correction_ref.get("sha256") or "").strip().lower()
        ):
            return None
        review = _latest_phase_review(state, str(todo.get("id") or ""), "order_preview")
        if not isinstance(review, Mapping) or str(review.get("status") or "").lower() != "done":
            return None
        review_input = review.get("input") if isinstance(review.get("input"), Mapping) else None
        if not isinstance(review_input, Mapping) or not review_decision_is_approved(review.get("output"), review_card=review_input):
            return None
        evidence = review_evidence_preflight(state, todo, review_input)
        if evidence.get("ok") is not True:
            return None
        found = _downstream_artifact_records(todo, roles=_PHASE07_ARTIFACT_ROLES, review_id=str(review.get("id") or "").strip())
        if found is None:
            return None
        order_path = str(found["oligo_order_file"].get("path") or "").strip().lower()
        report_path = str(found["design_report"].get("path") or "").strip().lower()
        handoff_path = str(found["design_handoff"].get("path") or "").strip().lower()
        if (
            not order_path.endswith((".csv", ".xlsx"))
            or not report_path.endswith(".md")
            or not handoff_path.endswith(".json")
        ):
            return None
        if not _review_matches_artifacts(review, found):
            return None
        orders[key] = todo
        artifacts[key] = found
    if set(orders) != set(corrections):
        return None
    return control, receipt, selected, orders, artifacts


def _phase_scope_allows_primer(todo: Mapping[str, Any]) -> bool:
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    return str(context.get("workflow_scope") or "").strip() != "vector_frame_only"


def materialize_selected_identity_primer_todos(
    state: AgentState, todos: list[dict[str, Any]]
) -> bool:
    """Release Phase 05 only after the Phase-04 boundary is complete."""

    base = _downstream_identity_expected_keys(state, todos, require_vector=False)
    if base is None:
        return False
    _control, _receipt, _selected, codons = base
    if any(
        str(
            (todo.get("context") if isinstance(todo.get("context"), Mapping) else {}).get(
                "workflow_scope"
            )
            or ""
        ).strip()
        == "vector_frame_only"
        for todo in codons.values()
    ):
        return False
    mode = next(iter({str((todo.get("context") or {}).get("assembly_mode") or "") for todo in codons.values()}), "")
    if mode == "gene_only_pca":
        # The gene-only route deliberately has no vector/frame phase.  Older
        # planner checkpoints may still contain a generic vector template;
        # close that template as superseded before the Phase-05 child can be
        # selected, while rejecting an already-materialized vector child as a
        # conflicting persisted route.
        for candidate in todos:
            if _todo_phase_id(candidate) != _VECTOR_FRAME_PHASE_ID:
                continue
            candidate_context = (
                candidate.get("context")
                if isinstance(candidate.get("context"), Mapping)
                else {}
            )
            if candidate_context.get("downstream_identity_role") == _DOWNSTREAM_IDENTITY_ROLE:
                return False
            if str(candidate.get("status") or "") in TERMINAL_TODO_STATUSES:
                if str(candidate.get("status") or "") == "superseded":
                    continue
                return False
            candidate["status"] = "superseded"
            candidate["phase_status"] = "superseded"
            candidate["result"] = (
                "Skipped because assembly_mode=gene_only_pca has no vector/frame phase."
            )
    if mode == "vector_cloning" and _phase04_vector_frame_cohort(state, todos) is None:
        return False
    return materialize_selected_identity_downstream_todos(state, todos, phase_ids=(_PRIMER_PHASE_ID,))


def materialize_selected_identity_error_correction_todos(
    state: AgentState, todos: list[dict[str, Any]]
) -> bool:
    """Release review-free Phase 06 after all Phase-05 reviews pass."""

    if _phase05_primer_cohort(state, todos) is None:
        return False
    return materialize_selected_identity_downstream_todos(state, todos, phase_ids=(_ERROR_CORRECTION_PHASE_ID,))


def materialize_selected_identity_oligo_order_todos(
    state: AgentState, todos: list[dict[str, Any]]
) -> bool:
    """Release Phase 07 after every correction artifact is bound."""

    if _phase06_error_correction_cohort(state, todos) is None:
        return False
    return materialize_selected_identity_downstream_todos(state, todos, phase_ids=(_OLIGO_ORDER_PHASE_ID,))


def _build_downstream_terminal_handoff(
    *,
    state: Mapping[str, Any],
    todos: list[dict[str, Any]],
    phase_id: str,
    code: str,
    cohort: tuple[Any, ...] | None,
    artifact_field: str,
    blocked_phase_ids: list[str],
) -> dict[str, Any] | None:
    if cohort is None:
        return None
    _control, receipt, selected, children, artifact_sets = cohort
    rows: list[dict[str, Any]] = []
    for key in sorted(children):
        child = children[key]
        rows.append(
            {
                "workflow_instance_id": key[0],
                "requested_target": key[1],
                "candidate_id": key[2],
                "accession": key[3],
                "sequence_sha256": key[4],
                "todo_id": str(child.get("id") or ""),
                "artifacts": [
                    {
                        "role": role,
                        "path": str(artifact.get("path") or ""),
                        "sha256": str(artifact.get("sha256") or "").lower(),
                    }
                    for role, artifact in sorted(artifact_sets[key].items())
                ],
            }
        )
    body = {
        "status": "complete",
        "code": code,
        "phase_id": phase_id,
        "workflow_run_id": str(receipt.get("workflow_run_id") or ""),
        "receipt_sha256": str(receipt.get("receipt_sha256") or "").lower(),
        "selected_count": len(selected),
        f"selected_{artifact_field}_todo_ids": [row["todo_id"] for row in rows],
        f"{artifact_field}_artifact_rows": rows,
        "blocked_phase_ids": list(blocked_phase_ids),
    }
    if phase_id == _OLIGO_ORDER_PHASE_ID:
        body["controller_bindings"] = [
            {
                "todo_id": row["todo_id"],
                "workflow_scope": str(
                    (children[key].get("context") if isinstance(children[key].get("context"), Mapping) else {}).get(
                        "workflow_scope"
                    )
                    or ""
                ).strip(),
                "assembly_mode": str(
                    (children[key].get("context") if isinstance(children[key].get("context"), Mapping) else {}).get(
                        "assembly_mode"
                    )
                    or ""
                ).strip(),
                "target_output_skill": str(
                    (children[key].get("context") if isinstance(children[key].get("context"), Mapping) else {}).get(
                        "target_output_skill"
                    )
                    or ""
                ).strip(),
                "automatic_lab_automation_entry": (
                    (children[key].get("context") if isinstance(children[key].get("context"), Mapping) else {}).get(
                        "automatic_lab_automation_entry"
                    )
                    is True
                ),
                "source_design_handoff_path": str(
                    (children[key].get("context") if isinstance(children[key].get("context"), Mapping) else {}).get(
                        "source_design_handoff_path"
                    )
                    or ""
                ).strip(),
                "source_design_handoff_sha256": str(
                    (children[key].get("context") if isinstance(children[key].get("context"), Mapping) else {}).get(
                        "source_design_handoff_sha256"
                    )
                    or ""
                ).strip().lower(),
            }
            for key, row in zip(sorted(children), rows)
        ]
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return {**body, "handoff_sha256": "sha256:" + digest}


def build_phase05_terminal_handoff(state: Mapping[str, Any], todos: list[dict[str, Any]]) -> dict[str, Any] | None:
    return _build_downstream_terminal_handoff(
        state=state, todos=todos, phase_id=_PRIMER_PHASE_ID,
        code=_PHASE05_TERMINAL_GATE_CODE, cohort=_phase05_primer_cohort(state, todos),
        artifact_field="primer", blocked_phase_ids=[_ERROR_CORRECTION_PHASE_ID, _OLIGO_ORDER_PHASE_ID],
    )


def build_phase06_terminal_handoff(state: Mapping[str, Any], todos: list[dict[str, Any]]) -> dict[str, Any] | None:
    return _build_downstream_terminal_handoff(
        state=state, todos=todos, phase_id=_ERROR_CORRECTION_PHASE_ID,
        code=_PHASE06_TERMINAL_GATE_CODE, cohort=_phase06_error_correction_cohort(state, todos),
        artifact_field="correction", blocked_phase_ids=[_OLIGO_ORDER_PHASE_ID],
    )


def build_phase07_terminal_handoff(state: Mapping[str, Any], todos: list[dict[str, Any]]) -> dict[str, Any] | None:
    return _build_downstream_terminal_handoff(
        state=state, todos=todos, phase_id=_OLIGO_ORDER_PHASE_ID,
        code=_PHASE07_TERMINAL_GATE_CODE, cohort=_phase07_order_cohort(state, todos),
        artifact_field="order", blocked_phase_ids=[],
    )


def _apply_downstream_continuation_gate(
    state: Mapping[str, Any],
    todos: list[dict[str, Any]],
    *,
    phase_id: str,
    code: str,
    cohort: tuple[Any, ...] | None,
    later_phase_ids: set[str],
    handoff_builder: Any,
) -> tuple[bool, dict[str, Any] | None]:
    children = [
        todo for todo in todos
        if _todo_phase_id(todo) == phase_id
        and isinstance(todo.get("context"), Mapping)
        and todo["context"].get("downstream_identity_role") == _DOWNSTREAM_IDENTITY_ROLE
    ]
    if not children:
        return False, None
    # A target-scoped failure/cancellation is a terminal route outcome, not a
    # pending child that can be represented by a blocked planner gate.  In a
    # multi-target cohort, mutating sibling planner Todos here would surface
    # ``changed=True`` and allow the scheduler/UI to treat the partial cohort
    # as forward progress.  Fail closed before any sibling mutation; a retry
    # or explicit recovery must create a new target-scoped child instead.
    if any(
        str(todo.get("status") or "").strip().lower()
        in {"failed", "cancelled", "canceled"}
        for todo in children
    ):
        return False, None
    run_id = _workflow_run_id(children[0])
    changed = False
    complete = cohort is not None
    for todo in todos:
        context_value = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
        if (
            str(todo.get("workflow") or context_value.get("workflow") or "").strip() != "gene-assembly-workflow"
            or _workflow_run_id(todo) not in {"", run_id}
            or _todo_phase_id(todo) not in later_phase_ids
            or context_value.get("downstream_identity_role") == _DOWNSTREAM_IDENTITY_ROLE
            or str(todo.get("status") or "") in TERMINAL_TODO_STATUSES
        ):
            continue
        context = dict(context_value)
        gate = {
            "status": "blocked",
            "code": code,
            "workflow_run_id": run_id,
            "cohort_complete": complete,
        }
        # Explicit field names avoid relying on a phase's display index.
        gate_field = {
            _PRIMER_PHASE_ID: "phase05_terminal_gate",
            _ERROR_CORRECTION_PHASE_ID: "phase06_terminal_gate",
            _OLIGO_ORDER_PHASE_ID: "phase07_terminal_gate",
        }[phase_id]
        if context.get(gate_field) != gate:
            context[gate_field] = gate
            todo["context"] = context
            changed = True
        if str(todo.get("status") or "") in ACTIVE_TODO_STATUSES:
            todo["status"] = "planned"
            todo["phase_status"] = "planned"
            changed = True
    handoff = handoff_builder(state, todos) if complete else None
    if handoff is not None:
        gate_field = {
            _PRIMER_PHASE_ID: "phase05_terminal_gate",
            _ERROR_CORRECTION_PHASE_ID: "phase06_terminal_gate",
            _OLIGO_ORDER_PHASE_ID: "phase07_terminal_gate",
        }[phase_id]
        for todo in todos:
            context_value = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
            if _todo_phase_id(todo) not in later_phase_ids or _workflow_run_id(todo) not in {"", run_id}:
                continue
            context = dict(context_value)
            gate = dict(context.get(gate_field) or {})
            gate["cohort_complete"] = True
            context[gate_field] = gate
            todo["context"] = context
    return changed, handoff


def apply_selected_identity_primer_continuation_gate(state: Mapping[str, Any], todos: list[dict[str, Any]]) -> tuple[bool, dict[str, Any] | None]:
    return _apply_downstream_continuation_gate(
        state, todos, phase_id=_PRIMER_PHASE_ID, code=_PHASE05_TERMINAL_GATE_CODE,
        cohort=_phase05_primer_cohort(state, todos),
        later_phase_ids={_ERROR_CORRECTION_PHASE_ID, _OLIGO_ORDER_PHASE_ID},
        handoff_builder=build_phase05_terminal_handoff,
    )


def apply_selected_identity_error_correction_continuation_gate(state: Mapping[str, Any], todos: list[dict[str, Any]]) -> tuple[bool, dict[str, Any] | None]:
    return _apply_downstream_continuation_gate(
        state, todos, phase_id=_ERROR_CORRECTION_PHASE_ID, code=_PHASE06_TERMINAL_GATE_CODE,
        cohort=_phase06_error_correction_cohort(state, todos),
        later_phase_ids={_OLIGO_ORDER_PHASE_ID}, handoff_builder=build_phase06_terminal_handoff,
    )


def apply_selected_identity_oligo_order_continuation_gate(state: Mapping[str, Any], todos: list[dict[str, Any]]) -> tuple[bool, dict[str, Any] | None]:
    changed, handoff = _apply_downstream_continuation_gate(
        state, todos, phase_id=_OLIGO_ORDER_PHASE_ID, code=_PHASE07_TERMINAL_GATE_CODE,
        cohort=_phase07_order_cohort(state, todos), later_phase_ids=set(),
        handoff_builder=build_phase07_terminal_handoff,
    )
    if handoff is None:
        return changed, None

    # The gene-assembly -> AlphaTool edge is a controller-owned consequence of
    # one exact, approved order package.  Bind it only after the Phase-07
    # cohort validator has authenticated every target's order/report/handoff
    # artifacts.  A conflicting planner value is corruption, not something to
    # silently repair from prose.
    cohort = _phase07_order_cohort(state, todos)
    if cohort is None:
        return changed, None
    _control, _receipt, _selected, orders, artifact_sets = cohort
    scopes = {
        str(
            (todo.get("context") if isinstance(todo.get("context"), Mapping) else {}).get(
                "workflow_scope"
            )
            or ""
        ).strip()
        for todo in orders.values()
    }
    modes = {
        str(
            (todo.get("context") if isinstance(todo.get("context"), Mapping) else {}).get(
                "assembly_mode"
            )
            or ""
        ).strip()
        for todo in orders.values()
    }
    if len(scopes) != 1 or len(modes) != 1:
        return changed, None
    scope = next(iter(scopes))
    mode = next(iter(modes))
    if scope == "assembly_only" and mode in {"vector_cloning", "gene_only_pca"}:
        if any(
            (
                (todo.get("context") if isinstance(todo.get("context"), Mapping) else {}).get(
                    "automatic_lab_automation_entry"
                )
                is True
            )
            or str(
                (todo.get("context") if isinstance(todo.get("context"), Mapping) else {}).get(
                    "target_output_skill"
                )
                or ""
            ).strip()
            for todo in orders.values()
        ):
            return changed, None
        return changed, handoff
    if scope != "full_alphatool" or mode != "vector_cloning":
        return changed, None
    pending_updates: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for key, todo in orders.items():
        context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
        scope = str(context.get("workflow_scope") or "").strip()
        mode = str(context.get("assembly_mode") or "").strip()
        target_output = str(context.get("target_output_skill") or "").strip()
        if scope != "full_alphatool" or mode != "vector_cloning":
            return changed, None
        if target_output not in {"", "device-sop-to-alphatool"}:
            return changed, None
        handoff_artifact = artifact_sets.get(key, {}).get("design_handoff")
        if not isinstance(handoff_artifact, Mapping):
            return changed, None
        handoff_path = str(handoff_artifact.get("path") or "").strip().replace("\\", "/")
        handoff_sha = str(handoff_artifact.get("sha256") or "").strip().lower()
        if not handoff_path or not _STRICT_SHA256_RE.fullmatch(handoff_sha):
            return changed, None
        updated = dict(context)
        updates = {
            "workflow_scope": "full_alphatool",
            "gene_assembly_workflow_scope": "full_alphatool",
            "assembly_mode": "vector_cloning",
            "target_output_skill": "device-sop-to-alphatool",
            "automatic_lab_automation_entry": True,
            "source_design_handoff_path": handoff_path,
            "source_design_handoff_sha256": handoff_sha,
            "source_design_handoff_binding_required": True,
            "source_design_handoff_binding_blockers": [],
        }
        updated.update(updates)
        pending_updates.append((todo, updated))
    for todo, updated in pending_updates:
        if todo.get("context") != updated:
            todo["context"] = updated
            changed = True
    # Controller fields are part of the Phase-07 receipt identity. Rebuild the
    # handoff after the atomic updates so its digest cannot describe the
    # pre-controller parent context.
    handoff = build_phase07_terminal_handoff(state, todos)
    return changed, handoff


def _validated_selected_identity_downstream_fanout(
    state: AgentState,
    todos: list[dict[str, Any]],
) -> bool:
    """Verify that every approved identity owns a complete Phase-04+ chain.

    The Phase-03 continuation gate must not be removed merely because a single
    downstream Todo happens to exist.  This validator checks the Cartesian
    product of immutable identity authority and the route's exact phase set,
    together with the optimized artifact handoff and superseded planner
    templates.  Any missing, duplicate, foreign, or partially persisted child
    keeps the workflow fail-closed.
    """

    cohort = _validated_phase03_codon_cohort(state, todos)
    if cohort is None:
        return False
    control, receipt, selected, codons_by_key, artifacts_by_key = cohort
    del control, selected  # the cohort validator already checked these bindings
    run_id = str(receipt.get("workflow_run_id") or "").strip()
    if not run_id:
        return False

    mode_values = {
        str(
            (codon.get("context") if isinstance(codon.get("context"), Mapping) else {}).get(
                "assembly_mode"
            )
            or ""
        ).strip()
        for codon in codons_by_key.values()
    }
    if len(mode_values) != 1:
        return False
    phases = _downstream_phases_for_assembly_mode(next(iter(mode_values)))
    if phases is None:
        return False

    expected_pairs = {(key, phase_id) for key in codons_by_key for phase_id in phases}
    actual: dict[tuple[tuple[str, str, str, str, str], str], dict[str, Any]] = {}
    for todo in todos:
        context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
        if context.get("downstream_identity_role") != _DOWNSTREAM_IDENTITY_ROLE:
            continue
        if _workflow_run_id(todo) != run_id:
            return False
        authority = context.get("downstream_authority")
        if not isinstance(authority, Mapping):
            return False
        key = _selected_identity_authority_key(authority)
        phase_id = _todo_phase_id(todo) or ""
        pair = (key, phase_id)
        if pair not in expected_pairs or pair in actual:
            return False
        codon = codons_by_key.get(key)
        optimized = artifacts_by_key.get(key, {}).get("optimized_sequence")
        if codon is None or not isinstance(optimized, Mapping):
            return False
        codon_context = (
            codon.get("context") if isinstance(codon.get("context"), Mapping) else {}
        )
        expected_host = str(
            codon_context.get("confirmed_expression_host")
            or codon_context.get("expression_host")
            or ""
        ).strip()
        expected_slug = str(codon_context.get("sequence_output_slug") or "").strip()
        expected_path = str(optimized.get("path") or "").strip().replace("\\", "/")
        expected_file_sha = str(optimized.get("sha256") or "").strip().lower()
        expected_sequence_sha = str(
            optimized.get("sequence_sha256") or ""
        ).strip().lower()
        if (
            str(authority.get("workflow_run_id") or "").strip() != run_id
            or str(authority.get("workflow_instance_id") or "").strip() != key[0]
            or str(authority.get("requested_target") or "").strip() != key[1]
            or str(authority.get("candidate_id") or "").strip() != key[2]
            or str(authority.get("accession") or "").strip() != key[3]
            or str(authority.get("sequence_sha256") or "").strip().lower() != key[4]
            or str(authority.get("source_receipt_sha256") or "").strip().lower()
            != str(receipt.get("receipt_sha256") or "").strip().lower()
            or str(authority.get("source_codon_todo_id") or "").strip()
            != str(codon.get("id") or "").strip()
            or str(authority.get("confirmed_expression_host") or "").strip()
            != expected_host
            or str(authority.get("sequence_output_slug") or "").strip() != expected_slug
            or str(authority.get("optimized_sequence_path") or "").strip().replace(
                "\\", "/"
            )
            != expected_path
            or str(authority.get("optimized_sequence_sha256") or "").strip().lower()
            != expected_file_sha
            or str(
                authority.get("optimized_sequence_sequence_sha256") or ""
            ).strip().lower()
            != expected_sequence_sha
            or str(authority.get("phase_id") or "").strip() != phase_id
        ):
            return False

        # The child context must carry the same immutable handoff used by the
        # command contract; copied parent values are not sufficient authority.
        if (
            str(todo.get("workflow_instance_id") or "").strip() != key[0]
            or str(todo.get("requested_target") or "").strip() != key[1]
            or context.get("source_codon_todo_id") != str(codon.get("id") or "")
            or context.get("sequence_output_slug") != expected_slug
            or context.get("confirmed_expression_host") != expected_host
        ):
            return False
        artifact = context.get("optimized_sequence_artifact")
        if not isinstance(artifact, Mapping):
            return False
        if any(
            str(artifact.get(field) or "").strip().replace("\\", "/")
            != expected
            for field, expected in (
                ("path", expected_path),
                ("sha256", expected_file_sha),
                ("sequence_sha256", expected_sequence_sha),
            )
        ):
            return False
        actual[pair] = todo

    if set(actual) != expected_pairs:
        return False

    # Every planner-authored template for an applicable downstream phase must
    # have been replaced.  Leaving one pending parent beside a complete child
    # chain would allow the scheduler to execute an unbound generic phase later.
    selected_targets = {
        str(key[1]).strip() for key in codons_by_key if str(key[1]).strip()
    }
    for phase_id in phases:
        parents = [
            todo
            for todo in todos
            if _todo_phase_id(todo) == phase_id
            and (
                _workflow_run_id(todo) in {"", run_id}
                and (
                    todo.get("context", {}).get("downstream_identity_role")
                    if isinstance(todo.get("context"), Mapping)
                    else None
                )
                != _DOWNSTREAM_IDENTITY_ROLE
            )
        ]
        if not parents or any(
            str(parent.get("status") or "") != "superseded" for parent in parents
        ):
            return False
        # A targeted parent set must cover all selected targets; this catches a
        # stale partial template set even when all currently persisted children
        # happen to belong to one target.
        parent_targets = {
            str(
                parent.get("requested_target")
                or (
                    parent.get("context", {}).get("requested_target")
                    if isinstance(parent.get("context"), Mapping)
                    else ""
                )
                or ""
            ).strip()
            for parent in parents
        }
        if parent_targets and not selected_targets.issubset(parent_targets):
            # A single generic parent intentionally has no target; its fan-out
            # metadata is checked below instead of guessing target ownership.
            if parent_targets != {""}:
                return False

    return True


def _phase02_host_cohort_gate(todo: Mapping[str, Any]) -> bool:
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    gate = context.get("phase02_terminal_gate")
    return bool(
        isinstance(gate, Mapping)
        and gate.get("status") == "blocked"
        and gate.get("code") == _PHASE02_TERMINAL_GATE_CODE
    )


def apply_selected_identity_host_continuation_gate(
    state: AgentState,
    todos: list[dict[str, Any]],
) -> tuple[bool, dict[str, Any] | None]:
    """Hold Phase 03+ after Phase-02 fan-out, even once hosts are confirmed."""

    cohort = _validated_selected_identity_cohort(state, todos)
    if cohort is None:
        return False, None
    control, receipt, selected, children_by_key = cohort
    run_id = str(receipt.get("workflow_run_id") or "").strip()
    expected_authorities = {
        _selected_receipt_row_key(row): _phase02_host_authority(
            control=control,
            receipt=receipt,
            selected_row=row,
            source_identity_todo=children_by_key[_selected_receipt_row_key(row)],
        )
        for row in selected
    }
    host_children = [
        todo
        for todo in todos
        if _workflow_run_id(todo) == run_id
        and isinstance(todo.get("context"), Mapping)
        and todo["context"].get("host_confirmation_role")
        == _HOST_SELECTED_IDENTITY_ROLE
    ]
    actual_keys: set[tuple[str, str, str, str, str]] = set()
    for host in host_children:
        context = host.get("context") if isinstance(host.get("context"), Mapping) else {}
        authority = context.get("host_confirmation_authority")
        key = _host_authority_key(authority)
        if (
            not all(key)
            or key in actual_keys
            or not isinstance(authority, Mapping)
            or dict(authority) != expected_authorities.get(key)
            or str(host.get("workflow_instance_id") or "").strip() != key[0]
            or str(host.get("requested_target") or "").strip() != key[1]
        ):
            return False, None
        actual_keys.add(key)
    if len(host_children) != len(expected_authorities) or actual_keys != set(expected_authorities):
        return False, None

    host_complete = all(str(todo.get("status") or "") == "done" for todo in host_children)
    changed = False
    for todo in todos:
        role = _sequence_phase_role(todo)
        if role in {
            _SEQUENCE_DISCOVERY_ROLE,
            _SEQUENCE_CANDIDATE_CONTROL_ROLE,
            _SEQUENCE_SELECTED_IDENTITY_ROLE,
        }:
            continue
        context_value = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
        if context_value.get("codon_optimization_role") == _CODON_SELECTED_IDENTITY_ROLE:
            # A validated Phase-03 child replaces the former bounded Phase-02
            # terminal handoff. It owns the stricter Phase-03 boundary below.
            continue
        # Vector/frame children are materialized only after the complete
        # receipt-bound Phase-03 cohort has validated.  They are the next
        # executable boundary, not Phase-02 work; copying the host-cohort gate
        # onto them leaves the child blocked and makes terminal inspection
        # misclassify an approved optimization as an unfinished Phase-03 step.
        if (
            context_value.get("downstream_identity_role") == _DOWNSTREAM_IDENTITY_ROLE
            and _todo_phase_id(todo) in _DOWNSTREAM_PHASE_IDS
        ):
            # Also heal a checkpoint created by the pre-fix scheduler.  Such a
            # child may already carry the stale Phase-02 gate; merely skipping
            # it would leave the old gate in place across every resume.
            context = dict(context_value)
            stale_gate_removed = False
            for gate_field in (
                "phase01_terminal_gate",
                "phase02_terminal_gate",
                "phase03_terminal_gate",
                "phase04_terminal_gate",
            ):
                if gate_field in context:
                    context.pop(gate_field, None)
                    stale_gate_removed = True
            if stale_gate_removed:
                todo["context"] = context
                changed = True
            continue
        if (
            str(todo.get("workflow") or context_value.get("workflow") or "").strip()
            != "gene-assembly-workflow"
            or _workflow_run_id(todo) not in {"", run_id}
            or _todo_phase_id(todo) in {None, _SEQUENCE_IDENTITY_PHASE_ID, _HOST_CONFIRMATION_PHASE_ID}
            or str(todo.get("status") or "") in TERMINAL_TODO_STATUSES
        ):
            continue
        context = dict(context_value)
        context.pop("phase01_terminal_gate", None)
        gate = {
            "status": "blocked",
            "code": _PHASE02_TERMINAL_GATE_CODE,
            "workflow_run_id": run_id,
            "selected_count": len(selected),
            "host_cohort_complete": host_complete,
        }
        if context.get("phase02_terminal_gate") != gate:
            context["phase02_terminal_gate"] = gate
            todo["context"] = context
            changed = True
        if str(todo.get("status") or "") in ACTIVE_TODO_STATUSES:
            todo["status"] = "planned"
            todo["phase_status"] = "planned"
            changed = True

    if not host_complete:
        return changed, None
    if any(
        isinstance(todo.get("context"), Mapping)
        and todo["context"].get("codon_optimization_role")
        == _CODON_SELECTED_IDENTITY_ROLE
        for todo in todos
        if _workflow_run_id(todo) == run_id
    ):
        return changed, None
    handoff = {
        "status": "complete",
        "code": _PHASE02_TERMINAL_GATE_CODE,
        "workflow_run_id": run_id,
        "control_todo_id": str(control.get("id") or ""),
        "receipt_sha256": str(receipt.get("receipt_sha256") or ""),
        "selected_count": len(selected),
        "selected_host_todo_ids": [str(todo.get("id") or "") for todo in host_children],
    }
    return changed, handoff


def _phase03_codon_cohort_gate(todo: Mapping[str, Any]) -> bool:
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    gate = context.get("phase03_terminal_gate")
    return bool(
        isinstance(gate, Mapping)
        and gate.get("status") == "blocked"
        and gate.get("code") == _PHASE03_TERMINAL_GATE_CODE
    )


def _phase04_terminal_todo_is_blocked(todo: Mapping[str, Any]) -> bool:
    """Return whether a later phase is held behind the Phase-04 boundary."""

    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    gate = context.get("phase04_terminal_gate")
    return bool(
        isinstance(gate, Mapping)
        and gate.get("status") == "blocked"
        and gate.get("code") == _PHASE04_TERMINAL_GATE_CODE
    )


def _phase05_terminal_todo_is_blocked(todo: Mapping[str, Any]) -> bool:
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    gate = context.get("phase05_terminal_gate")
    return bool(
        isinstance(gate, Mapping)
        and gate.get("status") == "blocked"
        and gate.get("code") == _PHASE05_TERMINAL_GATE_CODE
    )


def _phase06_terminal_todo_is_blocked(todo: Mapping[str, Any]) -> bool:
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    gate = context.get("phase06_terminal_gate")
    return bool(
        isinstance(gate, Mapping)
        and gate.get("status") == "blocked"
        and gate.get("code") == _PHASE06_TERMINAL_GATE_CODE
    )


def _phase07_terminal_todo_is_blocked(todo: Mapping[str, Any]) -> bool:
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    gate = context.get("phase07_terminal_gate")
    return bool(
        isinstance(gate, Mapping)
        and gate.get("status") == "blocked"
        and gate.get("code") == _PHASE07_TERMINAL_GATE_CODE
    )


def _clear_stale_downstream_child_gates(todos: list[dict[str, Any]]) -> bool:
    """Heal pre-fix checkpoints whose identity children inherited parent gates."""

    changed = False
    gate_fields = (
        "phase04_terminal_gate",
        "phase05_terminal_gate",
        "phase06_terminal_gate",
        "phase07_terminal_gate",
    )
    for todo in todos:
        context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
        if context.get("downstream_identity_role") != _DOWNSTREAM_IDENTITY_ROLE:
            continue
        updated = dict(context)
        removed = False
        for field in gate_fields:
            if field in updated:
                updated.pop(field, None)
                removed = True
        if removed:
            todo["context"] = updated
            changed = True
    return changed


def apply_selected_identity_codon_continuation_gate(
    state: AgentState,
    todos: list[dict[str, Any]],
) -> tuple[bool, dict[str, Any] | None]:
    """Hold Phase 04+ until every receipt-bound optimization is approved."""

    cohort = _validated_phase02_host_cohort(state, todos)
    if cohort is None:
        return False, None
    control, receipt, selected, hosts_by_key = cohort
    run_id = str(receipt.get("workflow_run_id") or "").strip()
    expected = {
        key: _phase03_codon_authority(host)
        for key, host in hosts_by_key.items()
    }
    if any(authority is None for authority in expected.values()):
        return False, None
    children = [
        todo
        for todo in todos
        if _workflow_run_id(todo) == run_id
        and isinstance(todo.get("context"), Mapping)
        and todo["context"].get("codon_optimization_role")
        == _CODON_SELECTED_IDENTITY_ROLE
    ]
    actual: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    for child in children:
        context = child.get("context") if isinstance(child.get("context"), Mapping) else {}
        authority = context.get("codon_optimization_authority")
        key = _phase03_authority_key(authority)
        if (
            not all(key)
            or key in actual
            or not isinstance(authority, Mapping)
            or dict(authority) != expected.get(key)
            or str(child.get("workflow_instance_id") or "") != key[0]
            or str(child.get("requested_target") or "") != key[1]
            or context.get("confirmed_expression_host")
            != authority.get("confirmed_expression_host")
        ):
            return False, None
        actual[key] = child
    if set(actual) != set(expected):
        return False, None

    complete = all(str(child.get("status") or "") == "done" for child in children)
    changed = False
    for todo in todos:
        context_value = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
        role = _sequence_phase_role(todo)
        if (
            role in {
                _SEQUENCE_DISCOVERY_ROLE,
                _SEQUENCE_CANDIDATE_CONTROL_ROLE,
                _SEQUENCE_SELECTED_IDENTITY_ROLE,
            }
            or context_value.get("host_confirmation_role") == _HOST_SELECTED_IDENTITY_ROLE
            or context_value.get("codon_optimization_role") == _CODON_SELECTED_IDENTITY_ROLE
            # Phase 04 is released as a separate, receipt-bound child set.
            # Do not reapply the Phase-03 freeze to those children after they
            # are materialized; Phase 05+ remains behind the Phase-04 gate.
            or (
                context_value.get("downstream_identity_role")
                == _DOWNSTREAM_IDENTITY_ROLE
                and _todo_phase_id(todo) in _DOWNSTREAM_PHASE_IDS
            )
        ):
            continue
        if (
            str(todo.get("workflow") or context_value.get("workflow") or "").strip()
            != "gene-assembly-workflow"
            or _workflow_run_id(todo) not in {"", run_id}
            or _todo_phase_id(todo)
            in {
                None,
                _SEQUENCE_IDENTITY_PHASE_ID,
                _HOST_CONFIRMATION_PHASE_ID,
                _CODON_OPTIMIZATION_PHASE_ID,
            }
            or str(todo.get("status") or "") in TERMINAL_TODO_STATUSES
        ):
            continue
        context = dict(context_value)
        context.pop("phase01_terminal_gate", None)
        context.pop("phase02_terminal_gate", None)
        gate = {
            "status": "blocked",
            "code": _PHASE03_TERMINAL_GATE_CODE,
            "workflow_run_id": run_id,
            "selected_count": len(selected),
            "codon_cohort_complete": complete,
        }
        if context.get("phase03_terminal_gate") != gate:
            context["phase03_terminal_gate"] = gate
            todo["context"] = context
            changed = True
        if str(todo.get("status") or "") in ACTIVE_TODO_STATUSES:
            todo["status"] = "planned"
            todo["phase_status"] = "planned"
            changed = True
    if not complete:
        return changed, None

    # A Todo status alone is not approval authority.  Require the exact,
    # receipt-bound optimization review and its paired validated artifacts
    # before minting the terminal handoff.  This keeps a forged/manual
    # ``done`` mutation from being reported as a successful Phase-03 run.
    if _validated_phase03_codon_cohort({**dict(state), "todos": todos}, todos) is None:
        return changed, None

    # Phase 03 is deliberately terminal for this validation slice.  Keep every
    # later planner template behind the exact gate written above and emit a
    # hash-bound handoff so both the summary node and durable finalizer stop
    # here.  A later phase may be enabled by a separate, explicit continuation
    # release; it must not be inferred from an optimization approval.
    handoff = {
        "status": "complete",
        "code": _PHASE03_TERMINAL_GATE_CODE,
        "workflow_run_id": run_id,
        "control_todo_id": str(control.get("id") or ""),
        "receipt_sha256": str(receipt.get("receipt_sha256") or ""),
        "selected_count": len(selected),
        "selected_codon_todo_ids": [
            str(todo.get("id") or "") for todo in children
        ],
    }
    return changed, handoff


def apply_phase01_terminal_handoff(
    state: AgentState,
    todos: list[dict[str, Any]],
) -> tuple[bool, dict[str, Any] | None]:
    """Close the Phase-01-only boundary without activating Phase 02.

    The candidate-set receipt is the sole user decision for this bounded
    workflow slice.  Once every selected identity child has a done status, all
    later planner-authored Todos remain durable but are explicitly held behind
    a terminal-scope gate.  This is intentionally not a continuation/fan-out:
    no target is collapsed and no downstream Todo is allowed to run against an
    unbound workflow instance.
    """

    cohort = _validated_selected_identity_cohort(state, todos)
    if cohort is None:
        return False, None
    control, receipt, selected, children_by_key = cohort
    run_id = str(receipt.get("workflow_run_id") or "").strip()
    selected_children = [
        children_by_key[_selected_receipt_row_key(row)] for row in selected
    ]

    # Phase 02 has its own fan-out and terminal boundary.  Never let this
    # legacy Phase-01-only closure re-freeze its per-identity host children.
    if any(
        isinstance(todo.get("context"), Mapping)
        and todo["context"].get("host_confirmation_role")
        == _HOST_SELECTED_IDENTITY_ROLE
        for todo in todos
        if _workflow_run_id(todo) == run_id
    ):
        return False, None

    changed = False
    for todo in todos:
        role = _sequence_phase_role(todo)
        if role in {
            _SEQUENCE_DISCOVERY_ROLE,
            _SEQUENCE_CANDIDATE_CONTROL_ROLE,
            _SEQUENCE_SELECTED_IDENTITY_ROLE,
        }:
            continue
        context_value = (
            todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
        )
        if (
            str(todo.get("workflow") or context_value.get("workflow") or "").strip()
            != "gene-assembly-workflow"
            or _todo_phase_id(todo) in {None, _SEQUENCE_IDENTITY_PHASE_ID}
        ):
            continue
        if _workflow_run_id(todo) not in {"", run_id}:
            continue
        if str(todo.get("status") or "") in TERMINAL_TODO_STATUSES:
            continue
        context = (
            dict(todo.get("context"))
            if isinstance(todo.get("context"), Mapping)
            else {}
        )
        gate = {
            "status": "blocked",
            "code": _PHASE01_TERMINAL_GATE_CODE,
            "workflow_run_id": run_id,
            "selected_count": len(selected),
        }
        if context.get("phase01_terminal_gate") != gate:
            context["phase01_terminal_gate"] = gate
            todo["context"] = context
            changed = True
        if todo.get("status") in ACTIVE_TODO_STATUSES:
            todo["status"] = "planned"
            todo["phase_status"] = "planned"
            changed = True

    handoff = {
        "status": "complete",
        "code": _PHASE01_TERMINAL_GATE_CODE,
        "workflow_run_id": run_id,
        "control_todo_id": str(control.get("id") or ""),
        "receipt_sha256": str(receipt.get("receipt_sha256") or ""),
        "selected_count": len(selected),
        "selected_identity_todo_ids": [
            str(todo.get("id") or "") for todo in selected_children
        ],
        "selected_targets": [
            str(row.get("requested_target") or "").strip()
            for row in selected
            if isinstance(row, Mapping)
        ],
    }
    return changed, handoff


def activate_next_todo_phase(state: AgentState) -> dict[str, Any]:
    """Select the next executable todo and activate exactly its phase."""

    todos = normalize_todos(state.get("todos"))
    if _clear_stale_downstream_child_gates(todos):
        normalize_todo_phase_statuses(todos)
    # A checkpoint with multiple running Todos is already corrupt. Never try to
    # repair it by activating or closing additional work: propagate a stable
    # runtime failure so the worker can terminate the Run instead of executing
    # concurrent phases against ambiguous artifact lineage.
    _unique_running_todo_or_raise(todos)
    if _reopen_incomplete_declared_phases(todos):
        normalize_todo_phase_statuses(todos)
    if materialize_sequence_candidate_identity_todos(state, todos):
        normalize_todo_phase_statuses(todos)
    # The explicit panel boundary follows the candidate-set identity children
    # and precedes every target-scoped Phase-02 child.  Materialize and gate it
    # before host fan-out; doing this later lets a valid candidate-set receipt
    # accidentally activate host cards first.
    if materialize_sequence_panel_control_todo(state, todos):
        normalize_todo_phase_statuses(todos)
    if apply_sequence_panel_selection_gates(todos):
        normalize_todo_phase_statuses(todos)
    if materialize_selected_identity_host_confirmation_todos(state, todos):
        normalize_todo_phase_statuses(todos)
    # A resumed checkpoint may contain a completed host review whose Todo was
    # not closed before the worker stopped.  Close that exact child before
    # attempting the Phase-03 fan-out; otherwise this pass can incorrectly
    # conclude that no downstream work is ready and route to summarize.
    if _close_confirmed_host_phase(todos, state):
        normalize_todo_phase_statuses(todos)
    if materialize_selected_identity_codon_optimization_todos(state, todos):
        normalize_todo_phase_statuses(todos)
    # Phase 04 is an explicit continuation boundary.  Materialize only the
    # vector/frame child set once every Phase-03 identity is approved; never
    # fan out primer/error-correction/order work as a side effect.
    if materialize_selected_identity_vector_frame_todos(state, todos):
        normalize_todo_phase_statuses(todos)
    # Phase 03 is the current validation boundary.  Do not fan approved
    # identities into Phase 04+ during the ordinary scheduler pass; a later
    # phase requires an explicit continuation release and must never start as
    # a side effect of approving the optimization card.
    phase02_changed, phase02_handoff = apply_selected_identity_host_continuation_gate(
        state, todos
    )
    if phase02_changed:
        normalize_todo_phase_statuses(todos)
    phase03_changed, phase03_handoff = apply_selected_identity_codon_continuation_gate(
        state, todos
    )
    if phase03_changed:
        normalize_todo_phase_statuses(todos)
    phase04_changed, phase04_handoff = apply_selected_identity_vector_continuation_gate(
        state, todos
    )
    if phase04_changed:
        normalize_todo_phase_statuses(todos)
    phase05_handoff: dict[str, Any] | None = None
    phase06_handoff: dict[str, Any] | None = None
    phase07_handoff: dict[str, Any] | None = None

    # Full/assembly-only routes continue through Phases 05-07 one identity
    # cohort at a time.  ``vector_frame_only`` remains a real terminal boundary
    # and therefore keeps the Phase-04 handoff above.  The workflow scope is a
    # planner/controller field; fail closed when an old checkpoint omitted it.
    workflow_scopes = {
        str(
            (todo.get("context") if isinstance(todo.get("context"), Mapping) else {}).get(
                "workflow_scope"
            )
            or ""
        ).strip()
        for todo in todos
        if str(
            (todo.get("context") if isinstance(todo.get("context"), Mapping) else {}).get(
                "workflow_scope"
            )
            or ""
        ).strip()
    }
    continuation_scope = (
        next(iter(workflow_scopes))
        if len(workflow_scopes) == 1
        else ""
    )
    if continuation_scope in {"assembly_only", "full_alphatool"}:
        # gene_only_pca has no Phase-04 child and can release Phase 05 directly
        # from the approved Phase-03 cohort. Vector cloning requires the strict
        # Phase-04 artifact/review cohort first.
        if materialize_selected_identity_primer_todos(state, todos):
            normalize_todo_phase_statuses(todos)
        if materialize_selected_identity_error_correction_todos(state, todos):
            normalize_todo_phase_statuses(todos)
        if materialize_selected_identity_oligo_order_todos(state, todos):
            normalize_todo_phase_statuses(todos)
        # A non-terminal continuation must never leave the old Phase-04 marker
        # in state; otherwise terminal inspection can report a stale success.
        phase04_handoff = None
        if state.get("phase04_terminal_handoff") is not None:
            phase04_changed = True

        # Keep downstream parent templates visibly gated while the just-released
        # child is pending/running. These gates are skipped for identity-bound
        # children by the Phase-04 helper above.
        primer_changed, phase05_handoff = apply_selected_identity_primer_continuation_gate(
            state, todos
        )
        correction_changed, phase06_handoff = apply_selected_identity_error_correction_continuation_gate(
            state, todos
        )
        order_changed, phase07_handoff = apply_selected_identity_oligo_order_continuation_gate(
            state, todos
        )
        if primer_changed or correction_changed or order_changed:
            normalize_todo_phase_statuses(todos)
        # Full AlphaTool scope continues immediately into the controller-owned
        # design-to-protocol phase. Keep Phase-07 as an internal validated
        # boundary, not a terminal receipt that can win terminal inspection.
        if continuation_scope == "full_alphatool":
            phase07_handoff = None
    phase01_changed, phase01_handoff = apply_phase01_terminal_handoff(state, todos)
    if phase01_changed:
        normalize_todo_phase_statuses(todos)
    if apply_sequence_candidate_cohort_gates(todos):
        normalize_todo_phase_statuses(todos)
    if _propagate_declared_review_selection(todos, state):
        normalize_todo_phase_statuses(todos)
    if cancel_downstream_after_first_failure(todos):
        normalize_todo_phase_statuses(todos)

    # A missing ``current_todo`` can occur while recovering an old checkpoint.
    # Preserve its one authoritative running Todo rather than starting a second
    # pending phase. Review propagation above may have legitimately closed that
    # Todo, in which case normal next-phase selection continues below.
    running_todo = _unique_running_todo_or_raise(todos)
    if running_todo is not None:
        # Preserve the scheduler's dependency-gate side effect for the next
        # sequential phase. The old scan annotated that phase before returning
        # to the running Todo; omitting it makes history/UI lose the exact
        # reason downstream work remains planned.
        running_index = todos.index(running_todo)
        for waiting_todo in todos[running_index + 1 :]:
            if waiting_todo.get("status") in TERMINAL_TODO_STATUSES:
                continue
            if sequence_candidate_cohort_todo_is_blocked(waiting_todo):
                continue
            if phase01_terminal_todo_is_blocked(waiting_todo):
                continue
            if _phase02_host_cohort_gate(waiting_todo):
                continue
            if _phase03_codon_cohort_gate(waiting_todo):
                continue
            if _phase04_terminal_todo_is_blocked(waiting_todo):
                continue
            if _phase05_terminal_todo_is_blocked(waiting_todo):
                continue
            if _phase06_terminal_todo_is_blocked(waiting_todo):
                continue
            if _phase07_terminal_todo_is_blocked(waiting_todo):
                continue
            if sequence_panel_todo_is_blocked(waiting_todo):
                continue
            _declared_dependencies_ready(todos, waiting_todo)
            break
        normalize_todo_phase_statuses(todos)
        active_phase = _todo_phase_id(running_todo)
        phase_plan = sync_phase_plan(
            todos,
            state.get("phase_plan") or [],
            active_phase=active_phase,
        )
        result = {
            "todos": todos,
            "current_todo": running_todo.get("id"),
            "active_phase": active_phase,
            "phase_plan": phase_plan,
        }
        # A legacy checkpoint may retain a Phase-03 bounded marker even though
        # the current scheduler has now validated continuation into a later
        # phase.  Never let that stale marker make a later graph END look like
        # a successful Step-03 terminal run.
        if state.get("phase03_terminal_handoff") is not None:
            result["phase03_terminal_handoff"] = None
        if phase04_handoff is not None:
            result["phase04_terminal_handoff"] = phase04_handoff
        elif state.get("phase04_terminal_handoff") is not None:
            result["phase04_terminal_handoff"] = None
        if phase05_handoff is not None:
            result["phase05_terminal_handoff"] = phase05_handoff
        if phase06_handoff is not None:
            result["phase06_terminal_handoff"] = phase06_handoff
        if phase07_handoff is not None:
            result["phase07_terminal_handoff"] = phase07_handoff
        return result
    next_todo: Todo | None = None

    for todo in todos:
        if todo.get("status") == "pending" and canonical_phase_status(todo) not in TERMINAL_TODO_STATUSES:
            if sequence_candidate_cohort_todo_is_blocked(todo):
                continue
            if phase01_terminal_todo_is_blocked(todo):
                continue
            if _phase02_host_cohort_gate(todo):
                continue
            if _phase03_codon_cohort_gate(todo):
                continue
            if _phase04_terminal_todo_is_blocked(todo):
                continue
            if _phase05_terminal_todo_is_blocked(todo):
                continue
            if _phase06_terminal_todo_is_blocked(todo):
                continue
            if _phase07_terminal_todo_is_blocked(todo):
                continue
            if sequence_panel_todo_is_blocked(todo):
                continue
            if not _declared_dependencies_ready(todos, todo):
                continue
            next_todo = todo
            break

    if next_todo is None:
        for todo in todos:
            context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
            if todo.get("status") in TERMINAL_TODO_STATUSES:
                continue
            if sequence_candidate_cohort_todo_is_blocked(todo):
                continue
            if phase01_terminal_todo_is_blocked(todo):
                continue
            if _phase02_host_cohort_gate(todo):
                continue
            if _phase03_codon_cohort_gate(todo):
                continue
            if _phase04_terminal_todo_is_blocked(todo):
                continue
            if _phase05_terminal_todo_is_blocked(todo):
                continue
            if _phase06_terminal_todo_is_blocked(todo):
                continue
            if _phase07_terminal_todo_is_blocked(todo):
                continue
            if sequence_panel_todo_is_blocked(todo):
                continue
            phase_binding = _machine_phase_binding(todo)
            has_declared_dependencies = bool(
                phase_binding
                and phase_binding[1].get("activation_dependencies")
            )
            if not _declared_dependencies_ready(todos, todo):
                # Declared artifact dependencies are sequential.  Do not scan
                # past a blocked phase and activate a later consumer.
                break
            if context.get("plan_only") is True:
                if _awaits_declared_review_selection(todo):
                    # Artifact-sequential plans must stop here. Skipping this Todo
                    # would let downstream order/protocol phases run without the
                    # user's explicit strategy option.
                    break
                if not _materialize_plan_only_phase(todo):
                    continue
                # Materialization re-freezes canonical command contracts, then
                # re-applies the verified refs declared above.
                if has_declared_dependencies and not _declared_dependencies_ready(
                    todos, todo
                ):
                    break
            if todo.get("status") == "planned" and canonical_phase_status(todo) not in TERMINAL_TODO_STATUSES:
                todo["status"] = "pending"
                next_todo = todo
                break
            if todo.get("status") == "pending" and canonical_phase_status(todo) not in TERMINAL_TODO_STATUSES:
                next_todo = todo
                break

    if next_todo is None:
        idle = close_idle_phase_state({**state, "todos": todos})
        if phase01_handoff is not None:
            idle["phase01_terminal_handoff"] = phase01_handoff
        if phase02_handoff is not None:
            idle["phase02_terminal_handoff"] = phase02_handoff
        # A Phase-03 receipt is a bounded terminal marker only while no
        # receipt-bound downstream child has been released.  Once vector,
        # primer, correction, order, or controller-owned automation work is
        # present, re-emitting the old Phase-03 marker on an idle scheduler
        # pass would make the final summary regress even though all later
        # work is complete.  Keep the marker for the genuine Phase-03-only
        # boundary, and explicitly clear stale metadata for every continuation.
        downstream_continuation_exists = any(
            (
                str(
                    todo.get("context", {}).get("downstream_identity_role")
                    if isinstance(todo.get("context"), Mapping)
                    else ""
                ).strip()
                == _DOWNSTREAM_IDENTITY_ROLE
                and _todo_phase_id(todo) in _DOWNSTREAM_PHASE_IDS
                and str(todo.get("status") or "").lower()
                not in {"superseded", "cancelled"}
            )
            or str(todo.get("workflow") or "").strip()
            == "lab-automation-workflow"
            for todo in todos
        )
        if phase03_handoff is not None and not downstream_continuation_exists:
            idle["phase03_terminal_handoff"] = phase03_handoff
        elif state.get("phase03_terminal_handoff") is not None or downstream_continuation_exists:
            # Clear stale bounded metadata when a resumed checkpoint reaches a
            # normal continuation/idle decision.  A live run must not inherit
            # an old Step-03 terminal claim.
            idle["phase03_terminal_handoff"] = None
        if phase04_handoff is not None:
            idle["phase04_terminal_handoff"] = phase04_handoff
        elif state.get("phase04_terminal_handoff") is not None:
            idle["phase04_terminal_handoff"] = None
        if phase05_handoff is not None:
            idle["phase05_terminal_handoff"] = phase05_handoff
        elif state.get("phase05_terminal_handoff") is not None:
            idle["phase05_terminal_handoff"] = None
        if phase06_handoff is not None:
            idle["phase06_terminal_handoff"] = phase06_handoff
        elif state.get("phase06_terminal_handoff") is not None:
            idle["phase06_terminal_handoff"] = None
        if phase07_handoff is not None:
            idle["phase07_terminal_handoff"] = phase07_handoff
        elif state.get("phase07_terminal_handoff") is not None:
            idle["phase07_terminal_handoff"] = None
        return idle

    next_todo["status"] = "running"
    if _todo_phase_id(next_todo):
        next_todo["phase_status"] = "running"
    normalize_todo_phase_statuses(todos)

    active_phase = _todo_phase_id(next_todo)
    phase_plan = sync_phase_plan(
        todos,
        state.get("phase_plan") or [],
        active_phase=active_phase,
    )
    result = {
        "todos": todos,
        "current_todo": next_todo.get("id"),
        "active_phase": active_phase,
        "phase_plan": phase_plan,
    }
    if state.get("phase03_terminal_handoff") is not None:
        result["phase03_terminal_handoff"] = None
    if state.get("phase04_terminal_handoff") is not None:
        result["phase04_terminal_handoff"] = None
    if phase05_handoff is not None:
        result["phase05_terminal_handoff"] = phase05_handoff
    elif state.get("phase05_terminal_handoff") is not None:
        result["phase05_terminal_handoff"] = None
    if phase06_handoff is not None:
        result["phase06_terminal_handoff"] = phase06_handoff
    elif state.get("phase06_terminal_handoff") is not None:
        result["phase06_terminal_handoff"] = None
    if phase07_handoff is not None:
        result["phase07_terminal_handoff"] = phase07_handoff
    elif state.get("phase07_terminal_handoff") is not None:
        result["phase07_terminal_handoff"] = None
    return result
