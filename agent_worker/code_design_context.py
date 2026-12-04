"""Prompt and checkpoint helpers for isolated code-design runs."""

from __future__ import annotations

from typing import Any

from contracts.code_design import RunCodeDesignMetadata
from contracts.enums import (
    CodeDesignArtifactRole,
    CodeDesignContextPolicy,
    CodeDesignStage,
)

from agent_worker.code_design_harness_registry import get_code_design_stage_harness


def code_design_checkpoint_thread_id(
    *,
    session_id: str,
    run_id: str,
    code_design: RunCodeDesignMetadata | None,
) -> str:
    """Use a per-run checkpoint namespace for code-design contexts."""

    if code_design is None:
        return session_id
    return f"{session_id}:code_design:{run_id}"


def build_code_design_execution_context(
    *,
    code_design: RunCodeDesignMetadata,
) -> dict[str, Any]:
    """Build the artifact-first context used to start a code-design run."""

    if code_design.input_manifest is None:
        raise ValueError("code-design runs require input_manifest for isolation")

    stage_registry = get_code_design_stage_harness(code_design.stage)
    input_manifest = code_design.input_manifest
    skill_prefix = f"skills/{stage_registry.skill_path}/"

    allowed_artifacts = [
        {
            "path": artifact.path,
            "role": artifact.role.value,
            "stage": artifact.stage.value if artifact.stage else None,
            "required": artifact.required,
            "source": artifact.source,
            "sha256": artifact.sha256,
            "producer_run_id": artifact.producer_run_id,
            "summary": artifact.summary,
            "size_bytes": artifact.size_bytes,
            "metadata": artifact.metadata,
        }
        for artifact in input_manifest.allowed_artifacts
    ]
    harness_resources = [
        {
            "resource_id": resource.resource_id,
            "resource_type": resource.resource_type.value,
            "skill_name": stage_registry.skill_name,
            "file_name": resource.path.removeprefix(skill_prefix),
            "path": resource.path,
            "description": resource.description,
            "command": resource.command,
            "tags": resource.tags,
        }
        for resource in stage_registry.resources
    ]

    prompt_brief = _render_code_design_prompt_brief(
        code_design=code_design,
        allowed_artifacts=allowed_artifacts,
        harness_resources=harness_resources,
    )

    return {
        "schema_version": "code_design.execution_context.v1",
        "workflow_id": code_design.workflow_id,
        "stage": code_design.stage.value,
        "run_kind": code_design.run_kind.value,
        "context_policy": input_manifest.context_policy.value,
        "input_manifest_id": input_manifest.manifest_id,
        "upstream_bundle_id": input_manifest.upstream_bundle_id,
        "required_artifact_roles": [
            role.value for role in input_manifest.required_artifact_roles
        ],
        "allowed_artifacts": allowed_artifacts,
        "harness": {
            "stage": stage_registry.stage.value,
            "skill_name": stage_registry.skill_name,
            "skill_path": stage_registry.skill_path,
            "entrypoint": stage_registry.entrypoint,
            "resources": harness_resources,
        },
        "initial_goal": (
            f"Code-design isolated {code_design.run_kind.value} run for "
            f"{code_design.stage.value}. Use only the input manifest artifacts "
            "and the harness registry resources."
        ),
        "prompt_brief": prompt_brief,
    }


def get_code_design_prompt_context(state: dict[str, Any]) -> str:
    """Return the rendered code-design prompt context stored in AgentState."""

    context = state.get("code_design_context") or {}
    prompt_brief = context.get("prompt_brief") if isinstance(context, dict) else None
    return prompt_brief if isinstance(prompt_brief, str) else ""


def _truncate_context_text(value: Any, *, max_chars: int = 16000) -> str:
    text = str(value or "")
    if len(text) <= max_chars:
        return text
    omitted = len(text) - max_chars
    return f"{text[:max_chars]}\n... (truncated {omitted} chars from active artifact) ..."


def get_active_artifact_prompt_context(state: dict[str, Any]) -> str:
    """Render the currently opened Artifact Workspace into prompt context."""

    context = state.get("artifact_context") or {}
    if not isinstance(context, dict):
        return ""

    artifact_id = str(context.get("artifact_id") or "").strip()
    if not artifact_id:
        return ""

    selection = context.get("selection")
    selection_lines: list[str] = []
    if isinstance(selection, dict):
        kind = str(selection.get("kind") or "").strip()
        if kind == "line":
            start = selection.get("line_start")
            end = selection.get("line_end")
            selection_lines.append(f"selection: lines {start}-{end}")
        elif kind == "block":
            selection_lines.append(f"selection: block {selection.get('block_path')}")
        selected_text = str(selection.get("text") or "")
        if selected_text:
            selection_lines.append(
                "selected_text:\n" + _truncate_context_text(selected_text, max_chars=4000)
            )

    content = context.get("content") or context.get("content_excerpt") or ""
    return "\n".join(
        [
            "<active_artifact_context>",
            f"artifact_id: {artifact_id}",
            f"file_name: {context.get('file_name') or '-'}",
            f"role: {context.get('role') or '-'}",
            f"stage: {context.get('stage') or '-'}",
            f"revision: {context.get('revision') or '-'}",
            f"checksum: {context.get('checksum') or '-'}",
            *(selection_lines or ["selection: none"]),
            "current_content:",
            _truncate_context_text(content),
            "</active_artifact_context>",
            "Artifact Workspace rules:",
            "- If the user asks to change this artifact, generate a complete proposed file body and call propose_artifact_revision.",
            "- Do not overwrite or save the artifact directly. The browser will show a diff, then the user must accept and save a new revision.",
            "- Treat deictic phrases such as 'this part' or 'current file' as referring to the active artifact context above.",
        ]
    )


def get_execution_prompt_context(state: dict[str, Any]) -> str:
    """Return all durable execution context blocks for planner/executor prompts."""

    parts = [
        get_code_design_prompt_context(state),
        get_active_artifact_prompt_context(state),
    ]
    return "\n\n".join(part for part in parts if part)


def is_code_design_artifact_only_state(state: dict[str, Any]) -> bool:
    """True when the current run must not read session chat/history context."""

    context = state.get("code_design_context") or {}
    if not isinstance(context, dict):
        return False
    return context.get("context_policy") == CodeDesignContextPolicy.ARTIFACT_ONLY.value


def build_code_design_artifact_inventory(
    state: dict[str, Any],
) -> list[dict[str, Any]]:
    """Project the trusted input manifest into planner artifact vocabulary.

    Artifact-only runs must never fall back to the session-wide object listing,
    but the planner still needs the explicit manifest artifacts to select the
    correct lab-automation entry.  ``code_design_context`` is created by the
    worker from API-validated ``RunCodeDesignMetadata``; bundle/review entries
    in this projection therefore carry provenance established at enqueue time,
    not provenance inferred from a filename.
    """

    context = state.get("code_design_context") or {}
    if not isinstance(context, dict) or not is_code_design_artifact_only_state(state):
        return []

    stage = str(context.get("stage") or "")
    role_types = {
        CodeDesignArtifactRole.SOURCE_PROTOCOL.value: "protocol",
        CodeDesignArtifactRole.DESIGN_HANDOFF.value: "design_handoff",
        CodeDesignArtifactRole.EXPERIMENT_CONTEXT.value: "experiment_context",
        CodeDesignArtifactRole.PROTOCOL_PARAMETER_MANIFEST.value: (
            "protocol_parameter_manifest"
        ),
        CodeDesignArtifactRole.MANUAL_SOP.value: "manual_sop",
        CodeDesignArtifactRole.HARDWARE_BINDING.value: "hardware_binding",
        CodeDesignArtifactRole.PROTOCOL_ACTION_DRAFT.value: "protocol_action_draft",
        CodeDesignArtifactRole.PROTOCOL_ACTION_MANIFEST.value: (
            "protocol_action_manifest"
        ),
        CodeDesignArtifactRole.TRANSLATION_TRACE.value: "translation_trace",
        CodeDesignArtifactRole.DEVICE_SOP.value: "restricted_device_sop",
    }
    if stage == CodeDesignStage.STAGE2_MANUAL_TO_DEVICE_SOP.value:
        role_types.update(
            {
                CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST.value: (
                    "stage1_bundle_manifest"
                ),
                CodeDesignArtifactRole.REVIEW_RESULT.value: "stage1_review_result",
            }
        )
    elif stage == CodeDesignStage.STAGE3_DEVICE_SOP_TO_SCRIPT.value:
        role_types.update(
            {
                CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST.value: (
                    "stage2_bundle_manifest"
                ),
                CodeDesignArtifactRole.REVIEW_RESULT.value: "stage2_review_result",
            }
        )

    inventory: list[dict[str, Any]] = []
    for artifact in context.get("allowed_artifacts") or []:
        if not isinstance(artifact, dict):
            continue
        role = str(artifact.get("role") or "")
        artifact_type = role_types.get(role)
        path = str(artifact.get("path") or "").strip()
        if not artifact_type or not path:
            continue
        item = {
            "type": artifact_type,
            "path": path,
            "role": role,
            "stage": str(artifact.get("stage") or stage),
            "source": "system",
            "trust": "high",
            "sha256": artifact.get("sha256"),
            "producer_run_id": artifact.get("producer_run_id"),
            "metadata": artifact.get("metadata") or {},
        }
        if role in {
            CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST.value,
            CodeDesignArtifactRole.REVIEW_RESULT.value,
        }:
            item["provenance_verified"] = True
        if (
            role
            in {
                CodeDesignArtifactRole.HARDWARE_BINDING.value,
                CodeDesignArtifactRole.PROTOCOL_ACTION_DRAFT.value,
            }
            and context.get("authority") == "server_session_artifact_provenance"
            and str((artifact.get("metadata") or {}).get("confirmation_ref") or "")
            .startswith("run-event:")
            and artifact.get("producer_run_id")
        ):
            item["confirmation_verified"] = True
        inventory.append(item)
    return inventory


def _render_code_design_prompt_brief(
    *,
    code_design: RunCodeDesignMetadata,
    allowed_artifacts: list[dict[str, Any]],
    harness_resources: list[dict[str, Any]],
) -> str:
    manifest = code_design.input_manifest
    assert manifest is not None

    artifact_lines = [
        (
            f"- role={artifact['role']} path={artifact['path']} "
            f"required={artifact['required']}"
            + (f" sha256={artifact['sha256']}" if artifact.get("sha256") else "")
            + (
                f" producer_run_id={artifact['producer_run_id']}"
                if artifact.get("producer_run_id")
                else ""
            )
            + (f" summary={artifact['summary']}" if artifact.get("summary") else "")
        )
        for artifact in allowed_artifacts
    ]
    resource_lines = [
        (
            f"- type={resource['resource_type']} "
            f"read_skill_file('{resource['skill_name']}', '{resource['file_name']}') "
            f"tags={','.join(resource['tags']) or '-'}"
        )
        for resource in harness_resources
    ]
    required_roles = ", ".join(role.value for role in manifest.required_artifact_roles)
    directive_lines = [
        f"- {str(directive).strip()}"
        for directive in manifest.prompt_directives
        if str(directive).strip()
    ]
    user_feedback = (
        f"\nExplicit user feedback allowed by manifest:\n{manifest.user_feedback}\n"
        if manifest.user_feedback
        else ""
    )

    return "\n".join(
        [
            "<code_design_artifact_context>",
            f"workflow_id: {code_design.workflow_id}",
            f"stage: {code_design.stage.value}",
            f"run_kind: {code_design.run_kind.value}",
            f"context_policy: {manifest.context_policy.value}",
            f"input_manifest_id: {manifest.manifest_id}",
            f"upstream_bundle_id: {manifest.upstream_bundle_id or '-'}",
            f"required_artifact_roles: {required_roles or '-'}",
            "isolation_rules:",
            "- Do not use previous chat history, previous run messages, or undocumented assumptions as stage facts.",
            "- Downstream truth comes only from allowed_artifacts plus harness resources listed here.",
            "- session_log artifacts are audit records; do not bulk-load them as prompt memory unless the manifest explicitly lists them.",
            "- For repair runs, use structured review findings and frozen bundle artifacts; do not rely on reviewer chat.",
            "- For Stage 3, do not redesign Stage 2. Use authorized_override only when explicitly present and liquid-handling logic is preserved.",
            user_feedback.rstrip(),
            "prompt_directives:",
            *(directive_lines or ["- none"]),
            "allowed_artifacts:",
            *(artifact_lines or ["- none"]),
            "harness_resources:",
            *(resource_lines or ["- none"]),
            "</code_design_artifact_context>",
        ]
    )


__all__ = [
    "build_code_design_execution_context",
    "build_code_design_artifact_inventory",
    "code_design_checkpoint_thread_id",
    "get_active_artifact_prompt_context",
    "get_code_design_prompt_context",
    "get_execution_prompt_context",
    "is_code_design_artifact_only_state",
]
