#!/usr/bin/env python3
"""Build a validated, offline-only AlphaTool bundle from strict Stage 2 v2.

The generated Python is translated exclusively from the protocol action
manifest.  A bundled SDK dry-run runs with socket connections blocked.  This
module has no device endpoint, delivery, or HTTP code.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

_REVIEW_CONTRACT_PATH = Path(__file__).resolve().parent.parent / "contracts" / "review_interactions.v1.json"
_REVIEW_CONTRACT_RELATIVE_PATH = "skills/device-sop-to-alphatool/contracts/review_interactions.v1.json"
_REVIEW_CONTRACT_ID = "device-sop-to-alphatool.review-interactions.v1"


def _review_interaction() -> tuple[dict[str, Any], dict[str, str]]:
    content = _REVIEW_CONTRACT_PATH.read_bytes()
    payload = json.loads(content.decode("utf-8"))
    interaction = (payload.get("interactions") or {}).get("offline_bundle_complete")
    if (
        payload.get("schema_version") != "skill_interaction_contract.v1"
        or payload.get("contract_id") != _REVIEW_CONTRACT_ID
        or payload.get("owner_skill") != "device-sop-to-alphatool"
        or not isinstance(interaction, dict)
        or interaction.get("kind") != "review"
        or interaction.get("review_type") != "automation_build_review"
    ):
        raise ValueError("automation_build_review_contract_invalid")
    binding = {
        "schema_version": "skill_interaction_binding.v1",
        "contract_id": _REVIEW_CONTRACT_ID,
        "interaction_id": "offline_bundle_complete",
        "owner_skill": "device-sop-to-alphatool",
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
)
from contracts.enums import (  # noqa: E402
    CodeDesignArtifactRole,
    CodeDesignBundleKind,
    CodeDesignCheckStatus,
    CodeDesignStage,
    ReviewDecision,
)
from contracts.lab_automation import (  # noqa: E402
    AlphaToolHardwareBindingV2,
    AlphaToolExportTraceV2,
    AlphaToolOfflineBundleV2,
    BoundArtifact,
    ExportTraceEntry,
    HardwareResourceV2,
    IncubateAction,
    MagnetAction,
    MixAction,
    PauseAction,
    ProtocolActionManifestV2,
    ProtocolActionDraftV2,
    ThermocycleAction,
    TransferAction,
    TranslationTraceV2,
    WaitAction,
    validate_manual_sop_semantic_snapshot,
    validate_pca_manual_only_parameter_policy,
    validate_pca_manual_only_step_content,
    validate_t7e1_correction_pause_policy,
)


DEVICE_SOP_ENABLED = "LAB_AUTOMATION_DEVICE_SOP_ENABLED"
ALPHATOOL_EXPORT_ENABLED = "LAB_AUTOMATION_ALPHATOOL_EXPORT_ENABLED"
VERIFIED_RECEIPTS_ENABLED = "LAB_AUTOMATION_VERIFIED_CONFIRMATION_RECEIPTS_ENABLED"
PINNED_VENDOR_SDK_SHA256 = (
    "sha256:824f3017eec76be5b476752f50432bb95091b58e83761d3ddadcf3ac60e865a1"
)
_BANNED_IMPORT_ROOTS = {
    "aiohttp",
    "ftplib",
    "http",
    "httpx",
    "requests",
    "socket",
    "urllib",
    "websocket",
}
_BANNED_CALL_NAMES = {"eval", "exec", "compile", "open", "__import__"}
_STEP_ID_RE = re.compile(r"^(S[0-9]+-[A-Za-z0-9.-]+)(?:\s|$)")
_HEADING_RE = re.compile(r"(?m)^(#{1,3})[ \t]+(.+?)[ \t]*\r?$", re.MULTILINE)


class StrictStage3Error(ValueError):
    """A fail-closed Stage 3 validation or SDK dry-run error."""

    def __init__(self, message: str, report: dict[str, Any] | None = None):
        self.report = report or {}
        super().__init__(message)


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
    return _sha256_bytes(
        _canonical_json_bytes(
            action.model_dump(mode="json", exclude_none=False)  # type: ignore[attr-defined]
        )
    )


def _load_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StrictStage3Error(f"invalid JSON input {path.name}: {exc}") from exc
    if not isinstance(payload, dict):
        raise StrictStage3Error(f"JSON root must be an object: {path.name}")
    return payload


def _workspace_file(workspace: Path, value: str | Path) -> Path:
    raw = Path(value)
    candidate = raw if raw.is_absolute() else workspace / raw
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(workspace)
    except (OSError, ValueError) as exc:
        raise StrictStage3Error(f"input path escapes workspace or is missing: {value}") from exc
    if not resolved.is_file():
        raise StrictStage3Error(f"input is not a file: {value}")
    return resolved


def _workspace_output_dir(workspace: Path, value: str | Path) -> Path:
    raw = Path(value)
    candidate = raw if raw.is_absolute() else workspace / raw
    try:
        resolved = candidate.resolve(strict=False)
        resolved.relative_to(workspace)
    except (OSError, ValueError) as exc:
        raise StrictStage3Error(f"output path escapes workspace: {value}") from exc
    return resolved


def _artifact(path: Path, role: str, workspace: Path) -> BoundArtifact:
    try:
        relative = path.resolve(strict=True).relative_to(workspace).as_posix()
    except (OSError, ValueError) as exc:
        raise StrictStage3Error(f"artifact escapes workspace: {path}") from exc
    return BoundArtifact(
        path=relative,
        role=role,
        sha256=sha256_file(path),
        size_bytes=path.stat().st_size,
    )


def _write_bytes(path: Path, content: bytes) -> None:
    if path.is_symlink():
        raise StrictStage3Error(f"refusing to overwrite output symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    if temporary.is_symlink():
        raise StrictStage3Error(f"refusing to use output symlink: {temporary}")
    temporary.write_bytes(content)
    temporary.replace(path)


def _verify_bound_artifact(workspace: Path, artifact: BoundArtifact) -> None:
    path = _workspace_file(workspace, artifact.path)
    if path.stat().st_size != artifact.size_bytes or sha256_file(path) != artifact.sha256:
        raise StrictStage3Error(f"bound artifact hash/size mismatch: {artifact.path}")


def _same_frozen_artifact(
    left: CodeDesignArtifactRef, right: CodeDesignArtifactRef
) -> bool:
    return (
        left.role == right.role
        and left.path == right.path
        and left.sha256 == right.sha256
        and left.size_bytes == right.size_bytes
    )


def _required_bundle_artifact(
    bundle: ArtifactBundle, role: CodeDesignArtifactRole
) -> CodeDesignArtifactRef:
    matches = [artifact for artifact in bundle.artifacts if artifact.role == role]
    if len(matches) != 1:
        raise StrictStage3Error(
            f"Stage 2 bundle must contain exactly one {role.value} artifact"
        )
    return matches[0]


def validate_stage2_approval(
    *,
    workspace: Path,
    bundle_path: Path,
    review_path: Path,
) -> tuple[
    ArtifactBundle,
    ReviewResult,
    Path,
    Path,
    Path,
]:
    """Validate the exact frozen Stage 2 bundle and its approval receipt.

    The API is responsible for proving ``reviewer_run_id`` against the persisted
    review run before it enqueues Stage 3.  This file-level gate deliberately
    does not treat a self-authored reviewer id as provenance.
    """

    try:
        bundle = ArtifactBundle.model_validate(_load_json(bundle_path))
    except Exception as exc:
        if isinstance(exc, StrictStage3Error):
            raise
        raise StrictStage3Error(f"Stage 2 bundle is invalid: {exc}") from exc
    if bundle.schema_version != "code_design.artifact_bundle.v1":
        raise StrictStage3Error("Stage 2 bundle uses an unsupported schema")
    if bundle.stage != CodeDesignStage.STAGE2_MANUAL_TO_DEVICE_SOP:
        raise StrictStage3Error("Stage 3 requires a Stage 2 artifact bundle")
    if bundle.kind != CodeDesignBundleKind.STAGE_OUTPUT or not bundle.frozen:
        raise StrictStage3Error("Stage 2 bundle must be a frozen stage_output")

    required_roles = {
        CodeDesignArtifactRole.PROTOCOL_ACTION_MANIFEST,
        CodeDesignArtifactRole.TRANSLATION_TRACE,
        CodeDesignArtifactRole.DEVICE_SOP,
        CodeDesignArtifactRole.VALIDATION_REPORT,
    }
    observed_roles = [artifact.role for artifact in bundle.artifacts]
    if set(observed_roles) != required_roles or len(observed_roles) != len(
        required_roles
    ):
        raise StrictStage3Error(
            "Stage 2 bundle must contain only one action manifest, translation "
            "trace, device SOP, and validation report"
        )

    resolved: dict[CodeDesignArtifactRole, Path] = {}
    for role in required_roles:
        artifact = _required_bundle_artifact(bundle, role)
        path = _workspace_file(workspace, artifact.path)
        if (
            artifact.sha256 != sha256_file(path)
            or artifact.size_bytes != path.stat().st_size
        ):
            raise StrictStage3Error(
                f"Stage 2 bundle {role.value} artifact hash/size mismatch"
            )
        resolved[role] = path

    output_manifest = bundle.output_manifest
    if output_manifest is None:
        raise StrictStage3Error("Stage 2 bundle is missing its output manifest")
    if (
        output_manifest.workflow_id != bundle.workflow_id
        or output_manifest.stage != CodeDesignStage.STAGE2_MANUAL_TO_DEVICE_SOP
        or output_manifest.run_kind.value != "build"
    ):
        raise StrictStage3Error("Stage 2 output manifest provenance mismatch")
    produced_roles = [artifact.role for artifact in output_manifest.produced_artifacts]
    if set(produced_roles) != required_roles or len(produced_roles) != len(
        required_roles
    ):
        raise StrictStage3Error(
            "Stage 2 output manifest does not declare the exact frozen artifacts"
        )
    for role in required_roles:
        bundled = _required_bundle_artifact(bundle, role)
        produced = [
            artifact
            for artifact in output_manifest.produced_artifacts
            if artifact.role == role
        ]
        if len(produced) != 1 or not _same_frozen_artifact(bundled, produced[0]):
            raise StrictStage3Error(
                f"Stage 2 output manifest {role.value} binding mismatch"
            )
    if not output_manifest.validation_results or any(
        result.status != CodeDesignCheckStatus.PASS
        for result in output_manifest.validation_results
    ):
        raise StrictStage3Error("Stage 2 bundle requires passing validation results")

    validation_path = resolved[CodeDesignArtifactRole.VALIDATION_REPORT]
    validation_report = _load_json(validation_path)
    if (
        validation_report.get("schema_version")
        != "strict_stage2_validation_report.v2"
        or validation_report.get("workflow_type") != "PCA_ASSEMBLY_V1"
        or validation_report.get("workflow_id") != bundle.workflow_id
        or validation_report.get("status") != "pass"
    ):
        raise StrictStage3Error("Stage 2 validation report is not a passing strict report")
    report_artifacts = validation_report.get("artifacts")
    if not isinstance(report_artifacts, dict):
        raise StrictStage3Error("Stage 2 validation report has no artifact bindings")
    report_keys = {
        CodeDesignArtifactRole.PROTOCOL_ACTION_MANIFEST: "protocol_action_manifest",
        CodeDesignArtifactRole.TRANSLATION_TRACE: "translation_trace",
        CodeDesignArtifactRole.DEVICE_SOP: "device_sop",
    }
    for role, key in report_keys.items():
        raw = report_artifacts.get(key)
        if not isinstance(raw, dict):
            raise StrictStage3Error(
                f"Stage 2 validation report is missing {key} binding"
            )
        bundled = _required_bundle_artifact(bundle, role)
        if (
            raw.get("role") != role.value
            or raw.get("path") != bundled.path
            or raw.get("sha256") != bundled.sha256
            or raw.get("size_bytes") != bundled.size_bytes
        ):
            raise StrictStage3Error(
                f"Stage 2 validation report {key} binding mismatch"
            )

    try:
        review = ReviewResult.model_validate(_load_json(review_path))
    except Exception as exc:
        if isinstance(exc, StrictStage3Error):
            raise
        raise StrictStage3Error(f"Stage 2 review result is invalid: {exc}") from exc
    if review.schema_version != "code_design.review_result.v1":
        raise StrictStage3Error("Stage 2 review result uses an unsupported schema")
    if review.workflow_id != bundle.workflow_id:
        raise StrictStage3Error("Stage 2 review result workflow_id mismatch")
    if not review.reviewer_run_id:
        raise StrictStage3Error("Stage 2 review result requires reviewer_run_id")
    if review.decision != ReviewDecision.APPROVED:
        raise StrictStage3Error("Stage 2 review result must be approved")
    if (
        review.reviewed_bundle_id != bundle.bundle_id
        or review.approved_bundle_id != bundle.bundle_id
    ):
        raise StrictStage3Error(
            "Stage 2 review result does not approve the exact frozen bundle"
        )
    observed_bundle_sha256 = sha256_file(bundle_path)
    if (
        review.reviewed_bundle_sha256 != observed_bundle_sha256
        or review.approved_bundle_sha256 != observed_bundle_sha256
    ):
        raise StrictStage3Error(
            "Stage 2 review result does not bind the exact frozen bundle hash"
        )

    return (
        bundle,
        review,
        resolved[CodeDesignArtifactRole.PROTOCOL_ACTION_MANIFEST],
        resolved[CodeDesignArtifactRole.TRANSLATION_TRACE],
        resolved[CodeDesignArtifactRole.DEVICE_SOP],
    )


def _extract_device_block(device_bytes: bytes, block_id: str) -> bytes:
    escaped = re.escape(block_id.encode("ascii"))
    pattern = re.compile(
        rb"<!-- ACTION_BEGIN "
        + escaped
        + rb" -->\r?\n.*?<!-- ACTION_END "
        + escaped
        + rb" -->\r?\n?",
        re.DOTALL,
    )
    matches = list(pattern.finditer(device_bytes))
    if len(matches) != 1:
        raise StrictStage3Error(
            f"device SOP must contain exactly one block {block_id}"
        )
    return matches[0].group(0)


def _expected_device_block(action: object) -> tuple[str, bytes]:
    """Independently reconstruct the canonical Stage 2 action block."""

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


def _extract_manual_sop_steps(manual_sop_bytes: bytes) -> dict[str, bytes]:
    """Recompute the exact Stage 2 step byte slices independently."""

    try:
        text = manual_sop_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StrictStage3Error("bound manual SOP must be UTF-8") from exc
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
            raise StrictStage3Error(f"bound manual SOP repeats step id {step_id}")
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        steps[step_id] = text[heading.start() : end].encode("utf-8")
    if not steps:
        raise StrictStage3Error("bound manual SOP has no strict actionable steps")
    return steps


def validate_stage2_chain(
    *,
    workspace: Path,
    manifest_path: Path,
    trace_path: Path,
    device_sop_path: Path,
    workflow_id: str,
) -> tuple[ProtocolActionManifestV2, TranslationTraceV2]:
    """Validate the full frozen hash chain before generating any script."""

    try:
        manifest = ProtocolActionManifestV2.model_validate(_load_json(manifest_path))
        trace = TranslationTraceV2.model_validate(_load_json(trace_path))
    except Exception as exc:
        if isinstance(exc, StrictStage3Error):
            raise
        raise StrictStage3Error(f"strict Stage 2 contract failed: {exc}") from exc
    if trace.protocol_action_manifest_sha256 != sha256_file(manifest_path):
        raise StrictStage3Error("Stage 2 action manifest hash mismatch")
    if trace.device_sop_sha256 != sha256_file(device_sop_path):
        raise StrictStage3Error("Stage 2 device SOP hash mismatch")
    if (
        trace.protocol_parameter_manifest_sha256
        != manifest.protocol_parameter_manifest.sha256
        or trace.manual_sop_sha256 != manifest.manual_sop.sha256
        or trace.protocol_parameter_semantic_snapshot_sha256
        != manifest.protocol_parameter_semantic_snapshot_sha256
    ):
        raise StrictStage3Error(
            "Stage 2 upstream parameter/manual/semantic hash mismatch"
        )
    for artifact in (
        manifest.stage1_bundle,
        manifest.stage1_review_result,
        manifest.protocol_parameter_manifest,
        manifest.manual_sop,
        manifest.hardware_binding,
        manifest.action_draft,
    ):
        _verify_bound_artifact(workspace, artifact)

    try:
        parameter_payload = _load_json(
            _workspace_file(workspace, manifest.protocol_parameter_manifest.path)
        )
        parameter = ProtocolParameterManifest.model_validate(parameter_payload)
        normalized_parameter_payload = parameter.model_dump(mode="json")
        validate_pca_manual_only_parameter_policy(normalized_parameter_payload)
        binding = AlphaToolHardwareBindingV2.model_validate(
            _load_json(_workspace_file(workspace, manifest.hardware_binding.path))
        )
        draft = ProtocolActionDraftV2.model_validate(
            _load_json(_workspace_file(workspace, manifest.action_draft.path))
        )
    except Exception as exc:
        if isinstance(exc, StrictStage3Error):
            raise
        raise StrictStage3Error(f"bound Stage 2 source contract failed: {exc}") from exc
    if parameter.status != "ready" or parameter.workflow_type != "PCA_ASSEMBLY_V1":
        raise StrictStage3Error("bound parameter manifest is not ready PCA_ASSEMBLY_V1")
    if parameter.workflow_id != workflow_id:
        raise StrictStage3Error("Stage 2 bundle workflow_id mismatch")
    if draft.protocol_parameter_manifest_sha256 != manifest.protocol_parameter_manifest.sha256:
        raise StrictStage3Error("bound action draft parameter-manifest hash mismatch")
    if draft.manual_sop_sha256 != manifest.manual_sop.sha256:
        raise StrictStage3Error("bound action draft manual-SOP hash mismatch")
    if draft.hardware_binding_sha256 != manifest.hardware_binding.sha256:
        raise StrictStage3Error("bound action draft hardware-binding hash mismatch")
    if [item.model_dump(mode="json") for item in binding.resources] != [
        item.model_dump(mode="json") for item in manifest.resources
    ]:
        raise StrictStage3Error("action manifest resources differ from confirmed binding")
    if [item.model_dump(mode="json") for item in binding.well_inventory] != [
        item.model_dump(mode="json") for item in manifest.well_inventory
    ]:
        raise StrictStage3Error(
            "action manifest well inventory differs from confirmed binding"
        )
    if [item.model_dump(mode="json") for item in binding.resume_checkpoints] != [
        item.model_dump(mode="json") for item in manifest.resume_checkpoints
    ]:
        raise StrictStage3Error(
            "action manifest resume checkpoints differ from confirmed binding"
        )
    if [item.model_dump(mode="json") for item in draft.actions] != [
        item.model_dump(mode="json") for item in manifest.actions
    ]:
        raise StrictStage3Error("action manifest actions differ from confirmed draft")

    manual_path = _workspace_file(workspace, manifest.manual_sop.path)
    observed_steps = _extract_manual_sop_steps(manual_path.read_bytes())
    try:
        observed_semantic_sha256 = validate_manual_sop_semantic_snapshot(
            normalized_parameter_payload, manual_path.read_bytes()
        )
        validate_pca_manual_only_step_content(observed_steps)
        validate_t7e1_correction_pause_policy(
            normalized_parameter_payload,
            list(observed_steps),
            manifest.actions,
        )
    except Exception as exc:
        raise StrictStage3Error(
            f"bound manual SOP semantic contract failed: {exc}"
        ) from exc
    if (
        observed_semantic_sha256
        != manifest.protocol_parameter_semantic_snapshot_sha256
    ):
        raise StrictStage3Error("action manifest parameter semantic snapshot mismatch")
    declared_steps = {
        item.step_id: item.content_sha256 for item in manifest.manual_sop_steps
    }
    if set(observed_steps) != set(declared_steps):
        raise StrictStage3Error("action manifest manual-step set differs from manual SOP")
    for step_id, content in observed_steps.items():
        if _sha256_bytes(content) != declared_steps[step_id]:
            raise StrictStage3Error(
                f"action manifest manual-step hash mismatch for {step_id}"
            )

    entries = {item.action_id: item for item in trace.entries}
    if set(entries) != {item.action_id for item in manifest.actions}:
        raise StrictStage3Error("translation trace does not cover the exact action set")
    device_bytes = device_sop_path.read_bytes()
    for action in manifest.actions:
        entry = entries[action.action_id]
        expected_block_id, expected_block = _expected_device_block(action)
        if (
            entry.action_type != action.action_type
            or entry.action_sha256 != _action_sha256(action)
            or entry.manual_sop_step_id != action.manual_sop_step_id
            or entry.manual_sop_step_sha256 != action.manual_sop_step_sha256
            or entry.device_sop_block_id != expected_block_id
        ):
            raise StrictStage3Error(f"translation trace mismatch for {action.action_id}")
        block = _extract_device_block(device_bytes, entry.device_sop_block_id)
        if _sha256_bytes(block) != entry.device_sop_block_sha256:
            raise StrictStage3Error(
                f"device SOP action block hash mismatch for {action.action_id}"
            )
        if block != expected_block:
            raise StrictStage3Error(
                f"device SOP action block is not canonical for {action.action_id}"
            )
    return manifest, trace


def _resource_variables(manifest: ProtocolActionManifestV2) -> dict[str, str]:
    return {
        resource.resource_id: f"resource_{index:03d}"
        for index, resource in enumerate(manifest.resources, start=1)
    }


def _render_setup(
    manifest: ProtocolActionManifestV2, variables: dict[str, str]
) -> list[str]:
    resources = manifest.resources
    lines = [
        "import mgi_alphatool as mgi",
        "from mgi_alphatool.app.commands import PauseCommand",
        "from mgi_alphatool.commands.wait import (",
        "    WaitForResumeCommand,",
        "    WaitForResumeParams,",
        ")",
        "",
        f"ACTION_MANIFEST_SHA256 = {manifest.manifest_id!r}",
        "ctx = mgi.init(",
        "    'alphatool',",
        "    pick_up_tip_order='bottom_to_top',",
        "    metadata={",
        "        'protocolName': 'PCA_ASSEMBLY_V1 strict offline export',",
        "        'author': 'AIO_DNA strict-v2 compiler',",
        f"        'actionManifestId': {manifest.manifest_id!r},",
        "        'offlineOnly': True,",
        "    },",
        ")",
        "",
    ]
    for resource in resources:
        variable = variables[resource.resource_id]
        if resource.resource_type == "module":
            lines.append(
                f"{variable} = ctx.load_module({resource.sdk_name!r}, "
                f"{resource.deck_slot!r})"
            )
    for resource in resources:
        variable = variables[resource.resource_id]
        if resource.resource_type == "pipette":
            lines.append(
                f"{variable} = ctx.load_pipette({resource.sdk_name!r}, "
                f"{resource.mount!r})"
            )
    for resource in resources:
        variable = variables[resource.resource_id]
        if resource.resource_type in {"labware", "tiprack"} and resource.deck_slot:
            lines.append(
                f"{variable} = ctx.load_labware({resource.sdk_name!r}, "
                f"{resource.deck_slot!r})"
            )
    for resource in resources:
        variable = variables[resource.resource_id]
        if resource.resource_type == "labware" and resource.parent_resource_id:
            parent = variables[resource.parent_resource_id]
            lines.append(f"{variable} = {parent}.load_labware({resource.sdk_name!r})")
    lines.extend(
        [
            "",
            "def _trace_action(action_id, start_index):",
            "    commands = ctx._Context__commands[start_index:]",
            "    if not commands:",
            "        raise RuntimeError(f'action produced no SDK commands: {action_id}')",
            "    for index, command in enumerate(commands):",
            "        if hasattr(command, 'key'):",
            "            command.key = f'{action_id}:{index}'",
            "",
            "def _normalize_saved_step_names():",
            "    english_names = {",
            "        'thermocycler': 'Thermocycler',",
            "        'heaterShaker': 'Heater-shaker',",
            "        'moveLabware': 'Labware transfer',",
            "    }",
            "    for command in ctx._Context__saved_step_form.values():",
            "        step_type = getattr(command, 'stepType', '')",
            "        if step_type in english_names and hasattr(command, 'stepName'):",
            "            command.stepName = english_names[step_type]",
            "",
        ]
    )
    return lines


def _location_expr(location: object, variables: dict[str, str]) -> str:
    return f"{variables[location.resource_id]}[{location.well!r}]"  # type: ignore[attr-defined]


def _render_action_body(
    action: object,
    variables: dict[str, str],
    resource_by_id: dict[str, HardwareResourceV2],
) -> list[str]:
    if isinstance(action, TransferAction):
        return [
            f"{variables[action.pipette_resource_id]}.transfer(",
            f"    {action.volume_ul!r},",
            f"    source_wells={_location_expr(action.source, variables)},",
            f"    dest_wells={_location_expr(action.destination, variables)},",
            f"    tiprack={variables[action.tiprack_resource_id]},",
            f"    use_new_tip={action.tip_policy!r},",
            f"    aspirate_flow_rate={action.aspirate_flow_rate_ul_s!r},",
            f"    dispense_flow_rate={action.dispense_flow_rate_ul_s!r},",
            ")",
        ]
    if isinstance(action, MixAction):
        return [
            f"{variables[action.pipette_resource_id]}.mix(",
            f"    repetitions={action.repetitions!r},",
            f"    volume={action.volume_ul!r},",
            f"    wells={_location_expr(action.location, variables)},",
            f"    tiprack={variables[action.tiprack_resource_id]},",
            f"    use_new_tip={action.tip_policy!r},",
            f"    aspirate_flow_rate={action.aspirate_flow_rate_ul_s!r},",
            f"    dispense_flow_rate={action.dispense_flow_rate_ul_s!r},",
            ")",
        ]
    if isinstance(action, ThermocycleAction):
        module = variables[action.module_resource_id]
        lines: list[str] = []
        if action.lid_action_before == "close":
            lines.append(f"{module}.close_lid()")
        lines.extend(
            [
                f"{module}.set_lid_temp({action.lid_temperature_c!r}, wait_for_temp=True)",
                f"{module}.run(",
                "    steps=[",
                *[
                    "        {"
                    f"'celsius': {segment.temperature_c!r}, "
                    f"'seconds': {segment.hold_seconds!r}"
                    "},"
                    for segment in action.profile
                ],
                "    ],",
                f"    cycle={action.cycles!r},",
                f"    volume={action.reaction_volume_ul!r},",
                ")",
            ]
        )
        if action.lid_action_after == "open":
            lines.append(f"{module}.open_lid()")
        return lines
    if isinstance(action, IncubateAction):
        module = variables[action.module_resource_id]
        resource = resource_by_id[action.module_resource_id]
        if resource.sdk_name == "temperatureModuleV2":
            lines = [
                f"{module}.set_temp({action.temperature_c!r}, wait_for_temp=True)",
                f"ctx.pause(seconds={action.duration_seconds!r})",
            ]
        else:
            lines = [
                f"{module}.set_heater({action.temperature_c!r}, wait_for_temp=True)"
            ]
            if action.shaker_rpm is not None:
                lines.append(f"{module}.set_shaker({action.shaker_rpm!r})")
            lines.append(f"ctx.pause(seconds={action.duration_seconds!r})")
        if action.deactivate_after:
            lines.append(f"{module}.disengage()")
        return lines
    if isinstance(action, MagnetAction):
        module = variables[action.module_resource_id]
        if action.engage:
            return [f"{module}.engage(height={action.height_mm!r})"]
        return [f"{module}.disengage()"]
    if isinstance(action, WaitAction):
        return [f"ctx.pause(seconds={action.duration_seconds!r})"]
    if isinstance(action, PauseAction):
        instruction = json.dumps(action.operator_instruction, ensure_ascii=True)
        return [
            f"# Operator instruction: {instruction}",
            "ctx._append_command(WaitForResumeCommand(",
            f"    params=WaitForResumeParams(message={instruction}),",
            "))",
            "ctx._append_saved_step_form(PauseCommand(",
            "    pauseAction='untilResume',",
            f"    pauseMessage={instruction},",
            "))",
        ]
    raise StrictStage3Error(f"unsupported action model: {type(action).__name__}")


def render_alphatool_script(
    manifest: ProtocolActionManifestV2,
    manifest_sha256: str,
) -> tuple[str, dict[str, str]]:
    """Render only whitelisted SDK calls from the validated action union."""

    variables = _resource_variables(manifest)
    resource_by_id = {item.resource_id: item for item in manifest.resources}
    lines = _render_setup(manifest, variables)
    manifest_binding_indexes = [
        index
        for index, line in enumerate(lines)
        if line.startswith("ACTION_MANIFEST_SHA256 = ")
    ]
    if len(manifest_binding_indexes) != 1:
        raise StrictStage3Error("generated setup lost its action-manifest binding")
    lines[manifest_binding_indexes[0]] = (
        f"ACTION_MANIFEST_SHA256 = {manifest_sha256!r}"
    )
    block_hashes: dict[str, str] = {}
    for action in manifest.actions:
        action_hash = _action_sha256(action)
        block_lines = [
            f"# ACTION_BEGIN {action.action_id} {action_hash}",
            "_action_start = len(ctx._Context__commands)",
            *_render_action_body(action, variables, resource_by_id),
            f"_trace_action({action.action_id!r}, _action_start)",
            f"# ACTION_END {action.action_id}",
        ]
        block = "\n".join(block_lines) + "\n"
        block_hashes[action.action_id] = _sha256_bytes(block.encode("utf-8"))
        lines.extend(["", *block_lines])
    lines.extend(["", "_normalize_saved_step_names()", ""])
    return "\n".join(lines), block_hashes


def validate_generated_script(
    script_text: str,
    manifest: ProtocolActionManifestV2,
    manifest_sha256: str,
) -> dict[str, Any]:
    """Perform a strict AST and action-block preflight before SDK execution."""

    errors: list[str] = []
    try:
        tree = ast.parse(script_text)
    except SyntaxError as exc:
        return {"status": "failed", "errors": [f"syntax error: {exc}"]}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for name in node.names:
                root = name.name.split(".", 1)[0]
                if root != "mgi_alphatool":
                    errors.append(f"unexpected import: {name.name}")
                if root in _BANNED_IMPORT_ROOTS:
                    errors.append(f"network import forbidden: {name.name}")
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".", 1)[0]
            if root != "mgi_alphatool":
                errors.append(f"unexpected from-import: {node.module}")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in _BANNED_CALL_NAMES:
                errors.append(f"forbidden call: {node.func.id}")
    if manifest_sha256 not in script_text:
        errors.append("script does not bind the action manifest hash")
    for action in manifest.actions:
        begin = f"# ACTION_BEGIN {action.action_id} {_action_sha256(action)}"
        end = f"# ACTION_END {action.action_id}"
        if script_text.count(begin) != 1 or script_text.count(end) != 1:
            errors.append(f"script action block mismatch: {action.action_id}")
    return {
        "schema_version": "strict_alphatool_static_validation.v2",
        "status": "pass" if not errors else "failed",
        "network_capability": "forbidden",
        "errors": errors,
        "checks": [
            "python_ast",
            "imports_allowlisted",
            "network_imports_forbidden",
            "dynamic_code_and_file_reads_forbidden",
            "action_manifest_hash_bound",
            "every_action_has_one_script_block",
        ],
    }


def _network_guard_source() -> str:
    return """import http.client
import os
import socket
import urllib.request

_marker = os.environ.get('AIO_NETWORK_ATTEMPT_MARKER', '')
def _blocked(*args, **kwargs):
    if _marker:
        with open(_marker, 'w', encoding='utf-8') as handle:
            handle.write('blocked')
    raise RuntimeError('network access is forbidden in AlphaTool offline dry-run')

socket.create_connection = _blocked
socket.getaddrinfo = _blocked
socket.gethostbyname = _blocked
socket.gethostbyname_ex = _blocked
socket.getnameinfo = _blocked
socket.socket.connect = _blocked
socket.socket.connect_ex = _blocked
socket.socket.send = _blocked
socket.socket.sendall = _blocked
socket.socket.sendto = _blocked
urllib.request.urlopen = _blocked
http.client.HTTPConnection.connect = _blocked
http.client.HTTPSConnection.connect = _blocked
"""


def _vendor_cli_wrapper_source() -> str:
    """Return the trusted wrapper that binds CLI execution to one SDK import."""

    return """import json
import runpy
import sys
from pathlib import Path

expected_root = Path(sys.argv[1]).resolve(strict=True)
provenance_path = Path(sys.argv[2])
script_path = Path(sys.argv[3]).resolve(strict=True)
output_path = Path(sys.argv[4]).resolve(strict=False)
provenance = {
    'schema_version': 'strict_alphatool_sdk_import_provenance.v1',
    'status': 'failed',
}
try:
    import mgi_alphatool

    module_file_value = getattr(mgi_alphatool, '__file__', None)
    if not module_file_value:
        raise RuntimeError('mgi_alphatool.__file__ is missing')
    module_file = Path(module_file_value).resolve(strict=True)
    relative_file = module_file.relative_to(expected_root)
    if not relative_file.parts or relative_file.parts[0] != 'mgi_alphatool':
        raise RuntimeError('mgi_alphatool was not imported from the pinned package tree')
    provenance.update({
        'status': 'pass',
        'expected_vendor_import_root': str(expected_root),
        'observed_module_file': str(module_file),
        'module_relative_path': relative_file.as_posix(),
    })
except Exception as exc:
    provenance['error'] = str(exc)
    provenance_path.write_text(
        json.dumps(provenance, ensure_ascii=False, sort_keys=True),
        encoding='utf-8',
    )
    raise

provenance_path.write_text(
    json.dumps(provenance, ensure_ascii=False, sort_keys=True),
    encoding='utf-8',
)
sys.argv = [
    'mgi_alphatool.cli',
    '-i',
    str(script_path),
    '-o',
    str(output_path),
]
runpy.run_module('mgi_alphatool.cli', run_name='__main__')
"""


def _sdk_import_provenance_report(
    provenance_path: Path,
    vendor_import_root: Path,
) -> dict[str, Any]:
    """Validate the child process' positive SDK-origin proof fail closed."""

    base = {
        "schema_version": "strict_alphatool_sdk_import_provenance.v1",
        "status": "failed",
    }
    try:
        payload = json.loads(provenance_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("provenance payload is not an object")
        expected_root = vendor_import_root.resolve(strict=True)
        declared_root = Path(str(payload.get("expected_vendor_import_root") or ""))
        if declared_root.resolve(strict=True) != expected_root:
            raise ValueError("reported SDK import root differs from the fresh extraction")
        observed_file = Path(str(payload.get("observed_module_file") or "")).resolve(
            strict=True
        )
        relative_file = observed_file.relative_to(expected_root)
        if not relative_file.parts or relative_file.parts[0] != "mgi_alphatool":
            raise ValueError("SDK module file is outside the pinned package directory")
        if payload.get("status") != "pass":
            raise ValueError(str(payload.get("error") or "SDK import provenance failed"))
        if payload.get("module_relative_path") != relative_file.as_posix():
            raise ValueError("reported SDK module relative path is inconsistent")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        return {**base, "error": f"SDK import provenance validation failed: {exc}"}
    return {
        **base,
        "status": "pass",
        "expected_vendor_import_root": str(expected_root),
        "observed_module_file": str(observed_file),
        "module_relative_path": relative_file.as_posix(),
        "observed_module_sha256": sha256_file(observed_file),
    }


def run_vendor_offline_export(
    *,
    script_path: Path,
    output_path: Path,
    vendor_import_root: Path,
    timeout_seconds: int = 60,
) -> dict[str, Any]:
    """Execute the vendored CLI with all socket connects blocked and observed."""

    if not vendor_import_root.is_dir():
        return {
            "status": "failed",
            "network_attempted": False,
            "error": f"vendored AlphaTool SDK import root is missing: {vendor_import_root}",
            "sdk_import_provenance": {
                "schema_version": "strict_alphatool_sdk_import_provenance.v1",
                "status": "failed",
                "error": "vendored SDK import root is missing",
            },
        }
    vendor_import_root = vendor_import_root.resolve(strict=True)
    script_path = script_path.resolve(strict=True)
    output_path = output_path.resolve(strict=False)
    with tempfile.TemporaryDirectory(prefix="aio_alphatool_offline_") as temp_name:
        guard_dir = Path(temp_name)
        trusted_cwd = guard_dir / "cwd"
        trusted_cwd.mkdir()
        (guard_dir / "sitecustomize.py").write_text(
            _network_guard_source(), encoding="utf-8"
        )
        marker = guard_dir / "network_attempted"
        provenance_path = guard_dir / "sdk_import_provenance.json"
        environment = os.environ.copy()
        environment["PYTHONPATH"] = os.pathsep.join(
            [str(guard_dir), str(vendor_import_root)]
        )
        environment["AIO_NETWORK_ATTEMPT_MARKER"] = str(marker)
        environment["PYTHONNOUSERSITE"] = "1"
        environment["PYTHONSAFEPATH"] = "1"
        environment.pop("PYTHONHOME", None)
        for name in tuple(environment):
            if name.upper().endswith("_PROXY"):
                environment.pop(name, None)
        try:
            completed = subprocess.run(
                [
                    sys.executable,
                    "-P",
                    "-s",
                    "-c",
                    _vendor_cli_wrapper_source(),
                    str(vendor_import_root),
                    str(provenance_path),
                    str(script_path),
                    str(output_path),
                ],
                cwd=trusted_cwd,
                env=environment,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "status": "failed",
                "network_attempted": marker.exists(),
                "error": str(exc),
                "sdk_import_provenance": _sdk_import_provenance_report(
                    provenance_path, vendor_import_root
                ),
            }
        network_attempted = marker.exists()
        provenance = _sdk_import_provenance_report(
            provenance_path, vendor_import_root
        )
        success = (
            completed.returncode == 0
            and not network_attempted
            and provenance.get("status") == "pass"
            and output_path.is_file()
            and output_path.stat().st_size > 0
            and "Successfully exported protocol" in completed.stdout
            and "Traceback" not in completed.stderr
        )
        return {
            "schema_version": "strict_alphatool_dry_run.v2",
            "status": "pass" if success else "failed",
            "network_attempted": network_attempted,
            "command": "python -P -s trusted-wrapper -> mgi_alphatool.cli (offline guarded)",
            "trusted_temporary_cwd": True,
            "sdk_import_provenance": provenance,
            "returncode": completed.returncode,
            "stdout": completed.stdout[-4000:],
            "stderr": completed.stderr[-4000:],
            "error": "" if success else "vendored SDK dry-run/export did not pass",
        }


def _command_hash(command: object) -> str:
    return _sha256_bytes(_canonical_json_bytes(command))


def build_export_trace(
    *,
    manifest: ProtocolActionManifestV2,
    manifest_sha256: str,
    translation_trace_sha256: str,
    script_sha256: str,
    output_protocol_path: Path,
    block_hashes: dict[str, str],
) -> AlphaToolExportTraceV2:
    payload = _load_json(output_protocol_path)
    commands = payload.get("commands")
    if not isinstance(commands, list) or not commands:
        raise StrictStage3Error("vendor output_protocol.json has no commands")
    entries: list[ExportTraceEntry] = []
    claimed_indexes: set[int] = set()
    for action in manifest.actions:
        indexes = [
            index
            for index, command in enumerate(commands)
            if isinstance(command, dict)
            and str(command.get("key") or "").startswith(action.action_id + ":")
        ]
        if not indexes:
            raise StrictStage3Error(
                f"vendor output lost the command trace for {action.action_id}"
            )
        if isinstance(action, PauseAction):
            if len(indexes) != 1:
                raise StrictStage3Error(
                    f"pause action emitted an unexpected command count: {action.action_id}"
                )
            pause_command = commands[indexes[0]]
            pause_params = (
                pause_command.get("params")
                if isinstance(pause_command, dict)
                else None
            )
            if (
                not isinstance(pause_command, dict)
                or pause_command.get("commandType") != "waitForResume"
                or not isinstance(pause_params, dict)
                or pause_params.get("message") != action.operator_instruction
            ):
                raise StrictStage3Error(
                    f"pause instruction was not preserved exactly: {action.action_id}"
                )
        if isinstance(action, ThermocycleAction):
            if action.lid_action_before == "close":
                close_index = min(indexes) - 1
                if (
                    close_index < 0
                    or not isinstance(commands[close_index], dict)
                    or commands[close_index].get("commandType")
                    != "thermocycler/closeLid"
                ):
                    raise StrictStage3Error(
                        f"vendor output lost the close-lid trace for {action.action_id}"
                    )
                indexes.append(close_index)
            if action.lid_action_after == "open":
                open_index = max(indexes) + 1
                if (
                    open_index >= len(commands)
                    or not isinstance(commands[open_index], dict)
                    or commands[open_index].get("commandType")
                    != "thermocycler/openLid"
                ):
                    raise StrictStage3Error(
                        f"vendor output lost the open-lid trace for {action.action_id}"
                    )
                indexes.append(open_index)
        indexes = sorted(indexes)
        overlap = claimed_indexes.intersection(indexes)
        if overlap:
            raise StrictStage3Error(
                f"vendor output command trace overlaps for {action.action_id}"
            )
        claimed_indexes.update(indexes)
        entries.append(
            ExportTraceEntry(
                action_id=action.action_id,
                action_sha256=_action_sha256(action),
                script_block_sha256=block_hashes[action.action_id],
                output_command_indexes=indexes,
                output_command_sha256=[_command_hash(commands[index]) for index in indexes],
            )
        )
    return AlphaToolExportTraceV2(
        schema_version="alphatool_export_trace.v2",
        workflow_type="PCA_ASSEMBLY_V1",
        status="validated",
        protocol_action_manifest_sha256=manifest_sha256,
        translation_trace_sha256=translation_trace_sha256,
        script_sha256=script_sha256,
        output_protocol_sha256=sha256_file(output_protocol_path),
        entries=entries,
    )


def _next_version(output_dir: Path) -> int:
    versions: list[int] = []
    if not output_dir.exists():
        return 1
    for path in output_dir.iterdir():
        match = re.search(r"_v([0-9]{3})(?:\.|$)", path.name)
        if match:
            versions.append(int(match.group(1)))
    return (max(versions) + 1) if versions else 1


def _default_vendor_wheel() -> Path:
    return (
        Path(__file__).resolve().parent
        / "vendor"
        / "mgi_alphatool-1.4.11-py3-none-any.whl"
    )


def _extract_vendor_wheel(wheel_path: Path, vendor_dir: Path) -> Path:
    """Extract one fresh SDK tree without trusting a persistent cache."""

    digest = sha256_file(wheel_path).split(":", 1)[1]
    vendor_dir.mkdir(parents=True, exist_ok=True)
    import_root = Path(
        tempfile.mkdtemp(prefix=f"sdk_{digest[:16]}_", dir=vendor_dir)
    )
    try:
        with zipfile.ZipFile(wheel_path) as archive:
            normalized_members: set[str] = set()
            for member in archive.infolist():
                member_path = Path(member.filename)
                if member_path.is_absolute() or ".." in member_path.parts:
                    raise StrictStage3Error("vendored wheel contains an unsafe path")
                normalized = member_path.as_posix().rstrip("/")
                if normalized and normalized in normalized_members:
                    raise StrictStage3Error(
                        "vendored wheel contains duplicate archive paths"
                    )
                if normalized:
                    normalized_members.add(normalized)
                unix_mode = member.external_attr >> 16
                if unix_mode and stat.S_ISLNK(unix_mode):
                    raise StrictStage3Error(
                        "vendored wheel contains a forbidden symbolic link"
                    )
            archive.extractall(import_root)
    except StrictStage3Error:
        shutil.rmtree(import_root, ignore_errors=True)
        raise
    except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
        shutil.rmtree(import_root, ignore_errors=True)
        raise StrictStage3Error(f"vendored AlphaTool wheel is invalid: {exc}") from exc
    extracted = list(import_root.rglob("*"))
    if any(path.is_symlink() for path in extracted):
        shutil.rmtree(import_root, ignore_errors=True)
        raise StrictStage3Error("vendored SDK extraction contains a symbolic link")
    if not (import_root / "mgi_alphatool" / "__init__.py").is_file():
        shutil.rmtree(import_root, ignore_errors=True)
        raise StrictStage3Error("vendored wheel does not contain mgi_alphatool")
    return import_root


def build_strict_stage3(
    *,
    workspace: Path,
    stage2_bundle: str | Path,
    stage2_review_result: str | Path,
    output_dir: str | Path = "output/strict_v2/stage3",
    vendor_wheel: str | Path | None = None,
) -> dict[str, Any]:
    """Build a versioned offline bundle; return only after every gate passes."""

    if not all(
        _flag_enabled(flag)
        for flag in (
            DEVICE_SOP_ENABLED,
            ALPHATOOL_EXPORT_ENABLED,
            VERIFIED_RECEIPTS_ENABLED,
        )
    ):
        raise StrictStage3Error(
            "strict Stage 3 requires LAB_AUTOMATION_DEVICE_SOP_ENABLED=true, "
            "LAB_AUTOMATION_ALPHATOOL_EXPORT_ENABLED=true, and "
            "LAB_AUTOMATION_VERIFIED_CONFIRMATION_RECEIPTS_ENABLED=true"
        )
    workspace = workspace.resolve(strict=True)
    stage2_bundle_path = _workspace_file(workspace, stage2_bundle)
    stage2_review_path = _workspace_file(workspace, stage2_review_result)
    (
        source_bundle,
        source_review,
        manifest_path,
        trace_path,
        device_path,
    ) = validate_stage2_approval(
        workspace=workspace,
        bundle_path=stage2_bundle_path,
        review_path=stage2_review_path,
    )
    output_path = _workspace_output_dir(workspace, output_dir)
    output_path.mkdir(parents=True, exist_ok=True)
    source_wheel = (
        _workspace_output_dir(workspace, vendor_wheel)
        if vendor_wheel is not None
        else _default_vendor_wheel().resolve(strict=True)
    )

    manifest, _trace = validate_stage2_chain(
        workspace=workspace,
        manifest_path=manifest_path,
        trace_path=trace_path,
        device_sop_path=device_path,
        workflow_id=source_bundle.workflow_id,
    )
    version = _next_version(output_path)
    suffix = f"v{version:03d}"
    script_path = output_path / f"pca_alphatool_{suffix}.py"
    output_protocol_path = output_path / f"output_protocol_{suffix}.json"
    static_path = output_path / f"static_validation_{suffix}.json"
    dry_run_path = output_path / f"dry_run_{suffix}.json"
    export_trace_path = output_path / f"alphatool_export_trace_{suffix}.json"
    bundle_path = output_path / f"alphatool_offline_bundle_{suffix}.json"
    failure_path = output_path / f"strict_stage3_failure_{suffix}.json"

    for candidate in (
        script_path,
        output_protocol_path,
        static_path,
        dry_run_path,
        export_trace_path,
        bundle_path,
        failure_path,
    ):
        if candidate.is_symlink():
            raise StrictStage3Error(
                f"refusing to overwrite output symlink: {candidate}"
            )

    manifest_hash = sha256_file(manifest_path)
    script_text, block_hashes = render_alphatool_script(manifest, manifest_hash)
    _write_bytes(script_path, script_text.encode("utf-8"))
    static_report = validate_generated_script(script_text, manifest, manifest_hash)
    _write_bytes(static_path, _canonical_json_bytes(static_report))
    if static_report.get("status") != "pass":
        failure = {
            "schema_version": "strict_stage3_failure.v2",
            "workflow_type": "PCA_ASSEMBLY_V1",
            "exportable": False,
            "publication_status": "unpublished",
            "network_attempted": False,
            "failed_gate": "static_validation",
            "details": static_report,
        }
        _write_bytes(failure_path, _canonical_json_bytes(failure))
        raise StrictStage3Error("strict Stage 3 static validation failed", failure)

    if not source_wheel.is_file():
        dry_run_report = {
            "schema_version": "strict_alphatool_dry_run.v2",
            "status": "failed",
            "network_attempted": False,
            "error": f"vendored AlphaTool SDK is missing: {source_wheel}",
        }
    elif sha256_file(source_wheel) != PINNED_VENDOR_SDK_SHA256:
        dry_run_report = {
            "schema_version": "strict_alphatool_dry_run.v2",
            "status": "failed",
            "network_attempted": False,
            "error": "vendored AlphaTool SDK hash does not match the pinned build",
            "expected_sha256": PINNED_VENDOR_SDK_SHA256,
            "observed_sha256": sha256_file(source_wheel),
        }
    else:
        vendor_dir = output_path / "vendor"
        if vendor_dir.is_symlink():
            raise StrictStage3Error(
                f"refusing to use vendored SDK output symlink: {vendor_dir}"
            )
        vendor_dir.mkdir(parents=True, exist_ok=True)
        try:
            vendor_dir.resolve(strict=True).relative_to(workspace)
        except (OSError, ValueError) as exc:
            raise StrictStage3Error(
                "vendored SDK output directory escapes workspace"
            ) from exc
        bundled_wheel = vendor_dir / source_wheel.name
        if bundled_wheel.is_symlink():
            raise StrictStage3Error(
                f"refusing to overwrite vendored SDK symlink: {bundled_wheel}"
            )
        if not bundled_wheel.exists() or sha256_file(bundled_wheel) != sha256_file(
            source_wheel
        ):
            shutil.copyfile(source_wheel, bundled_wheel)
        # Execute from a fresh temporary extraction.  A workspace cache must
        # never substitute code for the pinned wheel recorded in the bundle.
        with tempfile.TemporaryDirectory(prefix="aio_alphatool_sdk_") as sdk_temp:
            vendor_import_root = _extract_vendor_wheel(
                bundled_wheel, Path(sdk_temp)
            )
            dry_run_report = run_vendor_offline_export(
                script_path=script_path,
                output_path=output_protocol_path,
                vendor_import_root=vendor_import_root,
            )
    _write_bytes(dry_run_path, _canonical_json_bytes(dry_run_report))
    if dry_run_report.get("status") != "pass" or dry_run_report.get(
        "network_attempted"
    ):
        failure = {
            "schema_version": "strict_stage3_failure.v2",
            "workflow_type": "PCA_ASSEMBLY_V1",
            "exportable": False,
            "publication_status": "unpublished",
            "network_attempted": bool(dry_run_report.get("network_attempted")),
            "failed_gate": "offline_vendor_dry_run",
            "details": dry_run_report,
        }
        _write_bytes(failure_path, _canonical_json_bytes(failure))
        raise StrictStage3Error("strict Stage 3 offline dry-run failed", failure)

    export_trace = build_export_trace(
        manifest=manifest,
        manifest_sha256=manifest_hash,
        translation_trace_sha256=sha256_file(trace_path),
        script_sha256=sha256_file(script_path),
        output_protocol_path=output_protocol_path,
        block_hashes=block_hashes,
    )
    _write_bytes(
        export_trace_path,
        _canonical_json_bytes(export_trace.model_dump(mode="json", exclude_none=False)),
    )
    bundled_wheel = output_path / "vendor" / source_wheel.name
    bundle_seed = (
        sha256_file(stage2_bundle_path)
        + sha256_file(stage2_review_path)
        + manifest_hash
        + sha256_file(trace_path)
        + sha256_file(device_path)
        + sha256_file(script_path)
        + sha256_file(output_protocol_path)
    ).encode("ascii")
    bundle = AlphaToolOfflineBundleV2(
        schema_version="alphatool_offline_bundle.v2",
        workflow_type="PCA_ASSEMBLY_V1",
        workflow_id=source_bundle.workflow_id,
        bundle_id="pca_offline_" + hashlib.sha256(bundle_seed).hexdigest()[:24],
        exportable=True,
        offline_only=True,
        network_attempted=False,
        publication_status="unpublished",
        reviewer_provenance="api_verified_required",
        source_stage=CodeDesignStage.STAGE2_MANUAL_TO_DEVICE_SOP.value,
        stage2_bundle_id=source_bundle.bundle_id,
        stage2_bundle_sha256=sha256_file(stage2_bundle_path),
        stage2_reviewer_run_id=str(source_review.reviewer_run_id),
        stage2_bundle=_artifact(
            stage2_bundle_path, "stage_bundle_manifest", workspace
        ),
        stage2_review_result=_artifact(
            stage2_review_path, "review_result", workspace
        ),
        vendor_sdk_sha256=sha256_file(bundled_wheel),
        vendor_sdk=_artifact(bundled_wheel, "vendor_sdk", workspace),
        protocol_action_manifest=_artifact(
            manifest_path, "protocol_action_manifest", workspace
        ),
        translation_trace=_artifact(trace_path, "translation_trace", workspace),
        device_sop=_artifact(device_path, "device_sop", workspace),
        script=_artifact(script_path, "alphatool_script", workspace),
        output_protocol=_artifact(
            output_protocol_path, "output_protocol_json", workspace
        ),
        export_trace=_artifact(export_trace_path, "export_trace", workspace),
        static_validation_report=_artifact(
            static_path, "validation_report", workspace
        ),
        dry_run_report=_artifact(dry_run_path, "validation_report", workspace),
    )
    _write_bytes(
        bundle_path,
        _canonical_json_bytes(bundle.model_dump(mode="json", exclude_none=False)),
    )
    result = {
        "schema_version": "strict_stage3_build_result.v2",
        "workflow_type": "PCA_ASSEMBLY_V1",
        "status": "success",
        # This is the machine-readable validator signal consumed by the shared
        # review-evidence gate.  ``status=success`` describes the builder as a
        # whole; it must not be the only indication that the two independent
        # validation reports passed.
        "validation_status": "pass",
        "validator_pass": True,
        "exportable": True,
        "offline_only": True,
        "network_attempted": False,
        "publication_status": "unpublished",
        "reviewer_provenance": "api_verified_required",
        "workflow_id": source_bundle.workflow_id,
        "source_stage": CodeDesignStage.STAGE2_MANUAL_TO_DEVICE_SOP.value,
        "stage2_bundle_id": source_bundle.bundle_id,
        "stage2_bundle_sha256": sha256_file(stage2_bundle_path),
        "stage2_reviewer_run_id": source_review.reviewer_run_id,
        "bundle": _artifact(bundle_path, "offline_bundle", workspace).model_dump(
            mode="json"
        ),
        "script": bundle.script.model_dump(mode="json"),
        "output_protocol": bundle.output_protocol.model_dump(mode="json"),
        "export_trace": bundle.export_trace.model_dump(mode="json"),
        "static_validation_report": bundle.static_validation_report.model_dump(
            mode="json"
        ),
        "dry_run_report": bundle.dry_run_report.model_dump(mode="json"),
        "vendor_sdk": bundle.vendor_sdk.model_dump(mode="json"),
    }
    interaction, binding = _review_interaction()
    result["next_review"] = {
        "tool": "request_expert_review",
        "review_type": interaction["review_type"],
        "summary": interaction["summary"],
        "reasoning": interaction["reasoning"],
        "data": {
            **result,
            "decision": "requires_review",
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
    return result


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build the strict PCA AlphaTool offline bundle.",
        allow_abbrev=False,
    )
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--stage2-bundle", required=True)
    parser.add_argument("--stage2-review-result", required=True)
    parser.add_argument("--output-dir", default="output/strict_v2/stage3")
    parser.add_argument("--vendor-wheel")
    return parser


def main() -> int:
    args = _parser().parse_args()
    try:
        result = build_strict_stage3(
            workspace=args.workspace,
            stage2_bundle=args.stage2_bundle,
            stage2_review_result=args.stage2_review_result,
            output_dir=args.output_dir,
            vendor_wheel=args.vendor_wheel,
        )
    except StrictStage3Error as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        if exc.report:
            print(json.dumps(exc.report, ensure_ascii=False, sort_keys=True), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
