"""Server-derived strict automation context for ordinary browser runs.

The isolated code-design API contracts predate the browser workflow.  This
module bridges them without trusting planner prose: it projects only current
object hashes and database-verified review references into the same execution
context consumed by the strict tool guard.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Iterable

from contracts.code_design import (
    CodeDesignArtifactRef,
    RunCodeDesignMetadata,
    StageInputManifest,
)
from contracts.enums import (
    CodeDesignArtifactRole,
    CodeDesignContextPolicy,
    CodeDesignRunKind,
    CodeDesignStage,
)
from infra.lab_automation_capability import (
    LabAutomationCapabilityError,
    load_code_design_stage_contract,
    load_code_design_stage_contract_for_skill,
)

from agent_worker.code_design_context import build_code_design_execution_context
from agent_worker.workspace_artifacts import (
    normalize_workspace_relative_path,
    read_workspace_file_content,
)


class TrustedAutomationContextError(ValueError):
    """The current session cannot prove one exact strict-stage input set."""


def strict_stage_binding_from_todos(
    todos: Iterable[dict[str, Any]],
) -> tuple[str, str | None] | None:
    """Return one unambiguous strict stage and its exact entry artifact.

    A session may retain historical workflow instances.  A bare skill name is
    therefore not sufficient authority for selecting a reviewed bundle.  The
    active Todo's entry artifact is carried into the trusted-context builder so
    every downstream lookup remains scoped to that workflow instance.
    """

    matches: list[tuple[str, str | None]] = []
    for todo in todos:
        if not isinstance(todo, dict) or todo.get("status") not in {
            "pending",
            "running",
            "planned",
        }:
            continue
        context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
        values = [todo.get("stage_skill"), context.get("stage_skill")]
        values.extend(todo.get("skills") or [])
        todo_skills: list[str] = []
        for value in values:
            name = str(value or "").strip()
            if not name or name in todo_skills:
                continue
            try:
                declared = load_code_design_stage_contract_for_skill(name)
            except LabAutomationCapabilityError:
                continue
            todo_skills.append(str(declared["skill_name"]))
        if len(todo_skills) != 1:
            continue
        raw_entry = todo.get("entry_artifact") or context.get("entry_artifact")
        entry_artifact = normalize_workspace_relative_path(raw_entry)
        binding = (todo_skills[0], entry_artifact)
        if binding not in matches:
            matches.append(binding)
    return matches[0] if len(matches) == 1 else None


def strict_stage_skill_from_todos(todos: Iterable[dict[str, Any]]) -> str | None:
    """Return the one pending/running strict automation stage, if present."""

    binding = strict_stage_binding_from_todos(todos)
    return binding[0] if binding is not None else None


def _items(
    inventory: list[dict[str, Any]],
    artifact_type: str,
) -> list[dict[str, Any]]:
    return [item for item in inventory if item.get("type") == artifact_type]


def _one(
    inventory: list[dict[str, Any]],
    artifact_type: str,
    *,
    verified: bool = False,
) -> dict[str, Any]:
    matches = _items(inventory, artifact_type)
    if verified:
        matches = [
            item for item in matches if item.get("provenance_verified") is True
        ]
    if len(matches) != 1:
        qualifier = " verified" if verified else ""
        raise TrustedAutomationContextError(
            f"strict automation requires exactly one{qualifier} "
            f"{artifact_type}; found {len(matches)}"
        )
    return matches[0]


def _current_ref(
    item: dict[str, Any],
    *,
    role: CodeDesignArtifactRole,
    stage: CodeDesignStage,
    metadata: dict[str, Any] | None = None,
) -> CodeDesignArtifactRef:
    relative_path = normalize_workspace_relative_path(item.get("path"))
    sha256 = str(item.get("sha256") or "")
    size_bytes = item.get("size_bytes")
    if (
        not relative_path
        or not sha256.startswith("sha256:")
        or len(sha256) != 71
        or not isinstance(size_bytes, int)
    ):
        raise TrustedAutomationContextError(
            f"artifact role={role.value} lacks a current path, SHA-256, or size"
        )
    return CodeDesignArtifactRef(
        path=f"/home/user/bucket/{relative_path}",
        role=role,
        stage=stage,
        source=str(item.get("source") or "session_workspace"),
        sha256=sha256,
        size_bytes=size_bytes,
        metadata={
            **dict(item.get("metadata") or {}),
            **dict(metadata or {}),
        },
    )


def _persisted_ref(item: dict[str, Any]) -> CodeDesignArtifactRef:
    try:
        ref = CodeDesignArtifactRef.model_validate(item["code_design_artifact_ref"])
    except Exception as exc:
        raise TrustedAutomationContextError(
            "review provenance is missing its persisted artifact reference"
        ) from exc
    relative_path = normalize_workspace_relative_path(ref.path)
    if (
        not relative_path
        or item.get("sha256") != ref.sha256
        or item.get("size_bytes") != ref.size_bytes
    ):
        raise TrustedAutomationContextError(
            "persisted review reference no longer matches the current object bytes"
        )
    return ref


async def _load_json(
    *,
    user_id: str,
    session_id: str,
    path: str,
) -> dict[str, Any]:
    text = await asyncio.to_thread(
        read_workspace_file_content,
        user_id,
        session_id,
        path,
    )
    try:
        payload = json.loads(text or "")
    except (TypeError, ValueError) as exc:
        raise TrustedAutomationContextError(f"invalid JSON artifact: {path}") from exc
    if not isinstance(payload, dict):
        raise TrustedAutomationContextError(f"JSON artifact must be an object: {path}")
    return payload


def _find_current_item_for_ref(
    inventory: list[dict[str, Any]],
    ref: CodeDesignArtifactRef,
) -> dict[str, Any]:
    relative_path = normalize_workspace_relative_path(ref.path)
    matches = [
        item
        for item in inventory
        if normalize_workspace_relative_path(item.get("path")) == relative_path
        and item.get("sha256") == ref.sha256
        and item.get("size_bytes") == ref.size_bytes
    ]
    if len(matches) != 1:
        raise TrustedAutomationContextError(
            f"review input role={ref.role.value} does not match one current object"
        )
    return matches[0]


def _review_input_ref(
    bundle_item: dict[str, Any],
    inventory: list[dict[str, Any]],
    role: CodeDesignArtifactRole,
) -> CodeDesignArtifactRef:
    refs = []
    for payload in bundle_item.get("review_input_artifacts") or []:
        try:
            ref = CodeDesignArtifactRef.model_validate(payload)
        except Exception:
            continue
        if ref.role == role:
            refs.append(ref)
    if len(refs) != 1:
        raise TrustedAutomationContextError(
            f"persisted reviewer input requires exactly one role={role.value}"
        )
    _find_current_item_for_ref(inventory, refs[0])
    return refs[0]


def _confirmed_input_ref(
    inventory: list[dict[str, Any]],
    *,
    artifact_type: str,
    role: CodeDesignArtifactRole,
    stage: CodeDesignStage,
    workflow_id: str,
    workflow_type: str | None = None,
) -> CodeDesignArtifactRef:
    if workflow_type is None:
        try:
            workflow_type = str(
                load_code_design_stage_contract(stage)["workflow_type"]
            )
        except LabAutomationCapabilityError as exc:
            raise TrustedAutomationContextError(
                f"strict stage contract is unavailable for {stage.value}"
            ) from exc
    matches: list[tuple[dict[str, Any], CodeDesignArtifactRef]] = []
    for item in _items(inventory, artifact_type):
        if item.get("confirmation_verified") is not True:
            continue
        ref = _persisted_ref(item)
        ref_metadata = dict(ref.metadata or {})
        if (
            ref.role == role
            and ref_metadata.get("workflow_type") == workflow_type
            and ref_metadata.get("workflow_id") == workflow_id
        ):
            matches.append((item, ref))
    if len(matches) != 1:
        raise TrustedAutomationContextError(
            f"strict automation requires exactly one authenticated {artifact_type} "
            f"for workflow_id={workflow_id}; found {len(matches)}"
        )
    _item, ref = matches[0]
    return ref.model_copy(
        update={
            "stage": stage,
        }
    )


async def _compiled_protocol_artifacts(
    *,
    user_id: str,
    session_id: str,
    inventory: list[dict[str, Any]],
    stage: CodeDesignStage,
    workflow_type: str,
    session_contract: dict[str, Any],
    entry_artifact: str | None = None,
) -> tuple[str, list[CodeDesignArtifactRef], str | None]:
    protocol_declaration = dict(session_contract["protocol"])
    context_declaration = dict(session_contract["experiment_context"])
    parameter_declaration = dict(session_contract["parameter_manifest"])
    path_field = str(session_contract["binding_path_field"])
    sha256_field = str(session_contract["binding_sha256_field"])
    protocol_type = str(protocol_declaration["artifact_type"])
    protocol_items = _items(inventory, protocol_type)
    if entry_artifact:
        protocol_items = [
            item
            for item in protocol_items
            if normalize_workspace_relative_path(item.get("path")) == entry_artifact
        ]
    if len(protocol_items) != 1:
        raise TrustedAutomationContextError(
            f"strict {stage.value} requires exactly one {protocol_type} matching the active "
            f"entry artifact; found {len(protocol_items)}"
        )
    protocol_item = protocol_items[0]
    protocol_path = normalize_workspace_relative_path(protocol_item.get("path"))

    context_matches: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for candidate in _items(
        inventory,
        str(context_declaration["artifact_type"]),
    ):
        context = await _load_json(
            user_id=user_id,
            session_id=session_id,
            path=str(candidate["path"]),
        )
        protocol_binding = context.get(
            str(context_declaration["protocol_binding_field"])
        )
        if not isinstance(protocol_binding, dict):
            continue
        if (
            normalize_workspace_relative_path(protocol_binding.get(path_field))
            == protocol_path
            and protocol_binding.get(sha256_field) == protocol_item.get("sha256")
        ):
            context_matches.append((candidate, context))
    if len(context_matches) != 1:
        raise TrustedAutomationContextError(
            f"strict {stage.value} requires exactly one experiment context bound to "
            f"the active protocol; found {len(context_matches)}"
        )
    context_item, context = context_matches[0]
    workflow_id = str(context.get("workflow_id") or "").strip()
    if not workflow_id or context.get("workflow_type") != workflow_type:
        raise TrustedAutomationContextError(
            f"experiment_context does not identify a {workflow_type} workflow"
        )
    protocol_ref = context.get(str(context_declaration["protocol_binding_field"]))
    parameter_ref = context.get(
        str(parameter_declaration["context_binding_field"])
    )
    if not isinstance(protocol_ref, dict) or not isinstance(parameter_ref, dict):
        raise TrustedAutomationContextError(
            "experiment_context lacks protocol/parameter artifact bindings"
        )

    parameter_path = normalize_workspace_relative_path(parameter_ref.get(path_field))
    protocol_matches = [protocol_item]
    parameter_matches = [
        item
        for item in _items(inventory, str(parameter_declaration["artifact_type"]))
        if normalize_workspace_relative_path(item.get("path")) == parameter_path
        and item.get("sha256") == parameter_ref.get(sha256_field)
    ]
    if len(protocol_matches) != 1 or len(parameter_matches) != 1:
        raise TrustedAutomationContextError(
            "experiment_context bindings do not match the current protocol artifacts"
        )
    parameter_meta = dict(parameter_matches[0].get("metadata") or {})
    ready_metadata = dict(parameter_declaration.get("ready_metadata") or {})
    if (
        parameter_meta.get("workflow_id") != workflow_id
        or parameter_meta.get("workflow_type") != workflow_type
        or any(parameter_meta.get(key) != value for key, value in ready_metadata.items())
    ):
        raise TrustedAutomationContextError(
            "protocol parameter manifest is not ready for this workflow"
        )
    return (
        workflow_id,
        [
            _current_ref(
                protocol_matches[0],
                role=protocol_declaration["role"],
                stage=stage,
                metadata={"workflow_id": workflow_id},
            ),
            _current_ref(
                context_item,
                role=context_declaration["role"],
                stage=stage,
                metadata={"workflow_id": workflow_id},
            ),
            _current_ref(
                parameter_matches[0],
                role=parameter_declaration["role"],
                stage=stage,
            ),
        ],
        None,
    )


def _verified_review_pair(
    inventory: list[dict[str, Any]],
    *,
    bundle_type: str,
    receipt_type: str,
    entry_artifact: str | None = None,
) -> tuple[dict[str, Any], CodeDesignArtifactRef, CodeDesignArtifactRef]:
    bundle_matches = [
        item
        for item in _items(inventory, bundle_type)
        if item.get("provenance_verified") is True
        and (
            not entry_artifact
            or normalize_workspace_relative_path(item.get("path")) == entry_artifact
        )
    ]
    if len(bundle_matches) != 1:
        raise TrustedAutomationContextError(
            f"strict automation requires exactly one verified {bundle_type} "
            f"matching the active entry artifact; found {len(bundle_matches)}"
        )
    bundle_item = bundle_matches[0]
    reviewer_run_id = bundle_item.get("reviewer_run_id")
    receipt_matches = [
        item
        for item in _items(inventory, receipt_type)
        if item.get("provenance_verified") is True
        and item.get("reviewer_run_id") == reviewer_run_id
    ]
    if len(receipt_matches) != 1:
        raise TrustedAutomationContextError(
            f"strict automation requires exactly one verified {receipt_type} "
            f"from reviewer_run_id={reviewer_run_id}; found {len(receipt_matches)}"
        )
    receipt_item = receipt_matches[0]
    bundle_ref = _persisted_ref(bundle_item)
    receipt_ref = _persisted_ref(receipt_item)
    bundle_metadata = dict(bundle_ref.metadata or {})
    receipt_metadata = dict(receipt_ref.metadata or {})
    if (
        receipt_metadata.get("workflow_id") != bundle_metadata.get("workflow_id")
        or receipt_metadata.get("reviewed_bundle_id")
        != bundle_metadata.get("bundle_id")
        or receipt_metadata.get("reviewed_bundle_sha256") != bundle_ref.sha256
    ):
        raise TrustedAutomationContextError(
            "review receipt does not bind the selected active workflow bundle"
        )
    return bundle_item, bundle_ref, receipt_ref


def _reviewed_bundle_artifacts(
    inventory: list[dict[str, Any]],
    *,
    stage: CodeDesignStage,
    workflow_type: str,
    session_contract: dict[str, Any],
    entry_artifact: str | None = None,
) -> tuple[str, list[CodeDesignArtifactRef], str]:
    bundle_item, bundle_ref, receipt_ref = _verified_review_pair(
        inventory,
        bundle_type=str(session_contract["bundle_artifact_type"]),
        receipt_type=str(session_contract["receipt_artifact_type"]),
        entry_artifact=entry_artifact,
    )
    workflow_id = str(bundle_ref.metadata.get("workflow_id") or "")
    upstream_bundle_id = str(bundle_ref.metadata.get("bundle_id") or "")
    if not workflow_id or not upstream_bundle_id:
        raise TrustedAutomationContextError(
            f"verified upstream bundle identity is incomplete for {stage.value}"
        )
    for ref in (bundle_ref, receipt_ref):
        if ref.metadata.get("workflow_type") != workflow_type:
            raise TrustedAutomationContextError(
                f"reviewed bundle evidence is not a {workflow_type} workflow"
            )
    review_inputs = [
        _review_input_ref(bundle_item, inventory, role).model_copy(
            update={"stage": stage}
        )
        for role in session_contract["review_input_roles"]
    ]
    confirmed_inputs = [
        _confirmed_input_ref(
            inventory,
            artifact_type=str(declaration["artifact_type"]),
            role=declaration["role"],
            stage=stage,
            workflow_id=workflow_id,
            workflow_type=workflow_type,
        )
        for declaration in session_contract["confirmed_inputs"]
    ]
    return (
        workflow_id,
        [
            bundle_ref,
            receipt_ref,
            *review_inputs,
            *confirmed_inputs,
        ],
        upstream_bundle_id,
    )


async def build_session_code_design_context(
    *,
    user_id: str,
    session_id: str,
    stage_skill: str,
    artifact_inventory: list[dict[str, Any]],
    entry_artifact: str | None = None,
) -> dict[str, Any]:
    """Build the strict execution context from authenticated session evidence."""

    try:
        stage_contract = load_code_design_stage_contract_for_skill(stage_skill)
    except LabAutomationCapabilityError as exc:
        raise TrustedAutomationContextError(
            f"unsupported strict stage skill: {stage_skill}"
        ) from exc
    stage = stage_contract["stage"]
    workflow_type = str(stage_contract["workflow_type"])
    session_contract = dict(stage_contract["session_context"])
    if session_contract["kind"] == "compiled_protocol_set":
        workflow_id, artifacts, upstream_bundle_id = await _compiled_protocol_artifacts(
            user_id=user_id,
            session_id=session_id,
            inventory=artifact_inventory,
            stage=stage,
            workflow_type=workflow_type,
            session_contract=session_contract,
            entry_artifact=entry_artifact,
        )
    else:
        workflow_id, artifacts, upstream_bundle_id = _reviewed_bundle_artifacts(
            artifact_inventory,
            stage=stage,
            workflow_type=workflow_type,
            session_contract=session_contract,
            entry_artifact=entry_artifact,
        )

    manifest = StageInputManifest(
        workflow_id=workflow_id,
        stage=stage,
        run_kind=CodeDesignRunKind.BUILD,
        context_policy=CodeDesignContextPolicy.ARTIFACT_ONLY,
        upstream_bundle_id=upstream_bundle_id,
        allowed_artifacts=artifacts,
        required_artifact_roles=[artifact.role for artifact in artifacts],
        prompt_directives=list(session_contract["prompt_directives"]),
    )
    metadata = RunCodeDesignMetadata(
        workflow_id=workflow_id,
        stage=stage,
        run_kind=CodeDesignRunKind.BUILD,
        input_manifest=manifest,
    )
    context = build_code_design_execution_context(code_design=metadata)
    context["authority"] = "server_session_artifact_provenance"
    context["skill_contract"] = dict(stage_contract["contract_ref"])
    return context


__all__ = [
    "TrustedAutomationContextError",
    "build_session_code_design_context",
    "strict_stage_binding_from_todos",
    "strict_stage_skill_from_todos",
]
