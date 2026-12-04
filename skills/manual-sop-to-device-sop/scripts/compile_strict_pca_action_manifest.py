#!/usr/bin/env python3
"""Compile a reviewed PCA manual SOP into the strict Stage 2 v2 bundle.

This compiler does not translate prose with an LLM.  It verifies a separately
confirmed action draft against exact manual-SOP step bytes, a ready protocol
parameter manifest, and a user-confirmed AlphaTool resource binding.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

_REVIEW_CONTRACT_PATH = Path(__file__).resolve().parent.parent / "contracts" / "review_interactions.v1.json"
_REVIEW_CONTRACT_RELATIVE_PATH = "skills/manual-sop-to-device-sop/contracts/review_interactions.v1.json"
_REVIEW_CONTRACT_ID = "manual-sop-to-device-sop.review-interactions.v1"


def _review_interaction() -> tuple[dict[str, Any], dict[str, str]]:
    content = _REVIEW_CONTRACT_PATH.read_bytes()
    payload = json.loads(content.decode("utf-8"))
    interaction = (payload.get("interactions") or {}).get("device_sop_complete")
    if (
        payload.get("schema_version") != "skill_interaction_contract.v1"
        or payload.get("contract_id") != _REVIEW_CONTRACT_ID
        or payload.get("owner_skill") != "manual-sop-to-device-sop"
        or not isinstance(interaction, dict)
        or interaction.get("kind") != "review"
        or interaction.get("review_type") != "device_sop_review"
    ):
        raise ValueError("device_sop_review_contract_invalid")
    binding = {
        "schema_version": "skill_interaction_binding.v1",
        "contract_id": _REVIEW_CONTRACT_ID,
        "interaction_id": "device_sop_complete",
        "owner_skill": "manual-sop-to-device-sop",
        "path": _REVIEW_CONTRACT_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
    }
    return interaction, binding


def _add_repo_to_path() -> None:
    for candidate in (Path(__file__).resolve().parents[3], Path.cwd(), Path("/app")):
        if (candidate / "contracts" / "lab_automation.py").is_file():
            value = str(candidate)
            if value not in sys.path:
                sys.path.insert(0, value)
            return


_add_repo_to_path()

from contracts.code_design import (  # noqa: E402
    ArtifactBundle,
    CodeDesignArtifactRef,
    ProtocolParameterManifest,
    ReviewResult,
    StageOutputManifest,
    ValidationResult,
    code_design_review_artifact_paths,
)
from contracts.enums import (  # noqa: E402
    CodeDesignArtifactRole,
    CodeDesignBundleKind,
    CodeDesignCheckStatus,
    CodeDesignStage,
    ReviewDecision,
)
from contracts.lab_automation import (  # noqa: E402
    ActionTranslationEntry,
    AlphaToolHardwareBindingV2,
    BoundArtifact,
    ManualSopStepBinding,
    ProtocolActionDraftV2,
    ProtocolActionManifestV2,
    TranslationTraceV2,
    validate_manual_sop_semantic_snapshot,
    validate_pca_manual_only_parameter_policy,
    validate_pca_manual_only_step_content,
    validate_t7e1_correction_pause_policy,
)


DEVICE_SOP_ENABLED = "LAB_AUTOMATION_DEVICE_SOP_ENABLED"
VERIFIED_RECEIPTS_ENABLED = "LAB_AUTOMATION_VERIFIED_CONFIRMATION_RECEIPTS_ENABLED"
_STEP_ID_RE = re.compile(r"^(S[0-9]+-[A-Za-z0-9.-]+)(?:\s|$)")
_HEADING_RE = re.compile(r"(?m)^(#{1,3})[ \t]+(.+?)[ \t]*\r?$", re.MULTILINE)


class StrictStage2Error(ValueError):
    """A fail-closed Stage 2 validation error."""


def _flag_enabled(name: str) -> bool:
    return os.getenv(name, "0").strip().lower() in {"1", "true", "yes", "on"}


def _sha256_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _canonical_json_bytes(value: object) -> bytes:
    return (
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")


def _action_sha256(action: object) -> str:
    payload = action.model_dump(mode="json", exclude_none=False)  # type: ignore[attr-defined]
    return _sha256_bytes(_canonical_json_bytes(payload))


def _load_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StrictStage2Error(f"invalid JSON input {path.name}: {exc}") from exc
    if not isinstance(payload, dict):
        raise StrictStage2Error(f"JSON root must be an object: {path.name}")
    return payload


def _workspace_file(workspace: Path, value: str | Path) -> Path:
    raw = Path(value)
    candidate = raw if raw.is_absolute() else workspace / raw
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(workspace)
    except (OSError, ValueError) as exc:
        raise StrictStage2Error(f"input path escapes workspace or is missing: {value}") from exc
    if not resolved.is_file():
        raise StrictStage2Error(f"input is not a file: {value}")
    return resolved


def _workspace_output_dir(workspace: Path, value: str | Path) -> Path:
    raw = Path(value)
    candidate = raw if raw.is_absolute() else workspace / raw
    try:
        resolved = candidate.resolve(strict=False)
        resolved.relative_to(workspace)
    except (OSError, ValueError) as exc:
        raise StrictStage2Error(f"output path escapes workspace: {value}") from exc
    return resolved


def _artifact(path: Path, role: str, workspace: Path) -> BoundArtifact:
    try:
        relative = path.resolve(strict=True).relative_to(workspace).as_posix()
    except (OSError, ValueError) as exc:
        raise StrictStage2Error(f"artifact escapes workspace: {path}") from exc
    return BoundArtifact(
        path=relative,
        role=role,
        sha256=sha256_file(path),
        size_bytes=path.stat().st_size,
    )


def _code_design_artifact(
    path: Path,
    role: CodeDesignArtifactRole,
    workspace: Path,
    *,
    metadata: dict[str, Any] | None = None,
) -> CodeDesignArtifactRef:
    try:
        relative = path.resolve(strict=True).relative_to(workspace).as_posix()
    except (OSError, ValueError) as exc:
        raise StrictStage2Error(f"artifact escapes workspace: {path}") from exc
    return CodeDesignArtifactRef(
        path=relative,
        role=role,
        stage=CodeDesignStage.STAGE2_MANUAL_TO_DEVICE_SOP,
        sha256=sha256_file(path),
        size_bytes=path.stat().st_size,
        metadata={
            "workflow_type": "PCA_ASSEMBLY_V1",
            **(metadata or {}),
        },
    )


def _validate_stage1_approval(
    *,
    workspace: Path,
    bundle_path: Path,
    review_path: Path,
    manual_path: Path,
    workflow_id: str,
) -> tuple[ArtifactBundle, ReviewResult]:
    """Validate the immutable Stage 1 bundle and its exact approval receipt."""

    try:
        bundle = ArtifactBundle.model_validate(_load_json(bundle_path))
    except Exception as exc:
        raise StrictStage2Error(f"Stage 1 bundle is invalid: {exc}") from exc
    if bundle.schema_version != "code_design.artifact_bundle.v1":
        raise StrictStage2Error("Stage 1 bundle uses an unsupported schema")
    if bundle.stage != CodeDesignStage.STAGE1_PROTOCOL_TO_MANUAL_SOP:
        raise StrictStage2Error("Stage 1 bundle has the wrong stage")
    if bundle.kind != CodeDesignBundleKind.STAGE_OUTPUT or not bundle.frozen:
        raise StrictStage2Error("Stage 1 bundle must be a frozen stage_output")
    if bundle.workflow_id != workflow_id:
        raise StrictStage2Error("Stage 1 bundle workflow_id mismatch")

    manual_artifacts = [
        artifact
        for artifact in bundle.artifacts
        if artifact.role == CodeDesignArtifactRole.MANUAL_SOP
    ]
    if len(manual_artifacts) != 1:
        raise StrictStage2Error(
            "Stage 1 bundle must contain exactly one manual_sop artifact"
        )
    bundled_manual = manual_artifacts[0]
    if bundled_manual.stage != CodeDesignStage.STAGE1_PROTOCOL_TO_MANUAL_SOP:
        raise StrictStage2Error("Stage 1 bundled manual SOP has the wrong stage")
    try:
        bundled_manual_path = _workspace_file(workspace, bundled_manual.path)
    except StrictStage2Error as exc:
        raise StrictStage2Error(f"Stage 1 bundled manual SOP is invalid: {exc}") from exc
    observed_manual_sha256 = sha256_file(manual_path)
    if bundled_manual_path != manual_path:
        raise StrictStage2Error("Stage 1 bundle references a different manual SOP path")
    if bundled_manual.sha256 != observed_manual_sha256:
        raise StrictStage2Error("Stage 1 bundle manual SOP hash mismatch")
    if bundled_manual.size_bytes != manual_path.stat().st_size:
        raise StrictStage2Error("Stage 1 bundle manual SOP size mismatch")

    output_manifest = bundle.output_manifest
    if output_manifest is None:
        raise StrictStage2Error("Stage 1 bundle is missing its output manifest")
    produced_manuals = [
        artifact
        for artifact in output_manifest.produced_artifacts
        if artifact.role == CodeDesignArtifactRole.MANUAL_SOP
    ]
    try:
        produced_manual_path = (
            _workspace_file(workspace, produced_manuals[0].path)
            if len(produced_manuals) == 1
            else None
        )
    except StrictStage2Error as exc:
        raise StrictStage2Error(
            f"Stage 1 output manifest manual SOP is invalid: {exc}"
        ) from exc
    if len(produced_manuals) != 1 or (
        produced_manual_path != manual_path
        or produced_manuals[0].sha256 != observed_manual_sha256
        or produced_manuals[0].size_bytes != manual_path.stat().st_size
    ):
        raise StrictStage2Error(
            "Stage 1 output manifest does not bind the exact manual SOP"
        )
    validation_results = output_manifest.validation_results
    if not validation_results or not any(
        result.status == CodeDesignCheckStatus.PASS for result in validation_results
    ):
        raise StrictStage2Error("Stage 1 bundle has no passing validation result")
    if any(
        result.status in {CodeDesignCheckStatus.FAIL, CodeDesignCheckStatus.ERROR}
        for result in validation_results
    ):
        raise StrictStage2Error("Stage 1 bundle contains a failed validation result")

    try:
        review = ReviewResult.model_validate(_load_json(review_path))
    except Exception as exc:
        raise StrictStage2Error(f"Stage 1 review result is invalid: {exc}") from exc
    if review.schema_version != "code_design.review_result.v1":
        raise StrictStage2Error("Stage 1 review result uses an unsupported schema")
    if review.workflow_id != workflow_id:
        raise StrictStage2Error("Stage 1 review result workflow_id mismatch")
    if not review.reviewer_run_id:
        raise StrictStage2Error("Stage 1 review result requires reviewer_run_id")
    if review.decision != ReviewDecision.APPROVED:
        raise StrictStage2Error("Stage 1 review result must be approved")
    if (
        review.reviewed_bundle_id != bundle.bundle_id
        or review.approved_bundle_id != bundle.bundle_id
    ):
        raise StrictStage2Error(
            "Stage 1 review result does not approve the exact frozen bundle"
        )
    observed_bundle_sha256 = sha256_file(bundle_path)
    if (
        review.reviewed_bundle_sha256 != observed_bundle_sha256
        or review.approved_bundle_sha256 != observed_bundle_sha256
    ):
        raise StrictStage2Error(
            "Stage 1 review result does not bind the exact frozen bundle hash"
        )
    return bundle, review


def extract_manual_sop_steps(manual_sop_bytes: bytes) -> dict[str, bytes]:
    """Return exact byte slices for every ``### Sx-y`` actionable heading."""

    try:
        text = manual_sop_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StrictStage2Error("manual SOP must be UTF-8") from exc
    headings = list(_HEADING_RE.finditer(text))
    steps: dict[str, bytes] = {}
    for index, heading in enumerate(headings):
        if len(heading.group(1)) != 3:
            continue
        matched_id = _STEP_ID_RE.match(heading.group(2).strip())
        if matched_id is None:
            continue
        step_id = matched_id.group(1)
        if step_id in steps:
            raise StrictStage2Error(f"manual SOP repeats step id {step_id}")
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        steps[step_id] = text[heading.start() : end].encode("utf-8")
    if not steps:
        raise StrictStage2Error(
            "manual SOP has no machine-addressable `### S<phase>-<step>` headings"
        )
    return steps


def _device_sop_block(action: object) -> tuple[str, bytes]:
    action_id = str(action.action_id)  # type: ignore[attr-defined]
    action_type = str(action.action_type)  # type: ignore[attr-defined]
    payload = action.model_dump(mode="json", exclude_none=False)  # type: ignore[attr-defined]
    block_id = f"device_{action_id}"
    rendered = (
        f"<!-- ACTION_BEGIN {block_id} -->\n"
        f"## {action_id} · {action_type}\n\n"
        f"- Manual SOP step: `{action.manual_sop_step_id}`\n"  # type: ignore[attr-defined]
        f"- Manual step SHA-256: `{action.manual_sop_step_sha256}`\n\n"  # type: ignore[attr-defined]
        "```json\n"
        + json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)
        + "\n```\n"
        f"<!-- ACTION_END {block_id} -->\n"
    )
    return block_id, rendered.encode("utf-8")


def _write_bytes(path: Path, content: bytes) -> None:
    if path.is_symlink():
        raise StrictStage2Error(f"refusing to overwrite output symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    if temporary.is_symlink():
        raise StrictStage2Error(f"refusing to use output symlink: {temporary}")
    temporary.write_bytes(content)
    temporary.replace(path)


def compile_strict_stage2(
    *,
    workspace: Path,
    parameter_manifest: str | Path,
    manual_sop: str | Path,
    hardware_binding: str | Path,
    action_draft: str | Path,
    stage1_bundle: str | Path = "input/stage1_bundle_manifest.json",
    stage1_review_result: str | Path = "input/stage1_review_result.json",
    output_dir: str | Path = "output/strict_v2/stage2",
) -> dict[str, Any]:
    """Validate inputs and write the canonical strict Stage 2 artifacts."""

    if not _flag_enabled(DEVICE_SOP_ENABLED):
        raise StrictStage2Error(
            f"strict Stage 2 is disabled; set {DEVICE_SOP_ENABLED}=true explicitly"
        )
    if not _flag_enabled(VERIFIED_RECEIPTS_ENABLED):
        raise StrictStage2Error(
            "strict Stage 2 is unavailable until persisted review, hardware, "
            "action-draft, and resume confirmation receipts are implemented; "
            f"the release-readiness gate {VERIFIED_RECEIPTS_ENABLED} is disabled"
        )
    workspace = workspace.resolve(strict=True)
    parameter_path = _workspace_file(workspace, parameter_manifest)
    manual_path = _workspace_file(workspace, manual_sop)
    binding_path = _workspace_file(workspace, hardware_binding)
    draft_path = _workspace_file(workspace, action_draft)
    stage1_bundle_path = _workspace_file(workspace, stage1_bundle)
    stage1_review_path = _workspace_file(workspace, stage1_review_result)
    output_path = _workspace_output_dir(workspace, output_dir)

    parameter_payload = _load_json(parameter_path)
    try:
        parameter = ProtocolParameterManifest.model_validate(parameter_payload)
        normalized_parameter_payload = parameter.model_dump(mode="json")
        validate_pca_manual_only_parameter_policy(normalized_parameter_payload)
    except Exception as exc:
        raise StrictStage2Error(f"protocol parameter manifest is invalid: {exc}") from exc
    if parameter.status != "ready" or parameter.workflow_type != "PCA_ASSEMBLY_V1":
        raise StrictStage2Error(
            "protocol parameter manifest must be ready PCA_ASSEMBLY_V1"
        )
    stage1_source_bundle, _stage1_review = _validate_stage1_approval(
        workspace=workspace,
        bundle_path=stage1_bundle_path,
        review_path=stage1_review_path,
        manual_path=manual_path,
        workflow_id=parameter.workflow_id,
    )
    try:
        binding = AlphaToolHardwareBindingV2.model_validate(_load_json(binding_path))
        draft = ProtocolActionDraftV2.model_validate(_load_json(draft_path))
    except Exception as exc:
        raise StrictStage2Error(f"strict Stage 2 input contract failed: {exc}") from exc

    expected_hashes = {
        "protocol_parameter_manifest": (
            draft.protocol_parameter_manifest_sha256,
            sha256_file(parameter_path),
        ),
        "manual_sop": (draft.manual_sop_sha256, sha256_file(manual_path)),
        "hardware_binding": (
            draft.hardware_binding_sha256,
            sha256_file(binding_path),
        ),
    }
    for label, (declared, observed) in expected_hashes.items():
        if declared != observed:
            raise StrictStage2Error(f"{label} hash mismatch")

    manual_bytes = manual_path.read_bytes()
    try:
        semantic_snapshot_sha256 = validate_manual_sop_semantic_snapshot(
            normalized_parameter_payload, manual_bytes
        )
        steps = extract_manual_sop_steps(manual_bytes)
        validate_pca_manual_only_step_content(steps)
        validate_t7e1_correction_pause_policy(
            normalized_parameter_payload,
            list(steps),
            draft.actions,
        )
    except Exception as exc:
        if isinstance(exc, StrictStage2Error):
            raise
        raise StrictStage2Error(
            f"manual SOP semantic contract failed: {exc}"
        ) from exc
    step_hashes = {step_id: _sha256_bytes(content) for step_id, content in steps.items()}
    actions_by_step: dict[str, list[str]] = {step_id: [] for step_id in steps}
    for action in draft.actions:
        expected = step_hashes.get(action.manual_sop_step_id)
        if expected is None:
            raise StrictStage2Error(
                f"{action.action_id} references unknown manual step "
                f"{action.manual_sop_step_id}"
            )
        if action.manual_sop_step_sha256 != expected:
            raise StrictStage2Error(
                f"{action.action_id} exact manual step hash mismatch"
            )
        actions_by_step[action.manual_sop_step_id].append(action.action_id)
    uncovered = [step_id for step_id, ids in actions_by_step.items() if not ids]
    if uncovered:
        raise StrictStage2Error(
            "manual SOP steps lack an explicit action or Pause: " + ", ".join(uncovered)
        )

    seed = "|".join(
        [
            sha256_file(parameter_path),
            sha256_file(manual_path),
            sha256_file(binding_path),
            sha256_file(draft_path),
            sha256_file(stage1_bundle_path),
            sha256_file(stage1_review_path),
        ]
    ).encode("ascii")
    manifest_id = "pca_action_" + hashlib.sha256(seed).hexdigest()[:24]
    try:
        manifest = ProtocolActionManifestV2(
            schema_version="protocol_action_manifest.v2",
            workflow_type="PCA_ASSEMBLY_V1",
            manifest_id=manifest_id,
            status="ready",
            stage1_bundle=_artifact(
                stage1_bundle_path, "stage_bundle_manifest", workspace
            ),
            stage1_review_result=_artifact(
                stage1_review_path, "review_result", workspace
            ),
            protocol_parameter_manifest=_artifact(
                parameter_path, "protocol_parameter_manifest", workspace
            ),
            manual_sop=_artifact(manual_path, "manual_sop", workspace),
            hardware_binding=_artifact(binding_path, "hardware_binding", workspace),
            action_draft=_artifact(draft_path, "protocol_action_draft", workspace),
            protocol_parameter_semantic_snapshot_sha256=semantic_snapshot_sha256,
            resources=binding.resources,
            well_inventory=binding.well_inventory,
            resume_checkpoints=binding.resume_checkpoints,
            manual_sop_steps=[
                ManualSopStepBinding(
                    step_id=step_id,
                    content_sha256=step_hashes[step_id],
                    action_ids=actions_by_step[step_id],
                )
                for step_id in steps
            ],
            actions=draft.actions,
            unsupported=[],
            unresolved=[],
        )
    except Exception as exc:
        raise StrictStage2Error(
            f"strict Stage 2 action manifest validation failed: {exc}"
        ) from exc
    manifest_path = output_path / "protocol_action_manifest.json"
    _write_bytes(
        manifest_path,
        _canonical_json_bytes(manifest.model_dump(mode="json", exclude_none=False)),
    )

    device_header = (
        "# Restricted AlphaTool Device SOP · PCA_ASSEMBLY_V1\n\n"
        "> Generated only from a confirmed strict-v2 action draft. "
        "This document is an offline translation artifact; it is not a device run.\n\n"
        f"- Protocol action manifest: `{sha256_file(manifest_path)}`\n"
        f"- Approved Stage 1 bundle: `{sha256_file(stage1_bundle_path)}`\n"
        f"- Stage 1 review result: `{sha256_file(stage1_review_path)}`\n"
        f"- Manual SOP: `{sha256_file(manual_path)}`\n"
        f"- Protocol parameter manifest: `{sha256_file(parameter_path)}`\n\n"
    ).encode("utf-8")
    blocks = [_device_sop_block(action) for action in manifest.actions]
    device_sop_path = output_path / "restricted_device_sop.md"
    _write_bytes(device_sop_path, device_header + b"\n".join(block for _, block in blocks))

    trace = TranslationTraceV2(
        schema_version="translation_trace.v2",
        workflow_type="PCA_ASSEMBLY_V1",
        status="ready",
        protocol_parameter_manifest_sha256=sha256_file(parameter_path),
        protocol_parameter_semantic_snapshot_sha256=semantic_snapshot_sha256,
        manual_sop_sha256=sha256_file(manual_path),
        protocol_action_manifest_sha256=sha256_file(manifest_path),
        device_sop_sha256=sha256_file(device_sop_path),
        entries=[
            ActionTranslationEntry(
                action_id=action.action_id,
                action_type=action.action_type,
                action_sha256=_action_sha256(action),
                manual_sop_step_id=action.manual_sop_step_id,
                manual_sop_step_sha256=action.manual_sop_step_sha256,
                device_sop_block_id=block_id,
                device_sop_block_sha256=_sha256_bytes(block),
            )
            for action, (block_id, block) in zip(manifest.actions, blocks, strict=True)
        ],
        unresolved=[],
    )
    trace_path = output_path / "translation_trace.json"
    _write_bytes(
        trace_path,
        _canonical_json_bytes(trace.model_dump(mode="json", exclude_none=False)),
    )

    report = {
        "schema_version": "strict_stage2_validation_report.v2",
        "workflow_type": "PCA_ASSEMBLY_V1",
        "workflow_id": parameter.workflow_id,
        "status": "pass",
        "network_attempted": False,
        "checks": [
            "feature_gate_enabled",
            "frozen_stage1_bundle",
            "approved_stage1_review_result",
            "exact_stage1_workflow_bundle_and_manual_sop_binding",
            "ready_parameter_manifest",
            "confirmed_hardware_binding",
            "confirmed_action_draft",
            "exact_input_hashes",
            "exact_parameter_semantic_snapshot",
            "exact_manual_step_hashes",
            "complete_manual_step_coverage",
            "S0_vector_identity_integrity_concentration_manual_only",
            "S1_stock_confirmation_manual_only",
            "C505_transformation_manual_only",
            "S11_colony_screening_inputs_manual_only",
            "post_pause_inventory_and_container_checkpoint",
            "post_pause_source_concentration_confirmation",
            "changed_mixture_requires_new_checkpoint",
            "topological_action_graph",
            "supported_action_and_resource_capabilities",
            "pipette_minimum_and_maximum_volume",
            "fresh_tip_policy_and_tiprack_capacity",
            "confirmed_source_and_destination_inventory",
            "dead_volume_destination_capacity_and_volume_conservation",
        ],
        "artifacts": {
            "stage1_bundle": _artifact(
                stage1_bundle_path, "stage_bundle_manifest", workspace
            ).model_dump(mode="json"),
            "stage1_review_result": _artifact(
                stage1_review_path, "review_result", workspace
            ).model_dump(mode="json"),
            "protocol_action_manifest": _artifact(
                manifest_path, "protocol_action_manifest", workspace
            ).model_dump(mode="json"),
            "translation_trace": _artifact(
                trace_path, "translation_trace", workspace
            ).model_dump(mode="json"),
            "device_sop": _artifact(
                device_sop_path, "device_sop", workspace
            ).model_dump(mode="json"),
        },
    }
    report_path = output_path / "strict_stage2_validation_report.json"
    _write_bytes(report_path, _canonical_json_bytes(report))
    report_artifact = _code_design_artifact(
        report_path,
        CodeDesignArtifactRole.VALIDATION_REPORT,
        workspace,
        metadata={
            "workflow_id": parameter.workflow_id,
            "schema_version": "strict_stage2_validation_report.v2",
            "status": "pass",
        },
    )
    action_artifact = _code_design_artifact(
        manifest_path,
        CodeDesignArtifactRole.PROTOCOL_ACTION_MANIFEST,
        workspace,
        metadata={
            "workflow_id": parameter.workflow_id,
            "schema_version": "protocol_action_manifest.v2",
        },
    )
    trace_artifact = _code_design_artifact(
        trace_path,
        CodeDesignArtifactRole.TRANSLATION_TRACE,
        workspace,
        metadata={
            "workflow_id": parameter.workflow_id,
            "schema_version": "translation_trace.v2",
            "protocol_action_manifest_sha256": sha256_file(manifest_path),
            "device_sop_sha256": sha256_file(device_sop_path),
        },
    )
    device_artifact = _code_design_artifact(
        device_sop_path,
        CodeDesignArtifactRole.DEVICE_SOP,
        workspace,
        metadata={"workflow_id": parameter.workflow_id},
    )
    frozen_artifacts = [
        action_artifact,
        trace_artifact,
        device_artifact,
        report_artifact,
    ]
    output_manifest = StageOutputManifest(
        workflow_id=parameter.workflow_id,
        stage=CodeDesignStage.STAGE2_MANUAL_TO_DEVICE_SOP,
        run_kind="build",
        produced_artifacts=frozen_artifacts,
        validation_results=[
            ValidationResult(
                name="strict_stage2_validation",
                status=CodeDesignCheckStatus.PASS,
                report_artifact=report_artifact,
                summary="Strict Stage 2 validation passed.",
            )
        ],
    )
    bundle_seed = "|".join(
        artifact.sha256 or "" for artifact in frozen_artifacts
    ).encode("ascii")
    stage2_bundle = ArtifactBundle(
        bundle_id="bundle_stage2_" + hashlib.sha256(bundle_seed).hexdigest()[:24],
        workflow_id=parameter.workflow_id,
        stage=CodeDesignStage.STAGE2_MANUAL_TO_DEVICE_SOP,
        kind=CodeDesignBundleKind.STAGE_OUTPUT,
        parent_bundle_id=stage1_source_bundle.bundle_id,
        artifacts=frozen_artifacts,
        output_manifest=output_manifest,
        frozen=True,
        summary="Validated strict PCA Stage 2 artifacts awaiting independent review.",
    )
    bundle_bytes = _canonical_json_bytes(
        stage2_bundle.model_dump(mode="json", exclude_none=False)
    )
    bundle_relative_path, _receipt_relative_path = (
        code_design_review_artifact_paths(
            workflow_id=parameter.workflow_id,
            stage=CodeDesignStage.STAGE2_MANUAL_TO_DEVICE_SOP,
            bundle_id=stage2_bundle.bundle_id,
            bundle_sha256=_sha256_bytes(bundle_bytes),
            bundle_filename="stage2_bundle_manifest.json",
            receipt_filename="stage2_review_result.json",
        )
    )
    bundle_path = _workspace_output_dir(workspace, bundle_relative_path)
    _write_bytes(bundle_path, bundle_bytes)
    report["report"] = _artifact(
        report_path, "validation_report", workspace
    ).model_dump(mode="json")
    report["stage2_bundle"] = _artifact(
        bundle_path, "stage_bundle_manifest", workspace
    ).model_dump(mode="json")
    report["stage2_bundle_id"] = stage2_bundle.bundle_id
    interaction, binding = _review_interaction()
    report["next_review"] = {
        "tool": "request_expert_review",
        "review_type": interaction["review_type"],
        "summary": interaction["summary"],
        "reasoning": interaction["reasoning"],
        "data": {
            **report,
            "decision": "requires_review",
            "stage2_bundle": report["stage2_bundle"],
            "review_contract_required": True,
            "review_contract_id": binding["contract_id"],
            "review_contract": binding,
            "interaction_contract": binding,
        },
        "options": interaction["actions"],
        "review_contract_required": True,
        "review_contract_id": binding["contract_id"],
        "review_contract": binding,
    }
    return report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compile the strict offline PCA Stage 2 action bundle.",
        allow_abbrev=False,
    )
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--parameter-manifest", required=True)
    parser.add_argument("--manual-sop", required=True)
    parser.add_argument("--hardware-binding", required=True)
    parser.add_argument("--action-draft", required=True)
    parser.add_argument("--stage1-bundle", required=True)
    parser.add_argument("--stage1-review-result", required=True)
    parser.add_argument("--output-dir", default="output/strict_v2/stage2")
    return parser


def main() -> int:
    args = _parser().parse_args()
    try:
        report = compile_strict_stage2(
            workspace=args.workspace,
            parameter_manifest=args.parameter_manifest,
            manual_sop=args.manual_sop,
            hardware_binding=args.hardware_binding,
            action_draft=args.action_draft,
            stage1_bundle=args.stage1_bundle,
            stage1_review_result=args.stage1_review_result,
            output_dir=args.output_dir,
        )
    except StrictStage2Error as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
