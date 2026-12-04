"""Deterministic continuation checks for the phased lab-automation workflow.

The planner deliberately materializes only one automation phase at a time so
that later phases cannot bypass artifact, receipt, or capability gates.  This
module identifies the narrow case in which the graph must return to the
planner after an approved phase instead of treating the whole Run as complete.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from agent_worker.review_decision import review_decision_is_approved
from agent_worker.workspace_artifacts import load_automation_workflow_manifest


_ACTIVE_STATUSES = {"planned", "pending", "running"}
_FAILED_STATUSES = {"failed", "cancelled"}


@dataclass(frozen=True)
class LabAutomationTransition:
    """One approved, direct transition within an existing automation chain."""

    source_todo_id: str
    workflow_instance_id: str | None
    current_skill: str
    next_skill: str
    target_output_skill: str
    current_phase_index: int
    next_phase_index: int
    target_phase_index: int
    review_type: str
    automation_device: str | None = None
    gene_assembly_workflow_scope: str | None = None
    workflow_part_index: int | None = None
    workflow_part_total: int | None = None
    workflow_part_label: str | None = None
    source_gene_order_todo_id: str | None = None
    source_gene_workflow_instance_id: str | None = None


@dataclass(frozen=True)
class GeneAssemblyAutomationEntry:
    """One approved full-scope gene order entering the automation chain."""

    source_todo_id: str
    source_workflow_instance_id: str
    design_handoff_path: str | None
    design_handoff_sha256: str | None
    target_stage_skill: str
    target_output_skill: str
    automation_device: str
    workflow_scope: str
    workflow_part_index: int | None = None
    workflow_part_total: int | None = None
    workflow_part_label: str | None = None
    design_handoff_binding_blockers: tuple[str, ...] = ()


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)


def _workspace_relative_path(value: Any) -> str:
    path = str(value or "").strip().replace("\\", "/")
    for prefix in ("/home/user/bucket/", "home/user/bucket/"):
        if path.startswith(prefix):
            return path[len(prefix) :]
    return path.lstrip("./")


def _approved_order_design_handoff(
    source_todo: Mapping[str, Any],
    *,
    workflow_instance_id: str,
    review_run: Mapping[str, Any] | None = None,
) -> tuple[str, str] | None:
    context = _todo_context(source_todo)
    refs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for field in ("produced_artifacts", "artifact_lineage"):
        values = context.get(field)
        if not isinstance(values, list):
            continue
        for raw in values:
            if not isinstance(raw, Mapping):
                continue
            path = _workspace_relative_path(raw.get("path"))
            digest = (
                str(raw.get("sha256") or "")
                .strip()
                .lower()
                .removeprefix("sha256:")
            )
            producer_instance = str(
                raw.get("producer_workflow_instance_id")
                or raw.get("workflow_instance_id")
                or ""
            ).strip()
            role = str(raw.get("role") or "").strip().lower()
            if (
                path.rsplit("/", 1)[-1].lower() == "design_handoff.json"
                and role == "design_handoff"
                and _SHA256_RE.fullmatch(digest)
                and producer_instance == workflow_instance_id
            ):
                key = (path, digest)
                if key not in seen:
                    seen.add(key)
                    refs.append(key)

    # A retry can legitimately leave several successful generator outputs in
    # the runtime evidence snapshot. The approved review card is the authority
    # for which exact output was shown to the user; select only its path+hash
    # pair instead of depending on set/list order across earlier attempts.
    review_refs = set(_design_handoff_refs((review_run or {}).get("input")))
    bound = [ref for ref in refs if ref in review_refs]
    if len(bound) == 1:
        return bound[0]
    return refs[0] if len(refs) == 1 and not review_refs else None


def _design_handoff_refs(value: Any, *, depth: int = 0) -> list[tuple[str, str]]:
    """Extract normalized design-handoff identities from a review payload."""

    if depth > 7:
        return []
    if isinstance(value, str):
        text = value.strip()
        if text[:1] in {"{", "["}:
            try:
                return _design_handoff_refs(json.loads(text), depth=depth + 1)
            except (TypeError, ValueError):
                return []
        return []
    refs: list[tuple[str, str]] = []
    if isinstance(value, Mapping):
        path = _workspace_relative_path(
            value.get("path")
            or value.get("artifact_path")
            or value.get("file_path")
        )
        digest = (
            str(
                value.get("sha256")
                or value.get("artifact_sha256")
                or ""
            )
            .strip()
            .lower()
            .removeprefix("sha256:")
        )
        if (
            path.rsplit("/", 1)[-1].lower() == "design_handoff.json"
            and _SHA256_RE.fullmatch(digest)
        ):
            refs.append((path, digest))
        for child in value.values():
            refs.extend(_design_handoff_refs(child, depth=depth + 1))
    elif isinstance(value, (list, tuple)):
        for child in value:
            refs.extend(_design_handoff_refs(child, depth=depth + 1))
    return list(dict.fromkeys(refs))


def _manifest_workflow_name(manifest: Mapping[str, Any]) -> str:
    return str(manifest.get("workflow") or "").strip()


def _manifest_phases(
    manifest: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    manifest = manifest or load_automation_workflow_manifest()
    raw = manifest.get("phases") if isinstance(manifest, dict) else None
    phases = [dict(item) for item in raw or [] if isinstance(item, dict)]
    if not phases:
        return []
    required = {"id", "skill", "review_type"}
    if any(not required.issubset(phase) for phase in phases):
        return []
    ids = [str(phase.get("id") or "").strip() for phase in phases]
    skills = [str(phase.get("skill") or "").strip() for phase in phases]
    reviews = [str(phase.get("review_type") or "").strip() for phase in phases]
    if (
        any(not value for value in (*ids, *skills, *reviews))
        or len(set(ids)) != len(ids)
        or len(set(skills)) != len(skills)
    ):
        return []
    for phase in phases:
        canonical = str(phase["review_type"]).strip()
        raw_accepted = phase.get("accepted_review_types", [canonical])
        if not isinstance(raw_accepted, list) or not all(
            isinstance(value, str) and value.strip() for value in raw_accepted
        ):
            return []
        accepted = tuple(dict.fromkeys(value.strip() for value in raw_accepted))
        if canonical not in accepted:
            return []
        phase["accepted_review_types"] = accepted
    return phases


def _manifest_transitions(
    manifest: Mapping[str, Any],
    phases: list[dict[str, Any]],
) -> dict[str, str] | None:
    raw = manifest.get("transitions")
    if not isinstance(raw, list):
        return None
    phase_ids = {str(phase["id"]) for phase in phases}
    transitions: dict[str, str] = {}
    for item in raw:
        if not isinstance(item, Mapping):
            return None
        source = str(item.get("from_phase_id") or "").strip()
        target = str(item.get("to_phase_id") or "").strip()
        if (
            not source
            or not target
            or source == target
            or source not in phase_ids
            or target not in phase_ids
            or source in transitions
        ):
            return None
        transitions[source] = target
    return transitions


def _gene_assembly_entry_policy(
    manifest: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Load the product handoff policy from the workflow skill contract."""

    manifest = manifest or load_automation_workflow_manifest()
    automation_workflow = _manifest_workflow_name(manifest)
    if not automation_workflow:
        return None
    raw = manifest.get("gene_assembly_entry") if isinstance(manifest, dict) else None
    if not isinstance(raw, Mapping):
        return None
    policy = dict(raw)
    required_strings = {
        "source_workflow",
        "source_phase_id",
        "source_review_type",
        "required_workflow_scope",
        "required_assembly_mode",
        "automatic_entry_flag",
        "target_stage_skill",
        "target_output_skill",
        "automation_device",
    }
    if any(not str(policy.get(key) or "").strip() for key in required_strings):
        return None
    source_skills = policy.get("source_stage_skills")
    if not isinstance(source_skills, list) or not all(
        isinstance(value, str) and value.strip() for value in source_skills
    ):
        return None
    canonical_review = str(policy["source_review_type"]).strip()
    raw_accepted_reviews = policy.get(
        "accepted_source_review_types", [canonical_review]
    )
    if not isinstance(raw_accepted_reviews, list) or not all(
        isinstance(value, str) and value.strip() for value in raw_accepted_reviews
    ):
        return None
    accepted_reviews = tuple(
        dict.fromkeys(value.strip() for value in raw_accepted_reviews)
    )
    if canonical_review not in accepted_reviews:
        return None
    phases = _manifest_phases(manifest)
    phase_skills = {str(phase.get("skill") or "") for phase in phases}
    if {
        str(policy["target_stage_skill"]),
        str(policy["target_output_skill"]),
    } - phase_skills:
        return None
    policy["source_stage_skills"] = [value.strip() for value in source_skills]
    policy["accepted_source_review_types"] = accepted_reviews
    policy["automation_workflow"] = automation_workflow
    for key in ("workflow_part_index", "workflow_part_total"):
        value = policy.get(key)
        if value is None:
            continue
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return None
        if parsed < 1:
            return None
        policy[key] = parsed
    if (
        policy.get("workflow_part_index") is not None
        and policy.get("workflow_part_total") is not None
        and policy["workflow_part_index"] > policy["workflow_part_total"]
    ):
        return None
    return policy


def _todo_context(todo: Mapping[str, Any]) -> Mapping[str, Any]:
    context = todo.get("context")
    return context if isinstance(context, Mapping) else {}


def _todo_value(todo: Mapping[str, Any], key: str) -> Any:
    value = todo.get(key)
    if value not in (None, ""):
        return value
    return _todo_context(todo).get(key)


def pending_gene_assembly_automation_entry(
    state: Mapping[str, Any] | None,
) -> GeneAssemblyAutomationEntry | None:
    """Return the single lawful full-scope order-to-automation transition.

    This check intentionally carries no artifact authority. The planner still
    rebuilds the authenticated workspace inventory and materializes the
    declared entry phase through its normal entry gate.
    """

    if not isinstance(state, Mapping):
        return None
    manifest = load_automation_workflow_manifest()
    policy = _gene_assembly_entry_policy(manifest)
    if policy is None:
        return None
    expected_reviews = {
        skill: tuple(policy["accepted_source_review_types"])
        for skill in policy["source_stage_skills"]
    }
    # Batch sessions can contain several independently approved gene orders.
    # Walk newest to oldest and return the first eligible order that has not
    # already materialized its own automation chain.
    for source_todo, _, review_run in _approved_review_todos(
        state,
        expected_reviews=expected_reviews,
    ):
        context = _todo_context(source_todo)
        if str(_todo_value(source_todo, "workflow") or "") != str(
            policy["source_workflow"]
        ):
            continue
        if str(source_todo.get("status") or "").lower() != "done":
            continue
        if str(_todo_value(source_todo, "phase_status") or "done").lower() != "done":
            continue
        if str(_todo_value(source_todo, "phase_id") or "") != str(
            policy["source_phase_id"]
        ):
            continue
        if str(context.get("workflow_scope") or "") != str(
            policy["required_workflow_scope"]
        ):
            continue
        if str(context.get("assembly_mode") or "") != str(
            policy["required_assembly_mode"]
        ):
            continue
        if context.get(str(policy["automatic_entry_flag"])) is not True:
            continue
        if str(context.get("target_output_skill") or "") != str(
            policy["target_output_skill"]
        ):
            continue

        source_todo_id = str(source_todo.get("id") or "").strip()
        source_instance = str(
            _todo_value(source_todo, "workflow_instance_id") or ""
        ).strip()
        if not source_todo_id or not source_instance:
            continue

        already_materialized = any(
            isinstance(raw_todo, Mapping)
            and str(_todo_value(raw_todo, "workflow") or "")
            == str(policy["automation_workflow"])
            and str(
                _todo_context(raw_todo).get("source_gene_order_todo_id") or ""
            )
            == source_todo_id
            and str(
                _todo_context(raw_todo).get(
                    "source_gene_workflow_instance_id"
                )
                or ""
            )
            == source_instance
            for raw_todo in state.get("todos") or []
        )
        if already_materialized:
            continue

        design_handoff = _approved_order_design_handoff(
            source_todo,
            workflow_instance_id=source_instance,
            review_run=review_run,
        )
        if design_handoff is None:
            design_handoff_path = None
            design_handoff_sha256 = None
            binding_blockers = (
                "approved_order_design_handoff_binding_missing",
            )
        else:
            design_handoff_path, design_handoff_sha256 = design_handoff
            binding_blockers = ()

        return GeneAssemblyAutomationEntry(
            source_todo_id=source_todo_id,
            source_workflow_instance_id=source_instance,
            design_handoff_path=design_handoff_path,
            design_handoff_sha256=design_handoff_sha256,
            target_stage_skill=str(policy["target_stage_skill"]),
            target_output_skill=str(policy["target_output_skill"]),
            automation_device=str(policy["automation_device"]),
            workflow_scope=str(policy["required_workflow_scope"]),
            workflow_part_index=policy.get("workflow_part_index"),
            workflow_part_total=policy.get("workflow_part_total"),
            workflow_part_label=(
                str(policy.get("workflow_part_label") or "").strip() or None
            ),
            design_handoff_binding_blockers=binding_blockers,
        )
    return None


def _approved_review_todos(
    state: Mapping[str, Any],
    *,
    expected_reviews: Mapping[str, tuple[str, ...]],
) -> Iterable[tuple[Mapping[str, Any], str, Mapping[str, Any]]]:
    """Yield newest approved review-bound Todos, at most once per Todo."""

    todos = {
        str(todo.get("id") or ""): todo
        for todo in state.get("todos") or []
        if isinstance(todo, Mapping) and str(todo.get("id") or "")
    }
    yielded_todos: set[str] = set()
    for step in reversed(list(state.get("steps") or [])):
        if not isinstance(step, Mapping):
            continue
        todo_id = str(step.get("todo_id") or "")
        todo = todos.get(todo_id)
        if todo is None or todo_id in yielded_todos:
            continue
        for run in reversed(list(step.get("tool_runs") or [])):
            if not isinstance(run, Mapping):
                continue
            review_input = run.get("input")
            review_input = (
                review_input if isinstance(review_input, Mapping) else {}
            )
            if (
                run.get("name") != "request_expert_review"
                or run.get("status") != "done"
                or not review_decision_is_approved(
                    run.get("output"),
                    review_card=review_input,
                )
            ):
                continue
            actual_review = str(review_input.get("review_type") or "").strip()
            skill = str(_todo_value(todo, "stage_skill") or "").strip()
            accepted_reviews = expected_reviews.get(skill, ())
            if actual_review and actual_review in accepted_reviews:
                yielded_todos.add(todo_id)
                yield todo, actual_review, run
                break


def _latest_approved_review_todo(
    state: Mapping[str, Any],
    *,
    expected_reviews: Mapping[str, tuple[str, ...]],
) -> tuple[Mapping[str, Any], str] | None:
    for todo, review_type, _ in _approved_review_todos(
        state,
        expected_reviews=expected_reviews,
    ):
        return todo, review_type
    return None


def pending_lab_automation_transition(
    state: Mapping[str, Any] | None,
) -> LabAutomationTransition | None:
    """Return the next approved phase transition, or ``None`` when ambiguous.

    This is a routing decision only.  Artifact inventory, immutable review
    receipts, capability flags, and strict stage inputs are still validated by
    the authoritative planner materialization path before the next Todo can
    execute.
    """

    if not isinstance(state, Mapping):
        return None
    manifest = load_automation_workflow_manifest()
    workflow_name = _manifest_workflow_name(manifest)
    phases = _manifest_phases(manifest)
    transitions = _manifest_transitions(manifest, phases)
    if not workflow_name or not phases or transitions is None:
        return None

    phase_by_skill = {str(phase["skill"]): phase for phase in phases}
    phase_by_id = {str(phase["id"]): phase for phase in phases}
    index_by_id = {
        str(phase["id"]): index + 1 for index, phase in enumerate(phases)
    }
    review_by_skill = {
        str(phase["skill"]): tuple(phase["accepted_review_types"])
        for phase in phases
    }
    reviewed = _latest_approved_review_todo(
        state,
        expected_reviews=review_by_skill,
    )
    if reviewed is None:
        return None
    source_todo, review_type = reviewed

    if str(_todo_value(source_todo, "workflow") or "") != workflow_name:
        return None
    if str(source_todo.get("status") or "").lower() != "done":
        return None
    if str(_todo_value(source_todo, "phase_status") or "done").lower() != "done":
        return None

    current_skill = str(_todo_value(source_todo, "stage_skill") or "").strip()
    target_skill = str(
        _todo_context(source_todo).get("target_output_skill") or ""
    ).strip()
    current_phase = phase_by_skill.get(current_skill)
    target_phase = phase_by_skill.get(target_skill)
    if current_phase is None or target_phase is None:
        return None
    current_phase_id = str(current_phase["id"])
    next_phase_id = transitions.get(current_phase_id)
    next_phase = phase_by_id.get(next_phase_id or "")
    current_index = index_by_id.get(current_phase_id)
    target_index = index_by_id.get(str(target_phase["id"]))
    next_index = index_by_id.get(next_phase_id or "")
    try:
        declared_index = int(_todo_value(source_todo, "phase_index") or 0)
    except (TypeError, ValueError):
        return None
    if (
        current_index is None
        or next_phase is None
        or next_index is None
        or target_index is None
        or declared_index != current_index
        or next_index <= current_index
        or target_index < next_index
    ):
        return None

    workflow_instance = str(
        _todo_value(source_todo, "workflow_instance_id") or ""
    ).strip() or None
    source_todo_id = str(source_todo.get("id") or "").strip()
    for raw_todo in state.get("todos") or []:
        if not isinstance(raw_todo, Mapping):
            continue
        if str(_todo_value(raw_todo, "workflow") or "") != workflow_name:
            continue
        other_instance = str(
            _todo_value(raw_todo, "workflow_instance_id") or ""
        ).strip() or None
        if other_instance != workflow_instance:
            # A server-created failed continuation attempt records its source
            # chain explicitly even when provenance isolation gives it a fresh
            # instance.  Do not spin forever trying the same missing boundary.
            context = _todo_context(raw_todo)
            try:
                attempted_index = int(
                    context.get("continuation_expected_phase_index") or 0
                )
            except (TypeError, ValueError):
                attempted_index = 0
            if (
                context.get("controller_continuation") is True
                and str(context.get("continuation_source_todo_id") or "")
                == source_todo_id
                and attempted_index == next_index
            ):
                return None
            continue
        status = str(raw_todo.get("status") or "").lower()
        try:
            phase_index = int(_todo_value(raw_todo, "phase_index") or 0)
        except (TypeError, ValueError):
            phase_index = 0
        if status in _ACTIVE_STATUSES:
            return None
        if status in _FAILED_STATUSES:
            return None
        if phase_index == next_index:
            return None

    context = _todo_context(source_todo)
    device = str(
        context.get("automation_device") or context.get("requested_device") or ""
    ).strip() or None
    try:
        workflow_part_index = int(context.get("workflow_part_index") or 0) or None
        workflow_part_total = int(context.get("workflow_part_total") or 0) or None
    except (TypeError, ValueError):
        workflow_part_index = None
        workflow_part_total = None
    return LabAutomationTransition(
        source_todo_id=source_todo_id,
        workflow_instance_id=workflow_instance,
        current_skill=current_skill,
        next_skill=str(next_phase["skill"]),
        target_output_skill=target_skill,
        current_phase_index=current_index,
        next_phase_index=next_index,
        target_phase_index=target_index,
        review_type=review_type,
        automation_device=device,
        gene_assembly_workflow_scope=str(
            context.get("gene_assembly_workflow_scope") or ""
        ).strip()
        or None,
        workflow_part_index=workflow_part_index,
        workflow_part_total=workflow_part_total,
        workflow_part_label=str(context.get("workflow_part_label") or "").strip()
        or None,
        source_gene_order_todo_id=str(
            context.get("source_gene_order_todo_id") or ""
        ).strip()
        or None,
        source_gene_workflow_instance_id=str(
            context.get("source_gene_workflow_instance_id") or ""
        ).strip()
        or None,
    )


__all__ = [
    "GeneAssemblyAutomationEntry",
    "LabAutomationTransition",
    "pending_gene_assembly_automation_entry",
    "pending_lab_automation_transition",
]
