"""Bind inspected upload facts to an already approved, unstarted identity task.

The model owns semantic assignments and the user owns identity confirmation.
This controller only connects their source-bound inventory to the planned Skill;
it never chooses an inventory row, fabricates DNA, or approves a review.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any, Callable, Mapping

from agent_worker.gene_assembly_phase_contract import (
    gene_assembly_phase_contract,
    gene_assembly_phase_contract_identity,
)
from agent_worker.schema import PlannerDecision, TodoItemModel
from agent_worker.structured_json import load_json_strict
from agent_worker.uploaded_input_todo_materializer import _source_key, _todo_sources

try:  # diagnostic logging; never let it affect control flow
    from loguru import logger as _diag_logger
except Exception:  # pragma: no cover
    _diag_logger = None


def _diag(reason: str, **values: Any) -> None:
    """Emit one structured line naming the gate that rejected the upload binding.

    Diagnostic only: added to pinpoint which verification condition returns None
    for T02/T03/T09. Safe to remove once the root cause is fixed.
    """
    if _diag_logger is None:
        return
    try:
        _diag_logger.warning(
            "[uploaded_identity_handoff] gate_reject reason={} values={}",
            reason,
            json.dumps(values, ensure_ascii=False, default=str)[:600],
        )
    except Exception:  # pragma: no cover
        pass


_PHASE = "sequence-identity:multisource"


def _context(todo: Mapping[str, Any]) -> dict[str, Any]:
    value = todo.get("context")
    return dict(value) if isinstance(value, Mapping) else {}


def _field(todo: Mapping[str, Any], key: str) -> Any:
    return todo.get(key) or _context(todo).get(key)


def _is_upload_source_key(source_key: str) -> bool:
    return source_key.startswith("uploads/")


_IDENTITY_SKILL = "multi-source-sequence-search"


def is_flat_identity_todo(todo: Mapping[str, Any]) -> bool:
    """An identity Todo the model authored outside any workflow phase.

    T17 (12-02): after a scope repair the model wrote a flat plan whose
    sequence-search Todo carries no workflow/phase binding, so neither the phase
    context_bindings nor this handoff bound it to the inspected upload.
    """
    skills = set(todo.get("skills") or []) | {str(_field(todo, "stage_skill") or "")}
    return (
        not _field(todo, "workflow")
        and not _field(todo, "phase_id")
        and _field(todo, "todo_type") == "sequence_search"
        and _IDENTITY_SKILL in skills
    )


def _sole_flat_identity_todo(state: Mapping[str, Any], todo: Mapping[str, Any]) -> bool:
    """Bind a flat Todo only when it is the plan's single identity task."""
    flat = [item for item in state.get("todos") or [] if isinstance(item, Mapping) and is_flat_identity_todo(item)]
    return len(flat) == 1 and flat[0].get("id") == todo.get("id")


def inventory_designates_uploaded_sequence_target(state: Mapping[str, Any]) -> bool:
    """Deterministically detect that inspection bound an uploaded record as target.

    The narrow "assemble ... from uploaded ..." request grammar is only one way a
    user can designate an uploaded sequence; a codon-optimization request on an
    uploaded coding record is another. The durable, flash-independent signal is
    the inventory itself: a completed ``upload_inspection`` whose materialized
    ``inspect_uploaded_inputs`` output is ``semantically_classified`` and places a
    ``target_sequence`` candidate sourced from an uploaded file. This is a cheap
    routing pre-check only; the hash-bound verification in
    ``materialize_uploaded_identity_handoff`` remains the fail-closed authority.
    """
    for todo in state.get("todos") or []:
        if (
            not isinstance(todo, Mapping)
            or todo.get("status") != "done"
            or _field(todo, "todo_type") != "upload_inspection"
        ):
            continue
        for step in state.get("steps") or []:
            if str(step.get("todo_id") or "") != str(todo.get("id") or ""):
                continue
            for run in step.get("tool_runs") or []:
                if (
                    run.get("name") != "inspect_uploaded_inputs"
                    or run.get("status") != "done" or run.get("error")
                ):
                    continue
                payload = run.get("output")
                if isinstance(payload, str):
                    try:
                        payload = load_json_strict(payload)
                    except (TypeError, ValueError):
                        continue
                if not isinstance(payload, Mapping) or payload.get("status") != "ok":
                    continue
                inventory = payload.get("inventory")
                if (
                    not isinstance(inventory, Mapping)
                    or inventory.get("schema_version") != "input_inventory.v2"
                    or inventory.get("semantic_status") != "semantically_classified"
                ):
                    continue
                # A candidate only enters target_sets when its semantic_role is
                # TARGET_SEQUENCE (materialize_semantic_inventory); vector/context/
                # oligo roles never do. So an uploaded-source candidate here IS a
                # frozen "this upload is the target" designation, and a vector-only
                # upload produces none, so this cannot hijack a public-search phase.
                for target_set in inventory.get("target_sets") or []:
                    if not isinstance(target_set, Mapping):
                        continue
                    for candidate in target_set.get("candidates") or []:
                        if (
                            isinstance(candidate, Mapping)
                            and _is_upload_source_key(str(candidate.get("source_key") or ""))
                            and str(candidate.get("sequence_kind") or "") in {"dna", "protein"}
                        ):
                            return True
    return False


def uploaded_target_binding_required(state: Mapping[str, Any], todo: Mapping[str, Any]) -> bool:
    """A source declaration, not the presence of any attachment, owns this edge.

    Contradictory/stale upload declarations still require validation; never turn
    an invalid upload binding into permission for a public-provider fallback.
    """
    from agent_worker.gene_assembly_phase_contract import _uploaded_identity_input_is_bound

    context = _context(todo)
    flat = is_flat_identity_todo(todo)
    if _field(todo, "phase_id") != _PHASE and not flat:
        return False
    if (
        context.get("sequence_source_route") == "uploaded_inventory"
        and context.get("sequence_phase_role") == "uploaded_identity"
        and _uploaded_identity_input_is_bound(context)
    ):
        return False
    if flat:
        # A flat plan has no request-grammar fields; only the hash-bound
        # inventory designating an uploaded target owns this edge.
        return _sole_flat_identity_todo(state, todo) and inventory_designates_uploaded_sequence_target(state)
    if context.get("uploaded_request_raw") or context.get("sequence_source_route") == "uploaded_inventory":
        return True
    # The narrow request grammar sets uploaded_request_raw only for
    # "assemble ... from uploaded ..." phrasings. A codon-optimize-the-upload
    # request never matches it, yet inspection still froze an uploaded record as
    # the target in the hash-bound inventory. Key the edge on that durable,
    # flash-independent signal; materialize below stays the fail-closed authority.
    return inventory_designates_uploaded_sequence_target(state)


def reject_unverified_completed_handoff(state: Mapping[str, Any]) -> None:
    """Stop an invalid upload authority instead of waiting on unstarted work."""
    current = next((todo for todo in state.get("todos") or [] if todo.get("id") == state.get("current_todo")), None)
    if (
        current is not None and uploaded_target_binding_required(state, current)
        and not (state.get("clarification") or {}).get("questions")
        and any(todo.get("status") == "done" and _field(todo, "todo_type") == "upload_inspection" for todo in state.get("todos") or [])
    ):
        raise ValueError("uploaded_identity_binding_not_verified: current source, inventory, request, or workflow binding was rejected; no public fallback was executed")


def _semantic_inspection_sources(state: Mapping[str, Any], inventory: Mapping[str, Any]) -> set[str]:
    sources: set[str] = set()
    for todo in state.get("todos") or []:
        if (
            not isinstance(todo, Mapping) or todo.get("status") != "done"
            or _field(todo, "todo_type") != "upload_inspection"
            or _field(todo, "stage_skill") != "uploaded-input-inspection"
            or set(todo.get("skills") or []) != {"uploaded-input-inspection"}
        ):
            continue
        try:
            declared = _todo_sources(TodoItemModel.model_validate(todo))
        except (TypeError, ValueError):
            continue
        if not declared:
            continue
        for step in state.get("steps") or []:
            if str(step.get("todo_id") or "") != str(todo.get("id") or ""):
                continue
            for run in step.get("tool_runs") or []:
                if (
                    run.get("name") != "inspect_uploaded_inputs"
                    or run.get("status") != "done" or run.get("error")
                ):
                    continue
                payload = run.get("output")
                if isinstance(payload, str):
                    try:
                        payload = load_json_strict(payload)
                    except (TypeError, ValueError):
                        continue
                if not isinstance(payload, Mapping) or payload.get("status") != "ok":
                    continue
                materialized = payload.get("inventory")
                assignments_sha = None
                if isinstance(materialized, Mapping):
                    assignments_sha = materialized.get("semantic_assignments_sha256")
                    assignments = materialized.get("semantic_assignments")
                    if isinstance(assignments, Mapping):
                        computed_sha = "sha256:" + hashlib.sha256(json.dumps(
                            assignments, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                        ).encode("utf-8")).hexdigest()
                        if assignments_sha is not None and assignments_sha != computed_sha:
                            continue
                        assignments_sha = computed_sha
                tool_input = run.get("input")
                paths = tool_input.get("paths") if isinstance(tool_input, Mapping) else None
                if (
                    not isinstance(paths, list)
                    or not all(isinstance(path, str) and path.strip() for path in paths)
                    or {_source_key(path) for path in paths} != declared
                    or not isinstance(materialized, Mapping)
                    or materialized.get("semantic_status") != "semantically_classified"
                    or materialized.get("inventory_id") != inventory.get("inventory_id")
                    or assignments_sha != inventory.get("semantic_assignments_sha256")
                    or materialized.get("producer") != inventory.get("producer")
                ):
                    continue
                sources.update(declared)
    return sources


def materialize_uploaded_identity_handoff(
    state: Mapping[str, Any],
    upload_context: dict[str, Any] | None,
    *,
    run_id: str,
    identity_binding: Callable[..., dict[str, Any] | None],
    bind_request: Callable[..., bool],
) -> dict[str, Any] | None:
    """Return an atomic, replay-safe binding patch for one uploaded target."""

    current_id = str(state.get("current_todo") or "")
    todos = [todo for todo in state.get("todos") or [] if isinstance(todo, dict)]
    matches = [todo for todo in todos if str(todo.get("id") or "") == current_id]
    if not current_id or len(matches) != 1 or not isinstance(upload_context, dict):
        return None
    current = matches[0]
    context = _context(current)
    # When the request matches the narrow "assemble ... from uploaded ..." grammar,
    # the planner stamps uploaded_request_raw (== goal) and requested_input_sequence_kind
    # onto the todo. A codon-optimize-the-upload request never matches that grammar,
    # so those fields are absent; the durable designation lives in the hash-bound
    # inventory instead. In that case accept their ABSENCE here (bind_request derives
    # them from the inventory below), but a present-but-wrong value still trips —
    # contradictory/stale declarations stay fail-closed.
    inventory_designates = inventory_designates_uploaded_sequence_target(state)
    uploaded_request_raw = context.get("uploaded_request_raw")
    requested_input_sequence_kind = context.get("requested_input_sequence_kind")
    flat = is_flat_identity_todo(current)
    # A flat Todo has no workflow phase to check; the model may also have copied
    # the uploaded route labels from the Skill doc without the bound inventory.
    phase_gates = (
        ("phase_role_not_initial_discovery",
         context.get("sequence_phase_role") not in (None, "", "initial_discovery", "uploaded_identity")),
        ("source_route_already_set",
         context.get("sequence_source_route") not in (None, "", "public_provider", "uploaded_inventory")),
    ) if flat else (
        ("workflow_mismatch", _field(current, "workflow") != "gene-assembly-workflow"),
        ("phase_mismatch", _field(current, "phase_id") != _PHASE),
        ("phase_role_not_initial_discovery", context.get("sequence_phase_role") != "initial_discovery"),
        ("source_route_already_set", context.get("sequence_source_route") not in (None, "", "public_provider")),
    )
    _gate_checks = (
        ("binding_not_required", not uploaded_target_binding_required(state, current)),
        ("status_not_running", current.get("status") != "running"),
        *phase_gates,
        ("uploaded_request_raw_ne_goal",
         uploaded_request_raw != state.get("goal")
         if not (inventory_designates and uploaded_request_raw in (None, ""))
         else False),
        ("sequence_kind_not_dna_protein",
         requested_input_sequence_kind not in {"dna", "protein"}
         if not (inventory_designates and requested_input_sequence_kind in (None, ""))
         else False),
        *(() if flat else (
            ("run_id_mismatch", not run_id or _field(current, "workflow_run_id") != run_id),
            ("missing_workflow_instance_id", not _field(current, "workflow_instance_id")),
        )),
        ("has_result_or_review_repair", bool(current.get("result") or state.get("review_repair_request"))),
        ("has_clarification_questions", bool((state.get("clarification") or {}).get("questions"))),
        ("has_selection_or_discovery_or_approved", any(context.get(key) for key in (
            "selection_receipt", "sequence_candidate_discovery", "approved_sequence_identity",
        ))),
        ("current_todo_has_tool_runs", any(
            step.get("tool_runs") for step in state.get("steps") or []
            if str(step.get("todo_id") or "") == current_id
        )),
    )
    _tripped = [name for name, failed in _gate_checks if failed]
    if _tripped:
        _diag(
            "precondition_gate:" + ",".join(_tripped),
            sequence_phase_role=context.get("sequence_phase_role"),
            sequence_source_route=context.get("sequence_source_route"),
            uploaded_request_raw=context.get("uploaded_request_raw"),
            goal=state.get("goal"),
            requested_input_sequence_kind=context.get("requested_input_sequence_kind"),
            status=current.get("status"),
        )
        return None
    if flat:
        # Same single-task rule as below; a flat plan has no phase contract.
        if not _sole_flat_identity_todo(state, current):
            _diag("flat_identity_todo_count_not_1")
            return None
    else:
        if context.get("phase_contract_binding") != {
            **gene_assembly_phase_contract_identity(), "phase_id": _PHASE,
        }:
            _diag(
                "phase_contract_binding_mismatch",
                actual=context.get("phase_contract_binding"),
                expected_phase_id=_PHASE,
            )
            return None
        # Never reinterpret a public multi-target/candidate-set workflow as this
        # single uploaded-identity route or pick one of its independent instances.
        identities = [todo for todo in todos if _field(todo, "workflow_run_id") == run_id and _field(todo, "phase_id") == _PHASE]
        if len(identities) != 1:
            _diag("identity_todo_count_not_1", count=len(identities))
            return None
    inventory = upload_context.get("input_inventory")
    if not isinstance(inventory, Mapping):
        _diag("inventory_missing_or_not_mapping", inventory_type=type(inventory).__name__)
        return None
    sources = _semantic_inspection_sources(state, inventory)
    if not sources:
        _diag(
            "semantic_inspection_sources_empty",
            inventory_schema=inventory.get("schema_version"),
            semantic_status=inventory.get("semantic_status"),
            inventory_id=inventory.get("inventory_id"),
            assignments_sha=inventory.get("semantic_assignments_sha256"),
            producer=inventory.get("producer"),
        )
        return None
    try:
        probe = PlannerDecision(
            thought_title="Bind inspected input", thought_detail="Use verified inventory facts.",
            phase="decompose", action_type="propose_plan", workflow_name="gene-assembly-workflow",
            workflow_context=context, todos=[TodoItemModel.model_validate(current)],
            uploaded_input_handling=[{"source_key": source, "handling": "use_available_facts"} for source in sorted(sources)],
        )
        binding = identity_binding(probe, upload_context)
        bound_request = bind_request(probe, upload_context, str(state.get("goal") or ""))
        if binding is None or not bound_request:
            _diag(
                "identity_binding_or_request_failed",
                binding_is_none=(binding is None),
                bind_request_ok=bool(bound_request),
                sources=sorted(sources),
            )
            return None
    except (TypeError, ValueError) as exc:
        _diag("probe_exception", error=str(exc))
        return None
    if any(item.get("_target_context_conflict") for item in [probe.workflow_context, probe.todos[0].context]):
        _diag("target_context_conflict")
        return None
    route = gene_assembly_phase_contract(_PHASE)["command_contracts"]["sequence_identity_command_contract"]["uploaded_input_route"]
    instance = _field(current, "workflow_instance_id")
    from agent_worker.nodes.phase_state import _SEQUENCE_COHORT_GATE_CODE

    old_gate = {"status": "blocked", "code": _SEQUENCE_COHORT_GATE_CODE, "workflow_run_id": run_id}
    for todo in todos:
        if _field(todo, "workflow_run_id") == run_id and _field(todo, "workflow_instance_id") == instance:
            gate = _context(todo).get("sequence_candidate_cohort_gate")
            if gate is not None and gate != old_gate:
                return None
    patched = copy.deepcopy(todos)
    for todo in patched:
        if _field(todo, "workflow_run_id") == run_id and _field(todo, "workflow_instance_id") == instance:
            todo["context"] = _context(todo)
            todo["context"].pop("sequence_candidate_cohort_gate", None)
        if str(todo.get("id") or "") != current_id:
            continue
        todo["context"] = {
            **probe.todos[0].context, **binding,
            "sequence_phase_role": route["sequence_phase_role"],
            "sequence_resolution_mode": route["sequence_resolution_mode"],
        }
        todo["context"].pop("sequence_candidate_cohort_gate", None)
        relative_path = binding["input_inventory_path"].removeprefix("/home/user/bucket/")
        for field in ("required_artifacts", "allowed_artifacts"):
            paths = list(todo.get(field) or [])
            if relative_path not in paths:
                paths.append(relative_path)
            todo[field] = paths
            todo["context"][field] = list(paths)
    return {
        "todos": patched, "current_todo": current_id,
        "automatic_phase_continuation": True,
        "steps": [*list(state.get("steps") or []), {
            "thought_title": "Bind inspected upload to sequence identity",
            "thought_detail": "Use the verified input inventory for the already approved sequence task. Sequence confirmation is still required.",
            "status": "done", "result_summary": "The inspected upload is bound to the existing identity workflow.",
            "todo_id": current_id, "tool_runs": [], "search_links": None,
        }],
    }
