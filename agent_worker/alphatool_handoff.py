"""Exact approval/provenance lookup for the terminal AlphaTool build.

The supported workflow ends when the reviewed offline bundle is approved.
Legacy checkpoints that still contain the removed self-load Todo are handled
separately by :mod:`agent_worker.legacy_self_load_handoff`; this module does
not author or execute a post-build phase.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Mapping

from agent_worker.review_decision import (
    legacy_review_decision_is_approved,
    review_decision_is_approved,
)
from agent_worker.workspace_artifacts import load_automation_workflow_manifest


_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


@dataclass(frozen=True)
class AutomationTerminalEndpoint:
    """Skill-declared reviewed-artifact endpoint for one automation workflow."""

    workflow: str
    phase_id: str
    stage_skill: str
    accepted_review_types: tuple[str, ...]
    required_artifact_role: str


@dataclass(frozen=True)
class ApprovedAlphaToolBuild:
    """One exact terminal build approved by a recorded human review."""

    source_todo_id: str
    workflow_instance_id: str
    offline_bundle_artifact: dict[str, Any]
    handoff_artifacts: list[dict[str, Any]]
    review_tool_call_id: str


def load_automation_terminal_endpoint() -> AutomationTerminalEndpoint | None:
    """Validate and return the terminal endpoint declared by the workflow Skill."""

    manifest = load_automation_workflow_manifest()
    if not isinstance(manifest, Mapping):
        return None
    workflow = str(manifest.get("workflow") or "").strip()
    endpoint = manifest.get("terminal_endpoint")
    phases = manifest.get("phases")
    if (
        not workflow
        or not isinstance(endpoint, Mapping)
        or endpoint.get("approval_required") is not True
        or not isinstance(phases, list)
    ):
        return None
    phase_id = str(endpoint.get("phase_id") or "").strip()
    required_role = str(endpoint.get("required_artifact_role") or "").strip().lower()
    matching = [
        phase
        for phase in phases
        if isinstance(phase, Mapping)
        and str(phase.get("id") or "").strip() == phase_id
    ]
    if not phase_id or not required_role or len(matching) != 1:
        return None
    phase = matching[0]
    stage_skill = str(phase.get("skill") or "").strip()
    canonical_review = str(phase.get("review_type") or "").strip()
    raw_reviews = phase.get("accepted_review_types", [canonical_review])
    if (
        not stage_skill
        or not canonical_review
        or not isinstance(raw_reviews, list)
        or not all(isinstance(value, str) and value.strip() for value in raw_reviews)
    ):
        return None
    accepted_reviews = tuple(dict.fromkeys(value.strip() for value in raw_reviews))
    if canonical_review not in accepted_reviews:
        return None
    return AutomationTerminalEndpoint(
        workflow=workflow,
        phase_id=phase_id,
        stage_skill=stage_skill,
        accepted_review_types=accepted_reviews,
        required_artifact_role=required_role,
    )


def _context(todo: Mapping[str, Any]) -> Mapping[str, Any]:
    value = todo.get("context")
    return value if isinstance(value, Mapping) else {}


def _value(todo: Mapping[str, Any], key: str) -> Any:
    value = todo.get(key)
    if value not in (None, ""):
        return value
    return _context(todo).get(key)


def _safe_path(value: Any) -> str:
    path = str(value or "").strip().replace("\\", "/")
    if not path or "\x00" in path or ".." in path.split("/"):
        return ""
    return path


def _artifact_ref(
    value: Any,
    *,
    expected_instance: str | None = None,
    required_role: str | None = None,
) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    path = _safe_path(
        value.get("path")
        or value.get("artifact_path")
        or value.get("file_path")
    )
    sha256 = str(
        value.get("sha256") or value.get("artifact_sha256") or ""
    ).strip().lower()
    role = str(value.get("role") or "").strip().lower()
    producer = str(
        value.get("producer_workflow_instance_id")
        or value.get("workflow_instance_id")
        or ""
    ).strip()
    if (
        not path
        or not _SHA256_RE.fullmatch(sha256)
        or not role
        or (required_role is not None and role != required_role)
        or (expected_instance is not None and producer != expected_instance)
    ):
        return None

    ref: dict[str, Any] = {
        "path": path,
        "sha256": sha256,
        "role": role,
    }
    if producer:
        ref["producer_workflow_instance_id"] = producer
    size_bytes = value.get("size_bytes")
    if isinstance(size_bytes, int) and size_bytes >= 0:
        ref["size_bytes"] = size_bytes
    return ref


def _runtime_artifacts(
    todo: Mapping[str, Any],
    *,
    workflow_instance_id: str,
) -> list[dict[str, Any]]:
    """Return unique runtime-verified refs persisted on the approved Todo."""

    candidates: list[Any] = []
    todo_context = _context(todo)
    for key in ("produced_artifacts", "artifact_lineage"):
        value = todo_context.get(key)
        if isinstance(value, list):
            candidates.extend(value)

    unique: dict[tuple[str, str, str], dict[str, Any]] = {}
    for candidate in candidates:
        ref = _artifact_ref(candidate, expected_instance=workflow_instance_id)
        if ref is None:
            continue
        key = (ref["path"], ref["sha256"], ref["role"])
        unique[key] = ref
    return list(unique.values())


def _review_artifact_identities(value: Any) -> set[tuple[str, str]]:
    """Collect exact path/hash pairs that the approved review payload names."""

    found: set[tuple[str, str]] = set()

    def visit(item: Any) -> None:
        if isinstance(item, Mapping):
            path = _safe_path(
                item.get("path")
                or item.get("artifact_path")
                or item.get("file_path")
            )
            sha256 = str(
                item.get("sha256") or item.get("artifact_sha256") or ""
            ).strip().lower()
            if path and _SHA256_RE.fullmatch(sha256):
                found.add((path, sha256))
            for nested in item.values():
                visit(nested)
        elif isinstance(item, (list, tuple)):
            for nested in item:
                visit(nested)

    visit(value)
    return found


def _approved_build_from_step(
    todo: Mapping[str, Any],
    run: Mapping[str, Any],
    endpoint: AutomationTerminalEndpoint,
) -> ApprovedAlphaToolBuild | None:
    context = _context(todo)
    if (
        str(todo.get("status") or "").lower() != "done"
        or str(_value(todo, "workflow") or "") != endpoint.workflow
        or str(_value(todo, "stage_skill") or "") != endpoint.stage_skill
        or str(context.get("target_output_skill") or "") != endpoint.stage_skill
    ):
        return None

    workflow_instance_id = str(
        _value(todo, "workflow_instance_id") or ""
    ).strip()
    source_todo_id = str(todo.get("id") or "").strip()
    if not workflow_instance_id or not source_todo_id:
        return None

    artifacts = _runtime_artifacts(
        todo,
        workflow_instance_id=workflow_instance_id,
    )
    offline_candidates = [
        artifact
        for artifact in artifacts
        if artifact.get("role") == endpoint.required_artifact_role
    ]
    if len(offline_candidates) > 1:
        reviewed = _review_artifact_identities(run.get("input"))
        offline_candidates = [
            artifact
            for artifact in offline_candidates
            if (artifact["path"], artifact["sha256"]) in reviewed
        ]
    if len(offline_candidates) != 1:
        return None

    return ApprovedAlphaToolBuild(
        source_todo_id=source_todo_id,
        workflow_instance_id=workflow_instance_id,
        offline_bundle_artifact=dict(offline_candidates[0]),
        handoff_artifacts=[dict(artifact) for artifact in artifacts],
        review_tool_call_id=str(run.get("id") or "").strip(),
    )


def latest_approved_alphatool_build(
    state: Mapping[str, Any],
    *,
    source_todo_id: str | None = None,
    workflow_instance_id: str | None = None,
    allow_legacy_review_decision: bool = False,
) -> ApprovedAlphaToolBuild | None:
    """Select the newest exact terminal Todo with an approved review record.

    ``allow_legacy_review_decision`` is reserved for the strict, read-only
    legacy self-load adapter. Fresh workflow and terminal callers must retain
    the default exact-card authorization path.
    """

    endpoint = load_automation_terminal_endpoint()
    if endpoint is None:
        return None
    todos = {
        str(todo.get("id") or ""): todo
        for todo in state.get("todos") or []
        if isinstance(todo, Mapping) and str(todo.get("id") or "")
    }
    for step in reversed(list(state.get("steps") or [])):
        if not isinstance(step, Mapping):
            continue
        todo_id = str(step.get("todo_id") or "").strip()
        if source_todo_id and todo_id != source_todo_id:
            continue
        todo = todos.get(todo_id)
        if todo is None:
            continue
        for run in reversed(list(step.get("tool_runs") or [])):
            if not isinstance(run, Mapping):
                continue
            review_input = run.get("input")
            review_input = review_input if isinstance(review_input, Mapping) else {}
            approved = (
                legacy_review_decision_is_approved(run.get("output"))
                if allow_legacy_review_decision
                else review_decision_is_approved(
                    run.get("output"),
                    review_card=review_input,
                )
            )
            if (
                run.get("name") != "request_expert_review"
                or run.get("status") != "done"
                or str(review_input.get("review_type") or "")
                not in endpoint.accepted_review_types
                or not approved
            ):
                continue
            build = _approved_build_from_step(todo, run, endpoint)
            if build is None:
                continue
            if (
                workflow_instance_id
                and build.workflow_instance_id != workflow_instance_id
            ):
                continue
            return build
    return None


__all__ = [
    "ApprovedAlphaToolBuild",
    "AutomationTerminalEndpoint",
    "latest_approved_alphatool_build",
    "load_automation_terminal_endpoint",
]
