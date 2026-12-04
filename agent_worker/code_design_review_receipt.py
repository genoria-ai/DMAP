"""Persist immutable human approvals for strict code-design stage bundles.

The browser review card is part of an ordinary conversation Run.  Downstream
strict automation, however, requires an independently addressable review Run
whose input and output are artifact-only and hash-bound.  This module bridges
that boundary without asking the language model to manufacture provenance.

Only approved ``sop_review`` and ``device_sop_review`` decisions are supported.
The reviewed bundle and every file it freezes are re-read from the current
session's object-storage prefix before a receipt is written.  Replays are
idempotent; any byte, database, ownership, or provenance conflict fails closed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, NoReturn
from uuid import UUID, uuid5

from sqlalchemy import select

from contracts.code_design import (
    ArtifactBundle,
    CodeDesignArtifactRef,
    ManualSopReviewPayload,
    ProtocolParameterManifest,
    ReviewResult,
    StageInputManifest,
    StageOutputManifest,
    code_design_review_artifact_paths,
)
from contracts.enums import (
    AgentEventType,
    ArtifactVisibility,
    CodeDesignArtifactRole,
    CodeDesignBundleKind,
    CodeDesignCheckStatus,
    CodeDesignContextPolicy,
    CodeDesignRunKind,
    CodeDesignStage,
    ReviewDecision,
)
from contracts.lab_automation import ProtocolActionManifestV2
from infra.config import settings
from infra.database import async_session
from infra.r2_client import get_r2_client
from models.artifact import Artifact
from models.run import Run
from models.run_event import RunEvent
from models.session import Session


_REVIEW_UUID_NAMESPACE = UUID("2665f7d9-572f-4e83-b4e1-e63192eb5275")
_MAX_JSON_BYTES = 16 * 1024 * 1024
_WORKFLOW_TYPE = "PCA_ASSEMBLY_V1"
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_STAGE1_CANONICAL_VALIDATOR = (
    _PROJECT_ROOT
    / "skills"
    / "protocol-to-manual-sop"
    / "validators"
    / "validate_manual_sop.py"
)
_STAGE1_VALIDATOR_TIMEOUT_SECONDS = 60
_MAX_VALIDATOR_DIAGNOSTIC_CHARS = 4000


@dataclass(frozen=True)
class _StageReviewSpec:
    review_type: str
    stage: CodeDesignStage
    producer_skill: str
    bundle_filename: str
    receipt_filename: str
    legacy_bundle_paths: tuple[str, ...]
    legacy_receipt_paths: tuple[str, ...]


_STAGE_REVIEW_SPECS: dict[str, _StageReviewSpec] = {
    "sop_review": _StageReviewSpec(
        review_type="sop_review",
        stage=CodeDesignStage.STAGE1_PROTOCOL_TO_MANUAL_SOP,
        producer_skill="protocol-to-manual-sop",
        bundle_filename="stage1_bundle_manifest.json",
        receipt_filename="stage1_review_result.json",
        legacy_bundle_paths=("stage1_bundle_manifest.json",),
        legacy_receipt_paths=("stage1_review_result.json",),
    ),
    "device_sop_review": _StageReviewSpec(
        review_type="device_sop_review",
        stage=CodeDesignStage.STAGE2_MANUAL_TO_DEVICE_SOP,
        producer_skill="manual-sop-to-device-sop",
        bundle_filename="stage2_bundle_manifest.json",
        receipt_filename="stage2_review_result.json",
        legacy_bundle_paths=(
            "output/strict_v2/stage2/stage2_bundle_manifest.json",
        ),
        legacy_receipt_paths=(
            "output/strict_v2/stage2/stage2_review_result.json",
        ),
    ),
}


class CodeDesignReviewReceiptError(RuntimeError):
    """Stable fail-closed error raised at the review receipt boundary."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class StageReviewReceiptMaterialization:
    """Canonical receipt identities returned to the review node."""

    reviewer_run_id: str
    review_result_path: str
    review_result_sha256: str
    reviewed_bundle_path: str
    reviewed_bundle_sha256: str
    workflow_id: str
    bundle_id: str
    stage: CodeDesignStage
    review_result_artifact: CodeDesignArtifactRef


@dataclass(frozen=True)
class _ParentArtifactProjection:
    """Exact semantic metadata projected onto the browser conversation Run."""

    path: str
    sha256: str
    size_bytes: int
    role: str
    stage: str
    source_tool: str
    content_type: str | None


def _fail(code: str, message: str) -> NoReturn:
    raise CodeDesignReviewReceiptError(code, message)


def _strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _fail("duplicate_json_key", f"duplicate JSON key is not allowed: {key}")
        result[key] = value
    return result


def _load_json_bytes(raw: bytes, *, label: str) -> dict[str, Any]:
    if len(raw) > _MAX_JSON_BYTES:
        _fail("artifact_too_large", f"{label} exceeds {_MAX_JSON_BYTES} bytes")
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_strict_object)
    except CodeDesignReviewReceiptError:
        raise
    except Exception as exc:
        _fail("invalid_json_artifact", f"{label} is not strict UTF-8 JSON: {exc}")
    if not isinstance(payload, dict):
        _fail("invalid_json_artifact", f"{label} JSON root must be an object")
    return payload


def _json_bytes(value: Mapping[str, Any]) -> bytes:
    try:
        return (
            json.dumps(
                value,
                ensure_ascii=False,
                sort_keys=True,
                indent=2,
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        _fail("non_canonical_receipt", f"receipt is not canonical JSON: {exc}")


def _sha256(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _run_stage1_canonical_validator(
    *,
    artifact_bytes: Mapping[str, bytes],
    manual_sop_path: str,
    source_protocol_path: str,
    parameter_manifest_path: str,
    review_payload_path: str,
) -> None:
    """Re-run the trusted Stage 1 validator against the current frozen bytes."""

    validator = _STAGE1_CANONICAL_VALIDATOR
    if not validator.is_file():
        _fail(
            "stage1_canonical_validation_failed",
            f"canonical Stage 1 validator is missing: {validator}",
        )

    normalized_bytes: dict[str, bytes] = {}
    for raw_path, raw in artifact_bytes.items():
        path = _session_relative_path(raw_path)
        content = bytes(raw)
        if path in normalized_bytes and normalized_bytes[path] != content:
            _fail(
                "stage1_canonical_validation_failed",
                "canonical Stage 1 validation inputs conflict at path: "
                f"{path}",
            )
        normalized_bytes[path] = content

    required_paths = {
        "manual SOP": _session_relative_path(manual_sop_path),
        "source protocol": _session_relative_path(source_protocol_path),
        "parameter manifest": _session_relative_path(parameter_manifest_path),
        "review payload": _session_relative_path(review_payload_path),
    }
    missing = [
        label
        for label, path in required_paths.items()
        if path not in normalized_bytes
    ]
    if missing:
        _fail(
            "stage1_canonical_validation_failed",
            "canonical Stage 1 validation inputs are missing: "
            + ", ".join(missing),
        )

    try:
        with tempfile.TemporaryDirectory(prefix="aio-stage1-review-") as tmp:
            workspace = Path(tmp)
            staged: dict[str, Path] = {}
            for path, raw in normalized_bytes.items():
                destination = workspace.joinpath(*PurePosixPath(path).parts)
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(raw)
                staged[path] = destination

            command = [
                sys.executable,
                "-I",
                "-B",
                "-X",
                "utf8",
                str(validator),
                str(staged[required_paths["manual SOP"]]),
                str(staged[required_paths["source protocol"]]),
                str(staged[required_paths["parameter manifest"]]),
                str(staged[required_paths["review payload"]]),
            ]
            completed = subprocess.run(
                command,
                cwd=_PROJECT_ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=_STAGE1_VALIDATOR_TIMEOUT_SECONDS,
            )
    except CodeDesignReviewReceiptError:
        raise
    except subprocess.TimeoutExpired as exc:
        _fail(
            "stage1_canonical_validation_failed",
            "canonical Stage 1 validator timed out after "
            f"{_STAGE1_VALIDATOR_TIMEOUT_SECONDS}s: {exc}",
        )
    except Exception as exc:
        _fail(
            "stage1_canonical_validation_failed",
            f"canonical Stage 1 validator could not run: {exc}",
        )

    if completed.returncode != 0:
        diagnostic = "\n".join(
            part.strip()
            for part in (completed.stdout, completed.stderr)
            if part.strip()
        )
        if len(diagnostic) > _MAX_VALIDATOR_DIAGNOSTIC_CHARS:
            diagnostic = diagnostic[-_MAX_VALIDATOR_DIAGNOSTIC_CHARS:]
        suffix = f": {diagnostic}" if diagnostic else ""
        _fail(
            "stage1_canonical_validation_failed",
            "current Stage 1 manual SOP failed canonical validation" + suffix,
        )


def _session_relative_path(path: str) -> str:
    raw = str(path or "").strip().replace("\\", "/")
    for prefix in ("/home/user/bucket/", "/home/gem/bucket/"):
        if raw.startswith(prefix):
            raw = raw[len(prefix) :]
            break
    pure = PurePosixPath(raw)
    if (
        not raw
        or pure.is_absolute()
        or pure.as_posix() != raw
        or ".." in pure.parts
        or any(part in {"", "."} for part in pure.parts)
    ):
        _fail("workspace_path_escape", f"invalid workspace-relative artifact path: {path}")
    return raw


def _storage_key(*, user_id: UUID, session_id: UUID, path: str) -> str:
    return f"{user_id}/{session_id}/{_session_relative_path(path)}"


async def _r2_try_read(client: Any, key: str) -> bytes | None:
    try:
        response = await asyncio.to_thread(
            client.get_object,
            Bucket=settings.R2_GLOBAL_BUCKET,
            Key=key,
        )
    except Exception as exc:
        error_code = str(
            getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        ).lower()
        if error_code in {"404", "nosuchkey", "notfound"}:
            return None
        _fail("object_storage_read_failed", f"failed to read {key}: {exc}")
    try:
        body = response["Body"]
        raw = await asyncio.to_thread(body.read)
    except Exception as exc:
        _fail("object_storage_read_failed", f"failed to read bytes for {key}: {exc}")
    if not isinstance(raw, (bytes, bytearray)):
        _fail("object_storage_read_failed", f"object {key} returned non-byte content")
    return bytes(raw)


async def _r2_read_required(client: Any, key: str) -> bytes:
    raw = await _r2_try_read(client, key)
    if raw is None:
        _fail("required_artifact_missing", f"required object-storage artifact is missing: {key}")
    return raw


def _object_storage_error_code(exc: Exception) -> str:
    return str(
        getattr(exc, "response", {}).get("Error", {}).get("Code", "")
    ).strip().lower()


def _is_conditional_create_conflict(exc: Exception) -> bool:
    return _object_storage_error_code(exc) in {
        "409",
        "412",
        "conditionalrequestconflict",
        "preconditionfailed",
    }


async def _r2_create_immutable(client: Any, key: str, content: bytes) -> bytes:
    """Create one object exactly once and return the bytes that won the race."""

    try:
        await asyncio.to_thread(
            client.put_object,
            Bucket=settings.R2_GLOBAL_BUCKET,
            Key=key,
            Body=content,
            ContentType="application/json",
            IfNoneMatch="*",
        )
    except Exception as exc:
        if not _is_conditional_create_conflict(exc):
            _fail("object_storage_write_failed", f"failed to create {key}: {exc}")
    observed = await _r2_read_required(client, key)
    return observed


async def _verified_artifact_bytes(
    client: Any,
    *,
    user_id: UUID,
    session_id: UUID,
    artifact: CodeDesignArtifactRef,
) -> bytes:
    path = _session_relative_path(artifact.path)
    if not artifact.sha256 or not artifact.sha256.startswith("sha256:"):
        _fail("unbound_bundle_artifact", f"bundle artifact lacks SHA-256: {path}")
    if artifact.size_bytes is None:
        _fail("unbound_bundle_artifact", f"bundle artifact lacks size_bytes: {path}")
    raw = await _r2_read_required(
        client,
        _storage_key(user_id=user_id, session_id=session_id, path=path),
    )
    if len(raw) != artifact.size_bytes or _sha256(raw) != artifact.sha256:
        _fail("bundle_artifact_hash_mismatch", f"current object bytes do not match bundle: {path}")
    return raw


async def _revalidate_stage1_manual_sop(
    client: Any,
    *,
    user_id: UUID,
    session_id: UUID,
    parameter_manifest: ProtocolParameterManifest,
    review_input_bytes: Mapping[str, bytes],
    manual_sop_ref: CodeDesignArtifactRef,
    source_protocol_ref: CodeDesignArtifactRef,
    parameter_manifest_ref: CodeDesignArtifactRef,
    review_payload_ref: CodeDesignArtifactRef,
    review_payload_raw: bytes,
) -> None:
    """Fetch every canonical-validator input and validate the frozen SOP again."""

    canonical_input_bytes = dict(review_input_bytes)
    payload_path = _session_relative_path(review_payload_ref.path)
    canonical_input_bytes[payload_path] = review_payload_raw
    for source_artifact in parameter_manifest.source_artifacts:
        source_path = _session_relative_path(source_artifact.path)
        source_raw = await _verified_artifact_bytes(
            client,
            user_id=user_id,
            session_id=session_id,
            artifact=source_artifact,
        )
        if (
            source_path in canonical_input_bytes
            and canonical_input_bytes[source_path] != source_raw
        ):
            _fail(
                "stage1_canonical_validation_failed",
                "canonical Stage 1 validation inputs conflict at path: "
                f"{source_path}",
            )
        canonical_input_bytes[source_path] = source_raw

    await asyncio.to_thread(
        _run_stage1_canonical_validator,
        artifact_bytes=canonical_input_bytes,
        manual_sop_path=manual_sop_ref.path,
        source_protocol_path=source_protocol_ref.path,
        parameter_manifest_path=parameter_manifest_ref.path,
        review_payload_path=review_payload_ref.path,
    )


def _validation_status(bundle: ArtifactBundle) -> str:
    output = bundle.output_manifest
    if output is None or not output.validation_results:
        _fail("bundle_validation_missing", "reviewed bundle has no validator result")
    statuses = {result.status for result in output.validation_results}
    if statuses != {CodeDesignCheckStatus.PASS}:
        _fail(
            "bundle_validation_not_passed",
            "reviewed bundle contains a non-passing validator result",
        )
    return CodeDesignCheckStatus.PASS.value


async def _verify_stage1_workflow_type(
    client: Any,
    *,
    user_id: UUID,
    session_id: UUID,
    bundle: ArtifactBundle,
    artifact_bytes: dict[str, bytes],
) -> list[CodeDesignArtifactRef]:
    payload_refs = [
        artifact
        for artifact in bundle.artifacts
        if artifact.role == CodeDesignArtifactRole.REVIEW_PAYLOAD
    ]
    if len(payload_refs) != 1:
        _fail("stage1_review_payload_missing", "Stage 1 bundle requires one review payload")
    payload_ref = payload_refs[0]
    try:
        payload = ManualSopReviewPayload.model_validate(
            _load_json_bytes(
                artifact_bytes[_session_relative_path(payload_ref.path)],
                label="Stage 1 review payload",
            )
        )
    except CodeDesignReviewReceiptError:
        raise
    except Exception as exc:
        _fail("stage1_review_payload_invalid", f"invalid Stage 1 review payload: {exc}")
    if payload.workflow_id != bundle.workflow_id or payload.bundle_id != bundle.bundle_id:
        _fail("stage1_review_payload_mismatch", "Stage 1 review payload identifies another bundle")
    inline_review_payload = (
        bundle.output_manifest.review_payload
        if bundle.output_manifest is not None
        else None
    )
    try:
        inline_payload = ManualSopReviewPayload.model_validate(inline_review_payload)
    except Exception as exc:
        _fail(
            "stage1_inline_review_payload_invalid",
            f"invalid inline Stage 1 review payload: {exc}",
        )
    if inline_payload.model_dump(mode="json") != payload.model_dump(mode="json"):
        _fail(
            "stage1_review_payload_mismatch",
            "Stage 1 review-payload artifact differs from the frozen inline payload",
        )
    shared_roles = {
        CodeDesignArtifactRole.MANUAL_SOP,
        CodeDesignArtifactRole.CONTEXT_HANDOFF,
        CodeDesignArtifactRole.EXPERT_REVIEW_FORM,
        CodeDesignArtifactRole.RUBRIC_JSON,
        CodeDesignArtifactRole.RUBRIC_REPORT,
        CodeDesignArtifactRole.VALIDATION_REPORT,
    }
    bundle_by_role: dict[CodeDesignArtifactRole, CodeDesignArtifactRef] = {}
    payload_by_role: dict[CodeDesignArtifactRole, CodeDesignArtifactRef] = {}
    for role in shared_roles:
        bundle_refs = [
            artifact for artifact in bundle.artifacts if artifact.role == role
        ]
        payload_refs_for_role = [
            artifact for artifact in payload.output_files if artifact.role == role
        ]
        if len(bundle_refs) != 1 or len(payload_refs_for_role) != 1:
            _fail(
                "stage1_review_payload_mismatch",
                "Stage 1 bundle and review payload require exactly one shared "
                f"artifact for role={role.value}",
            )
        if bundle_refs[0].model_dump(mode="json") != (
            payload_refs_for_role[0].model_dump(mode="json")
        ):
            _fail(
                "stage1_review_payload_mismatch",
                "Stage 1 review payload identifies different bytes for role="
                f"{role.value}",
            )
        bundle_by_role[role] = bundle_refs[0]
        payload_by_role[role] = payload_refs_for_role[0]
    if payload.manual_sop_artifact != payload_by_role[
        CodeDesignArtifactRole.MANUAL_SOP
    ]:
        _fail(
            "stage1_review_payload_mismatch",
            "Stage 1 review payload identifies a different manual SOP",
        )
    bundle_validation = (
        bundle.output_manifest.validation_results
        if bundle.output_manifest is not None
        else []
    )
    if [item.model_dump(mode="json") for item in payload.validation_results] != [
        item.model_dump(mode="json") for item in bundle_validation
    ]:
        _fail(
            "stage1_review_payload_mismatch",
            "Stage 1 payload validation results differ from the frozen bundle",
        )
    # The Stage 1 outer bundle freezes generated outputs.  Its canonical review
    # payload additionally binds the source protocol and ready parameter
    # manifest that the reviewer must see.  Re-verify every declared review
    # input against current R2 bytes before adding it to the persisted manifest.
    review_input_refs = [
        artifact
        for artifact in payload.output_files
        if artifact.role != CodeDesignArtifactRole.SESSION_LOG
    ]
    review_input_bytes: dict[str, bytes] = {}
    for artifact in review_input_refs:
        path = _session_relative_path(artifact.path)
        raw = await _verified_artifact_bytes(
            client,
            user_id=user_id,
            session_id=session_id,
            artifact=artifact,
        )
        if path in review_input_bytes and review_input_bytes[path] != raw:
            _fail(
                "stage1_review_input_conflict",
                f"Stage 1 review inputs conflict at path: {path}",
            )
        review_input_bytes[path] = raw
    parameter_refs = [
        artifact
        for artifact in review_input_refs
        if artifact.role == CodeDesignArtifactRole.PROTOCOL_PARAMETER_MANIFEST
    ]
    if len(parameter_refs) != 1:
        _fail("parameter_manifest_missing", "Stage 1 review payload requires one parameter manifest")
    source_protocol_refs = [
        artifact
        for artifact in review_input_refs
        if artifact.role == CodeDesignArtifactRole.SOURCE_PROTOCOL
    ]
    if len(source_protocol_refs) != 1:
        _fail(
            "source_protocol_missing",
            "Stage 1 review payload requires one source protocol",
        )
    validation_ref = bundle_by_role[CodeDesignArtifactRole.VALIDATION_REPORT]
    validation_report = _load_json_bytes(
        artifact_bytes[_session_relative_path(validation_ref.path)],
        label="manual SOP validation report",
    )
    validator_result = validation_report.get("validator")
    payload_alignment = validation_report.get("review_payload_alignment")
    try:
        report_manual_path = _session_relative_path(
            str(validation_report.get("manual_sop") or "")
        )
        report_protocol_path = _session_relative_path(
            str(validation_report.get("source_protocol") or "")
        )
    except CodeDesignReviewReceiptError as exc:
        _fail(
            "stage1_validation_report_invalid",
            f"Stage 1 validation report contains an invalid artifact path: {exc}",
        )
    if (
        validation_report.get("schema_version")
        != "code_design.manual_sop_validation_report.v1"
        or validation_report.get("workflow_id") != bundle.workflow_id
        or validation_report.get("bundle_id") != bundle.bundle_id
        or validation_report.get("stage") != bundle.stage.value
        or validation_report.get("status") != "pass"
        or not isinstance(validator_result, Mapping)
        or validator_result.get("status") != "pass"
        or validator_result.get("exit_code") != 0
        or not isinstance(payload_alignment, Mapping)
        or payload_alignment.get("status") != "pass"
        or payload_alignment.get("error_correction_review")
        != payload.error_correction_review.model_dump(mode="json")
        or report_manual_path
        != _session_relative_path(
            bundle_by_role[CodeDesignArtifactRole.MANUAL_SOP].path
        )
        or report_protocol_path
        != _session_relative_path(source_protocol_refs[0].path)
    ):
        _fail(
            "stage1_validation_report_invalid",
            "Stage 1 validation report is not a passing result for the exact "
            "reviewed bundle, manual SOP, and source protocol",
        )
    parameter_path = _session_relative_path(parameter_refs[0].path)
    parameter_raw = review_input_bytes[parameter_path]
    parameter_raw_payload = _load_json_bytes(
        parameter_raw,
        label="protocol parameter manifest",
    )
    try:
        parameter_manifest = ProtocolParameterManifest.model_validate(
            parameter_raw_payload
        )
        parameter = parameter_manifest.model_dump(mode="json")
    except Exception as exc:
        _fail(
            "stage1_parameter_manifest_invalid",
            f"invalid ready Stage 1 parameter manifest: {exc}",
        )
    if (
        parameter.get("workflow_id") != bundle.workflow_id
        or parameter.get("status") != "ready"
    ):
        _fail(
            "workflow_type_mismatch",
            "Stage 1 parameter manifest is not the matching PCA_ASSEMBLY_V1 workflow",
        )
    try:
        payload.assert_matches_parameter_manifest(parameter)
    except Exception as exc:
        _fail(
            "stage1_review_payload_manifest_mismatch",
            "Stage 1 review payload correction disclosure differs from the "
            f"parameter manifest: {exc}",
        )

    await _revalidate_stage1_manual_sop(
        client,
        user_id=user_id,
        session_id=session_id,
        parameter_manifest=parameter_manifest,
        review_input_bytes=review_input_bytes,
        manual_sop_ref=bundle_by_role[CodeDesignArtifactRole.MANUAL_SOP],
        source_protocol_ref=source_protocol_refs[0],
        parameter_manifest_ref=parameter_refs[0],
        review_payload_ref=payload_ref,
        review_payload_raw=artifact_bytes[_session_relative_path(payload_ref.path)],
    )
    return review_input_refs


async def _verify_stage2_workflow_type(
    *,
    bundle: ArtifactBundle,
    artifact_bytes: dict[str, bytes],
) -> None:
    action_refs = [
        artifact
        for artifact in bundle.artifacts
        if artifact.role == CodeDesignArtifactRole.PROTOCOL_ACTION_MANIFEST
    ]
    if len(action_refs) != 1:
        _fail("action_manifest_missing", "Stage 2 bundle requires one action manifest")
    try:
        action_manifest = ProtocolActionManifestV2.model_validate(
            _load_json_bytes(
                artifact_bytes[_session_relative_path(action_refs[0].path)],
                label="protocol action manifest",
            )
        )
    except CodeDesignReviewReceiptError:
        raise
    except Exception as exc:
        _fail("action_manifest_invalid", f"invalid strict Stage 2 action manifest: {exc}")
    if action_manifest.workflow_type != _WORKFLOW_TYPE:
        _fail("workflow_type_mismatch", "Stage 2 action manifest is not PCA_ASSEMBLY_V1")


def _review_bundle_references(
    review_input: Mapping[str, Any],
) -> list[Mapping[str, Any]]:
    containers = [review_input]
    data = review_input.get("data")
    if isinstance(data, Mapping):
        containers.append(data)
    runtime_evidence = data.get("runtime_evidence") if isinstance(data, Mapping) else None
    runtime_refs = (
        runtime_evidence.get("verifiable_artifacts")
        if isinstance(runtime_evidence, Mapping)
        else None
    )
    candidate_refs: list[Mapping[str, Any]] = []
    for container in containers:
        for field in (
            "stage_bundle",
            "stage1_bundle",
            "stage2_bundle",
            "reviewed_bundle_artifact",
        ):
            ref = container.get(field)
            if isinstance(ref, Mapping):
                candidate_refs.append(ref)
    candidate_refs.extend(
        ref
        for ref in (runtime_refs if isinstance(runtime_refs, list) else [])
        if isinstance(ref, Mapping)
        and (
            str(ref.get("role") or "").strip()
            == CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST.value
            or PurePosixPath(str(ref.get("path") or "")).name
            in {"stage1_bundle_manifest.json", "stage2_bundle_manifest.json"}
        )
    )
    return candidate_refs


def _select_review_bundle_binding(
    review_input: Mapping[str, Any],
    *,
    spec: _StageReviewSpec,
) -> tuple[str, str]:
    identities: set[tuple[str, str]] = set()
    for ref in _review_bundle_references(review_input):
        try:
            path = _session_relative_path(str(ref.get("path") or ""))
        except CodeDesignReviewReceiptError:
            continue
        if PurePosixPath(path).name != spec.bundle_filename:
            continue
        digest = str(ref.get("sha256") or "").strip()
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            _fail(
                "review_card_bundle_binding_missing",
                "review card stage-bundle reference requires a strict SHA-256",
            )
        role = str(ref.get("role") or "").strip()
        if role and role != CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST.value:
            _fail(
                "review_card_bundle_mismatch",
                "review card stage-bundle reference has the wrong artifact role",
            )
        identities.add((path, digest))
    if len(identities) != 1:
        _fail(
            "review_card_bundle_binding_missing",
            "review card must bind one exact stage-bundle path and SHA-256",
        )
    return next(iter(identities))


def _assert_review_input_binding(
    review_input: Mapping[str, Any],
    *,
    bundle: ArtifactBundle,
    bundle_path: str,
    bundle_sha256: str,
) -> None:
    """Reject explicit card identities that disagree with the current bundle."""

    containers = [review_input]
    data = review_input.get("data")
    if isinstance(data, Mapping):
        containers.append(data)
    for container in containers:
        for field, expected in (
            ("workflow_id", bundle.workflow_id),
            ("bundle_id", bundle.bundle_id),
            ("stage2_bundle_id", bundle.bundle_id),
        ):
            value = str(container.get(field) or "").strip()
            if value and value != expected:
                _fail("review_card_bundle_mismatch", f"review card {field} identifies another bundle")

    exact_bundle_binding = False
    for ref in _review_bundle_references(review_input):
        if not isinstance(ref, Mapping):
            continue
        try:
            path = _session_relative_path(str(ref.get("path") or ""))
        except CodeDesignReviewReceiptError:
            continue
        if path != bundle_path:
            continue
        digest = str(ref.get("sha256") or "").strip()
        if digest != bundle_sha256:
            _fail(
                "review_card_bundle_mismatch",
                "review card runtime evidence binds different stage-bundle bytes",
            )
        role = str(ref.get("role") or "").strip()
        if role and role != CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST.value:
            _fail(
                "review_card_bundle_mismatch",
                "review card stage-bundle reference has the wrong artifact role",
            )
        exact_bundle_binding = True
    if not exact_bundle_binding:
        _fail(
            "review_card_bundle_binding_missing",
            "review card must bind the exact stage-bundle path and SHA-256",
        )


def _bundle_ref_metadata(bundle: ArtifactBundle) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "schema_version": bundle.schema_version,
        "workflow_type": _WORKFLOW_TYPE,
        "workflow_id": bundle.workflow_id,
        "bundle_id": bundle.bundle_id,
        "stage": bundle.stage.value,
        "kind": bundle.kind.value,
        "frozen": bundle.frozen,
        "validation_status": _validation_status(bundle),
    }
    by_role = {artifact.role: artifact for artifact in bundle.artifacts}
    if bundle.stage == CodeDesignStage.STAGE1_PROTOCOL_TO_MANUAL_SOP:
        manual = by_role.get(CodeDesignArtifactRole.MANUAL_SOP)
        if manual is None or not manual.sha256:
            _fail("manual_sop_missing", "Stage 1 bundle requires one hash-bound manual SOP")
        metadata["manual_sop_sha256"] = manual.sha256
    else:
        fields = {
            CodeDesignArtifactRole.PROTOCOL_ACTION_MANIFEST: "protocol_action_manifest_sha256",
            CodeDesignArtifactRole.TRANSLATION_TRACE: "translation_trace_sha256",
            CodeDesignArtifactRole.DEVICE_SOP: "device_sop_sha256",
        }
        for role, field in fields.items():
            artifact = by_role.get(role)
            if artifact is None or not artifact.sha256:
                _fail("stage2_bundle_incomplete", f"Stage 2 bundle requires role={role.value}")
            metadata[field] = artifact.sha256
    return metadata


def _review_input_artifact(
    artifact: CodeDesignArtifactRef,
    *,
    bundle: ArtifactBundle,
) -> CodeDesignArtifactRef:
    """Normalize one already byte-verified artifact for reviewer context."""

    metadata = {
        "workflow_type": _WORKFLOW_TYPE,
        "workflow_id": bundle.workflow_id,
        **dict(artifact.metadata or {}),
    }
    return artifact.model_copy(
        update={
            "path": _session_relative_path(artifact.path),
            "stage": artifact.stage or bundle.stage,
            "metadata": metadata,
        }
    )


def _merge_reviewer_artifacts(
    *,
    bundle: ArtifactBundle,
    bundle_ref: CodeDesignArtifactRef,
    supplemental: list[CodeDesignArtifactRef],
) -> list[CodeDesignArtifactRef]:
    """Build the exact artifact-only read set, rejecting identity conflicts."""

    merged: list[CodeDesignArtifactRef] = [bundle_ref]
    by_path: dict[str, CodeDesignArtifactRef] = {bundle_ref.path: bundle_ref}
    for source in [*bundle.artifacts, *supplemental]:
        # Session logs are build-process narrative and are explicitly forbidden
        # by CodeDesignReviewInputContract.  All frozen scientific, rubric,
        # review-payload, and validator artifacts remain in the read set.
        if source.role == CodeDesignArtifactRole.SESSION_LOG:
            continue
        artifact = _review_input_artifact(source, bundle=bundle)
        previous = by_path.get(artifact.path)
        if previous is not None:
            if (
                previous.role != artifact.role
                or previous.sha256 != artifact.sha256
                or previous.size_bytes != artifact.size_bytes
            ):
                _fail(
                    "review_input_artifact_conflict",
                    f"review input path has conflicting identities: {artifact.path}",
                )
            continue
        by_path[artifact.path] = artifact
        merged.append(artifact)
    return merged


async def _load_and_verify_bundle(
    client: Any,
    *,
    spec: _StageReviewSpec,
    user_id: UUID,
    session_id: UUID,
    review_input: Mapping[str, Any],
) -> tuple[
    ArtifactBundle,
    bytes,
    CodeDesignArtifactRef,
    list[CodeDesignArtifactRef],
]:
    source_bundle_path, declared_bundle_sha256 = _select_review_bundle_binding(
        review_input,
        spec=spec,
    )
    key = _storage_key(
        user_id=user_id,
        session_id=session_id,
        path=source_bundle_path,
    )
    raw = await _r2_read_required(client, key)
    bundle_sha256 = _sha256(raw)
    if bundle_sha256 != declared_bundle_sha256:
        _fail(
            "review_card_bundle_mismatch",
            "review card SHA-256 does not match the current stage-bundle bytes",
        )
    try:
        bundle = ArtifactBundle.model_validate(
            _load_json_bytes(raw, label=source_bundle_path)
        )
    except CodeDesignReviewReceiptError:
        raise
    except Exception as exc:
        _fail("stage_bundle_invalid", f"invalid reviewed stage bundle: {exc}")
    if (
        bundle.stage != spec.stage
        or bundle.kind != CodeDesignBundleKind.STAGE_OUTPUT
        or bundle.frozen is not True
    ):
        _fail("stage_bundle_mismatch", "reviewed artifact is not the expected frozen stage_output")
    if bundle.output_manifest is None or (
        bundle.output_manifest.run_kind != CodeDesignRunKind.BUILD
        or bundle.output_manifest.produced_artifacts != bundle.artifacts
    ):
        _fail("stage_bundle_output_mismatch", "stage bundle output manifest does not freeze the exact artifacts")
    _validation_status(bundle)

    namespaced_bundle_path, _namespaced_receipt_path = (
        code_design_review_artifact_paths(
            workflow_id=bundle.workflow_id,
            stage=bundle.stage,
            bundle_id=bundle.bundle_id,
            bundle_sha256=bundle_sha256,
            bundle_filename=spec.bundle_filename,
            receipt_filename=spec.receipt_filename,
        )
    )
    if (
        source_bundle_path != namespaced_bundle_path
        and source_bundle_path not in spec.legacy_bundle_paths
    ):
        _fail(
            "review_card_bundle_path_unsupported",
            "review card stage-bundle path is neither the active content-addressed "
            "path nor an explicit read-only legacy path",
        )

    artifact_bytes: dict[str, bytes] = {}
    seen_paths: set[str] = set()
    for artifact in bundle.artifacts:
        path = _session_relative_path(artifact.path)
        if path in seen_paths:
            _fail("duplicate_bundle_artifact", f"stage bundle repeats artifact path: {path}")
        seen_paths.add(path)
        artifact_bytes[path] = await _verified_artifact_bytes(
            client,
            user_id=user_id,
            session_id=session_id,
            artifact=artifact,
        )

    supplemental_review_inputs: list[CodeDesignArtifactRef] = []
    if spec.stage == CodeDesignStage.STAGE1_PROTOCOL_TO_MANUAL_SOP:
        supplemental_review_inputs = await _verify_stage1_workflow_type(
            client,
            user_id=user_id,
            session_id=session_id,
            bundle=bundle,
            artifact_bytes=artifact_bytes,
        )
    else:
        await _verify_stage2_workflow_type(
            bundle=bundle,
            artifact_bytes=artifact_bytes,
        )

    _assert_review_input_binding(
        review_input,
        bundle=bundle,
        bundle_path=source_bundle_path,
        bundle_sha256=bundle_sha256,
    )
    if source_bundle_path != namespaced_bundle_path:
        namespaced_key = _storage_key(
            user_id=user_id,
            session_id=session_id,
            path=namespaced_bundle_path,
        )
        observed_bundle = await _r2_create_immutable(
            client,
            namespaced_key,
            raw,
        )
        if observed_bundle != raw:
            _fail(
                "immutable_bundle_conflict",
                "content-addressed reviewed bundle contains different bytes",
            )
    bundle_ref = CodeDesignArtifactRef(
        path=namespaced_bundle_path,
        role=CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST,
        stage=spec.stage,
        required=True,
        media_type="application/json",
        sha256=bundle_sha256,
        size_bytes=len(raw),
        producer_run_id=bundle.producer_run_id,
        metadata=_bundle_ref_metadata(bundle),
    )
    reviewer_artifacts = _merge_reviewer_artifacts(
        bundle=bundle,
        bundle_ref=bundle_ref,
        supplemental=supplemental_review_inputs,
    )
    return bundle, raw, bundle_ref, reviewer_artifacts


def _deterministic_uuid(
    label: str,
    *,
    user_id: UUID,
    session_id: UUID,
    workflow_id: str,
    stage: CodeDesignStage,
    bundle_id: str,
    bundle_sha256: str,
) -> UUID:
    seed = "|".join(
        (
            label,
            str(user_id),
            str(session_id),
            workflow_id,
            stage.value,
            bundle_id,
            bundle_sha256,
        )
    )
    return uuid5(_REVIEW_UUID_NAMESPACE, seed)


def _validate_existing_review_result(
    raw: bytes,
    *,
    reviewer_run_id: str,
    bundle: ArtifactBundle,
    bundle_sha256: str,
) -> ReviewResult:
    try:
        result = ReviewResult.model_validate(
            _load_json_bytes(raw, label="existing review result")
        )
    except CodeDesignReviewReceiptError:
        raise
    except Exception as exc:
        _fail("immutable_receipt_conflict", f"existing review result is invalid: {exc}")
    if (
        result.workflow_id != bundle.workflow_id
        or result.reviewer_run_id != reviewer_run_id
        or result.decision != ReviewDecision.APPROVED
        or result.reviewed_bundle_id != bundle.bundle_id
        or result.approved_bundle_id != bundle.bundle_id
        or result.reviewed_bundle_sha256 != bundle_sha256
        or result.approved_bundle_sha256 != bundle_sha256
        or result.findings
        or result.required_fix_summary is not None
    ):
        _fail("immutable_receipt_conflict", "existing review result approves different evidence")
    return result


async def _matching_legacy_receipt(
    client: Any,
    *,
    spec: _StageReviewSpec,
    user_id: UUID,
    session_id: UUID,
    reviewer_run_id: str,
    bundle: ArtifactBundle,
    bundle_sha256: str,
) -> tuple[str, bytes, ReviewResult] | None:
    """Read, but never write, a legacy receipt for this exact bundle.

    Session-global legacy receipt keys may legitimately contain an approval for
    a different bundle.  Such bytes are not a conflict with a new
    content-addressed review; they are simply ineligible for compatibility
    replay.  Only a receipt that validates against every active identity is
    admitted.
    """

    matches: list[tuple[str, bytes, ReviewResult]] = []
    for path in spec.legacy_receipt_paths:
        raw = await _r2_try_read(
            client,
            _storage_key(user_id=user_id, session_id=session_id, path=path),
        )
        if raw is None:
            continue
        try:
            result = _validate_existing_review_result(
                raw,
                reviewer_run_id=reviewer_run_id,
                bundle=bundle,
                bundle_sha256=bundle_sha256,
            )
        except CodeDesignReviewReceiptError:
            continue
        matches.append((path, raw, result))
    if len(matches) > 1:
        _fail(
            "legacy_receipt_conflict",
            "multiple legacy review receipts approve the same exact bundle",
        )
    return matches[0] if matches else None


def _build_review_contracts(
    *,
    reviewer_run_id: str,
    review_result_id: str,
    review_output_bundle_id: str,
    created_at: datetime,
    bundle: ArtifactBundle,
    bundle_ref: CodeDesignArtifactRef,
    reviewer_artifacts: list[CodeDesignArtifactRef],
    bundle_sha256: str,
    receipt_path: str,
) -> tuple[
    ReviewResult,
    bytes,
    CodeDesignArtifactRef,
    StageInputManifest,
    ArtifactBundle,
]:
    review_result = ReviewResult(
        review_result_id=review_result_id,
        workflow_id=bundle.workflow_id,
        reviewed_bundle_id=bundle.bundle_id,
        reviewed_bundle_sha256=bundle_sha256,
        reviewer_run_id=reviewer_run_id,
        decision=ReviewDecision.APPROVED,
        findings=[],
        approved_bundle_id=bundle.bundle_id,
        approved_bundle_sha256=bundle_sha256,
        required_fix_summary=None,
        created_at=created_at,
    )
    receipt_bytes = _json_bytes(review_result.model_dump(mode="json"))
    receipt_metadata = {
        **review_result.model_dump(mode="json"),
        "workflow_type": _WORKFLOW_TYPE,
    }
    receipt_ref = CodeDesignArtifactRef(
        path=receipt_path,
        role=CodeDesignArtifactRole.REVIEW_RESULT,
        stage=bundle.stage,
        required=True,
        media_type="application/json",
        sha256=_sha256(receipt_bytes),
        size_bytes=len(receipt_bytes),
        producer_run_id=reviewer_run_id,
        metadata=receipt_metadata,
    )
    manifest_id = "input_manifest_" + reviewer_run_id.replace("-", "")
    input_manifest = StageInputManifest(
        manifest_id=manifest_id,
        workflow_id=bundle.workflow_id,
        stage=bundle.stage,
        run_kind=CodeDesignRunKind.REVIEW,
        context_policy=CodeDesignContextPolicy.ARTIFACT_ONLY,
        upstream_bundle_id=bundle.bundle_id,
        allowed_artifacts=reviewer_artifacts,
        required_artifact_roles=list(
            dict.fromkeys(artifact.role for artifact in reviewer_artifacts)
        ),
        prompt_directives=[
            "Review only the exact frozen stage bundle identified by this required artifact reference.",
            "The persisted browser decision approves only this bundle ID and SHA-256.",
        ],
        created_at=created_at,
    )
    output_manifest = StageOutputManifest(
        manifest_id="output_manifest_" + reviewer_run_id.replace("-", ""),
        workflow_id=bundle.workflow_id,
        stage=bundle.stage,
        run_kind=CodeDesignRunKind.REVIEW,
        produced_artifacts=[receipt_ref],
        review_payload={
            "decision": ReviewDecision.APPROVED.value,
            "reviewed_bundle_id": bundle.bundle_id,
            "reviewed_bundle_sha256": bundle_sha256,
        },
        created_at=created_at,
    )
    output_bundle = ArtifactBundle(
        bundle_id=review_output_bundle_id,
        workflow_id=bundle.workflow_id,
        stage=bundle.stage,
        kind=CodeDesignBundleKind.REVIEW_OUTPUT,
        producer_run_id=reviewer_run_id,
        parent_bundle_id=bundle.bundle_id,
        input_manifest_id=manifest_id,
        artifacts=[receipt_ref],
        output_manifest=output_manifest,
        frozen=True,
        summary="Approved expert review of the exact frozen stage bundle.",
        created_at=created_at,
    )
    return review_result, receipt_bytes, receipt_ref, input_manifest, output_bundle


def _event_payload(
    *,
    reviewer_run_id: str,
    review_type: str,
    bundle: ArtifactBundle,
    bundle_sha256: str,
    receipt_ref: CodeDesignArtifactRef,
) -> dict[str, Any]:
    return {
        "event": AgentEventType.USER_ACTION.value,
        "run_id": reviewer_run_id,
        "action_type": "expert_review",
        "summary": "Expert review approved",
        "meta": {
            "decision": ReviewDecision.APPROVED.value,
            "review_type": review_type,
            "workflow_type": _WORKFLOW_TYPE,
            "workflow_id": bundle.workflow_id,
            "stage": bundle.stage.value,
            "reviewed_bundle_id": bundle.bundle_id,
            "reviewed_bundle_sha256": bundle_sha256,
        },
        "review_result_artifact": receipt_ref.model_dump(mode="json"),
    }


def _validate_existing_child_run(
    child: Run,
    *,
    session_id: UUID,
    user_id: UUID,
    bundle: ArtifactBundle,
    input_manifest: StageInputManifest,
    output_bundle: ArtifactBundle,
) -> None:
    try:
        persisted_input = StageInputManifest.model_validate(
            child.code_design_input_manifest
        )
        persisted_output = ArtifactBundle.model_validate(
            child.code_design_output_bundle
        )
    except Exception as exc:
        _fail("reviewer_run_conflict", f"persisted reviewer Run is malformed: {exc}")
    if (
        child.session_id != session_id
        or child.user_id != user_id
        or child.status != "completed"
        or child.code_design_workflow_id != bundle.workflow_id
        or child.code_design_stage != bundle.stage.value
        or child.code_design_run_kind != CodeDesignRunKind.REVIEW.value
        or persisted_input != input_manifest
        or persisted_output != output_bundle
    ):
        _fail("reviewer_run_conflict", "deterministic reviewer Run contains different provenance")


async def _assert_parent_ownership(
    *,
    parent_run_id: UUID,
    session_id: UUID,
    user_id: UUID,
) -> None:
    """Verify tenancy before reading or writing any review receipt object."""

    try:
        async with async_session() as db:
            owner_session = await db.get(Session, session_id)
            parent = await db.get(Run, parent_run_id)
            if (
                owner_session is None
                or owner_session.user_id != user_id
                or bool(owner_session.is_deleted)
                or parent is None
                or parent.session_id != session_id
                or parent.user_id != user_id
                or bool(parent.is_deleted)
            ):
                _fail(
                    "review_ownership_mismatch",
                    "parent Run does not belong to the current user and session",
                )
    except CodeDesignReviewReceiptError:
        raise
    except Exception as exc:
        _fail(
            "review_ownership_verification_failed",
            f"could not verify review ownership: {exc}",
        )


def _parent_artifact_projections(
    *,
    spec: _StageReviewSpec,
    bundle: ArtifactBundle,
    bundle_ref: CodeDesignArtifactRef,
    receipt_ref: CodeDesignArtifactRef,
) -> list[_ParentArtifactProjection]:
    """Build the exact reviewed Stage 1/2 projection without filename inference.

    The bundle and every artifact it freezes were already re-read and
    byte-verified by :func:`_load_and_verify_bundle`.  The receipt bytes were
    created (or replay-validated) immediately before this function is used.
    Consequently these typed references, rather than paths or extensions, are
    the only authority for role, stage, size, and producer semantics.
    """

    if bundle.stage != spec.stage:
        _fail(
            "parent_artifact_projection_conflict",
            "reviewed bundle stage differs from the installed review contract",
        )

    candidates = [
        (bundle_ref, spec.producer_skill),
        *((artifact, spec.producer_skill) for artifact in bundle.artifacts),
        (receipt_ref, "request_expert_review"),
    ]
    projections: dict[str, _ParentArtifactProjection] = {}
    for artifact, source_tool in candidates:
        path = _session_relative_path(artifact.path)
        sha256 = str(artifact.sha256 or "").strip().lower()
        size_bytes = artifact.size_bytes
        stage = artifact.stage or bundle.stage
        if (
            not re.fullmatch(r"sha256:[0-9a-f]{64}", sha256)
            or isinstance(size_bytes, bool)
            or not isinstance(size_bytes, int)
            or size_bytes < 0
            or stage != bundle.stage
        ):
            _fail(
                "parent_artifact_projection_conflict",
                "reviewed artifact lacks one exact same-stage byte identity: "
                + path,
            )
        projection = _ParentArtifactProjection(
            path=path,
            sha256=sha256,
            size_bytes=size_bytes,
            role=artifact.role.value,
            stage=stage.value,
            source_tool=source_tool,
            content_type=artifact.media_type,
        )
        previous = projections.get(path)
        if previous is not None and previous != projection:
            _fail(
                "parent_artifact_projection_conflict",
                "reviewed artifact path has conflicting semantic identities: "
                + path,
            )
        projections[path] = projection
    return list(projections.values())


async def _persist_parent_artifact_projections(
    db: Any,
    *,
    parent_run_id: UUID,
    user_id: UUID,
    session_id: UUID,
    spec: _StageReviewSpec,
    bundle: ArtifactBundle,
    bundle_ref: CodeDesignArtifactRef,
    receipt_ref: CodeDesignArtifactRef,
    created_at: datetime,
) -> None:
    """Create or validate exact semantic Artifact rows on the parent Run.

    A generic workspace scan supplies transport metadata only.  This reviewed
    boundary upgrades those rows with trusted semantics, and creates rows for
    content-addressed bundle/receipt objects that were materialized after the
    previous segment's workspace flush.  Any pre-existing byte or semantic
    disagreement fails closed in the same transaction as the reviewer Run and
    decision event.
    """

    projections = _parent_artifact_projections(
        spec=spec,
        bundle=bundle,
        bundle_ref=bundle_ref,
        receipt_ref=receipt_ref,
    )
    storage_keys = {
        projection.path: _storage_key(
            user_id=user_id,
            session_id=session_id,
            path=projection.path,
        )
        for projection in projections
    }
    statement = select(Artifact).where(
        Artifact.run_id == parent_run_id,
        Artifact.storage_key.in_(list(storage_keys.values())),
    )
    result = await db.execute(statement)
    # The explicit Python filter is redundant for SQLAlchemy, but keeps the
    # in-memory contract fake honest and protects against a future query
    # adapter returning a wider row set.
    existing_rows = [
        artifact
        for artifact in result.scalars().all()
        if artifact.run_id == parent_run_id
        and artifact.storage_key in storage_keys.values()
    ]
    by_key: dict[str, list[Artifact]] = {}
    for artifact in existing_rows:
        by_key.setdefault(artifact.storage_key, []).append(artifact)

    transport_sources = {
        None,
        "",
        "workspace_sync",
        "upload_file_from_sandbox_to_server",
    }
    for projection in projections:
        storage_key = storage_keys[projection.path]
        matches = by_key.get(storage_key, [])
        if len(matches) > 1:
            _fail(
                "parent_artifact_projection_conflict",
                "parent Run has duplicate reviewed artifact rows: "
                + projection.path,
            )
        if matches:
            artifact = matches[0]
            current_source = str(artifact.source_tool or "").strip()
            if (
                artifact.session_id != session_id
                or artifact.file_name != PurePosixPath(projection.path).name
                or artifact.size_bytes != projection.size_bytes
                or str(artifact.checksum or "").strip().lower()
                != projection.sha256
                or artifact.is_current is not True
                or bool(artifact.is_deleted)
                or artifact.artifact_role not in (None, projection.role)
                or artifact.artifact_stage not in (None, projection.stage)
                or artifact.validation_status
                not in (None, CodeDesignCheckStatus.PASS.value)
                or (
                    current_source not in transport_sources
                    and current_source != projection.source_tool
                )
            ):
                _fail(
                    "parent_artifact_projection_conflict",
                    "parent Run artifact differs from reviewed bytes or semantics: "
                    + projection.path,
                )
        else:
            artifact_id = uuid5(
                _REVIEW_UUID_NAMESPACE,
                "|".join(
                    (
                        "parent-artifact",
                        str(parent_run_id),
                        storage_key,
                        projection.sha256,
                    )
                ),
            )
            artifact = Artifact(
                id=artifact_id,
                session_id=session_id,
                run_id=parent_run_id,
                storage_key=storage_key,
                file_name=PurePosixPath(projection.path).name,
                content_type=projection.content_type,
                size_bytes=projection.size_bytes,
                checksum=projection.sha256,
                source_tool=projection.source_tool,
                root_artifact_id=artifact_id,
                revision=1,
                is_current=True,
                editable=True,
                artifact_role=projection.role,
                artifact_stage=projection.stage,
                validation_status=CodeDesignCheckStatus.PASS.value,
                visibility=ArtifactVisibility.PRIVATE.value,
                created_at=created_at,
                updated_at=created_at,
            )
            db.add(artifact)

        if artifact.content_type is None and projection.content_type:
            artifact.content_type = projection.content_type
        artifact.artifact_role = projection.role
        artifact.artifact_stage = projection.stage
        artifact.validation_status = CodeDesignCheckStatus.PASS.value
        artifact.source_tool = projection.source_tool


async def _persist_database_audit(
    *,
    parent_run_id: UUID,
    reviewer_run_id: UUID,
    user_id: UUID,
    session_id: UUID,
    spec: _StageReviewSpec,
    bundle: ArtifactBundle,
    bundle_ref: CodeDesignArtifactRef,
    bundle_sha256: str,
    receipt_path: str,
    receipt_bytes: bytes,
    receipt_ref: CodeDesignArtifactRef,
    input_manifest: StageInputManifest,
    output_bundle: ArtifactBundle,
    created_at: datetime,
) -> None:
    """Persist the synthetic independent review audit, retrying a race once."""

    receipt_key = _storage_key(
        user_id=user_id,
        session_id=session_id,
        path=receipt_path,
    )
    artifact_id = _deterministic_uuid(
        "review-artifact",
        user_id=user_id,
        session_id=session_id,
        workflow_id=bundle.workflow_id,
        stage=bundle.stage,
        bundle_id=bundle.bundle_id,
        bundle_sha256=bundle_sha256,
    )
    expected_event_payload = _event_payload(
        reviewer_run_id=str(reviewer_run_id),
        review_type=spec.review_type,
        bundle=bundle,
        bundle_sha256=bundle_sha256,
        receipt_ref=receipt_ref,
    )

    for attempt in range(2):
        try:
            async with async_session() as db:
                owner_session = await db.get(Session, session_id)
                parent = await db.get(Run, parent_run_id)
                if (
                    owner_session is None
                    or owner_session.user_id != user_id
                    or bool(owner_session.is_deleted)
                    or parent is None
                    or parent.session_id != session_id
                    or parent.user_id != user_id
                    or bool(parent.is_deleted)
                ):
                    _fail(
                        "review_ownership_mismatch",
                        "parent Run does not belong to the current user and session",
                    )

                child = await db.get(Run, reviewer_run_id)
                if child is None:
                    child = Run(
                        id=reviewer_run_id,
                        session_id=session_id,
                        user_id=user_id,
                        status="completed",
                        started_at=created_at,
                        ended_at=created_at,
                        code_design_workflow_id=bundle.workflow_id,
                        code_design_stage=bundle.stage.value,
                        code_design_run_kind=CodeDesignRunKind.REVIEW.value,
                        code_design_parent_run_id=parent_run_id,
                        code_design_input_manifest=input_manifest.model_dump(mode="json"),
                        code_design_output_bundle=output_bundle.model_dump(mode="json"),
                        created_at=created_at,
                        updated_at=created_at,
                    )
                    db.add(child)
                else:
                    _validate_existing_child_run(
                        child,
                        session_id=session_id,
                        user_id=user_id,
                        bundle=bundle,
                        input_manifest=input_manifest,
                        output_bundle=output_bundle,
                    )

                artifact_stmt = select(Artifact).where(
                    Artifact.run_id == reviewer_run_id,
                    Artifact.storage_key == receipt_key,
                    Artifact.is_deleted.is_(False),
                )
                artifact_result = await db.execute(artifact_stmt)
                artifacts = [
                    artifact
                    for artifact in artifact_result.scalars().all()
                    if artifact.run_id == reviewer_run_id
                    and artifact.storage_key == receipt_key
                    and not bool(artifact.is_deleted)
                ]
                if len(artifacts) > 1:
                    _fail("review_artifact_conflict", "reviewer Run has duplicate receipt artifacts")
                if artifacts:
                    artifact = artifacts[0]
                    if (
                        artifact.id != artifact_id
                        or artifact.session_id != session_id
                        or artifact.file_name != PurePosixPath(receipt_path).name
                        or artifact.size_bytes != len(receipt_bytes)
                        or artifact.checksum != receipt_ref.sha256
                        or artifact.artifact_role != CodeDesignArtifactRole.REVIEW_RESULT.value
                        or artifact.artifact_stage != bundle.stage.value
                        or artifact.editable is not False
                    ):
                        _fail("review_artifact_conflict", "persisted review Artifact differs")
                else:
                    db.add(
                        Artifact(
                            id=artifact_id,
                            session_id=session_id,
                            run_id=reviewer_run_id,
                            storage_key=receipt_key,
                            file_name=PurePosixPath(receipt_path).name,
                            content_type="application/json",
                            size_bytes=len(receipt_bytes),
                            checksum=receipt_ref.sha256,
                            source_tool="request_expert_review",
                            root_artifact_id=artifact_id,
                            revision=1,
                            is_current=True,
                            editable=False,
                            artifact_role=CodeDesignArtifactRole.REVIEW_RESULT.value,
                            artifact_stage=bundle.stage.value,
                            validation_status=CodeDesignCheckStatus.PASS.value,
                            visibility=ArtifactVisibility.PRIVATE.value,
                            created_at=created_at,
                            updated_at=created_at,
                        )
                    )

                # The browser-visible parent Run is the authoritative
                # conversation lineage.  Bind every byte-verified Stage 1/2
                # bundle artifact plus the review receipt there in this same
                # transaction.  The synthetic reviewer Run above remains an
                # independent audit record, but must not be the only place
                # where semantic roles are persisted.
                await _persist_parent_artifact_projections(
                    db,
                    parent_run_id=parent_run_id,
                    user_id=user_id,
                    session_id=session_id,
                    spec=spec,
                    bundle=bundle,
                    bundle_ref=bundle_ref,
                    receipt_ref=receipt_ref,
                    created_at=created_at,
                )

                event_stmt = select(RunEvent).where(
                    RunEvent.run_id == reviewer_run_id,
                    RunEvent.event_type == AgentEventType.USER_ACTION.value,
                )
                event_result = await db.execute(event_stmt)
                events = [
                    event
                    for event in event_result.scalars().all()
                    if event.run_id == reviewer_run_id
                    and event.event_type == AgentEventType.USER_ACTION.value
                ]
                if len(events) > 1:
                    _fail("review_event_conflict", "reviewer Run has duplicate decision events")
                if events:
                    event = events[0]
                    if event.seq != 1 or event.payload != expected_event_payload:
                        _fail("review_event_conflict", "persisted review decision event differs")
                else:
                    db.add(
                        RunEvent(
                            id=_deterministic_uuid(
                                "review-event",
                                user_id=user_id,
                                session_id=session_id,
                                workflow_id=bundle.workflow_id,
                                stage=bundle.stage,
                                bundle_id=bundle.bundle_id,
                                bundle_sha256=bundle_sha256,
                            ),
                            run_id=reviewer_run_id,
                            event_type=AgentEventType.USER_ACTION.value,
                            seq=1,
                            payload=expected_event_payload,
                            tool_name="request_expert_review",
                            tool_status="success",
                            started_at=created_at,
                            finished_at=created_at,
                            duration_ms=0,
                            created_at=created_at,
                        )
                    )
                await db.commit()
                return
        except CodeDesignReviewReceiptError:
            raise
        except Exception as exc:
            if attempt == 0:
                continue
            _fail("review_audit_persistence_failed", f"failed to persist review audit: {exc}")


async def materialize_approved_stage_review(
    *,
    review_type: str,
    review_input: Mapping[str, Any],
    parent_run_id: str,
    session_id: str,
    user_id: str,
) -> StageReviewReceiptMaterialization | None:
    """Create or validate one immutable approved stage-review audit chain.

    Unsupported review types return ``None`` so ordinary gene-assembly review
    behavior remains unchanged.  Supported types require valid UUID ownership
    inputs and raise :class:`CodeDesignReviewReceiptError` on every conflict.
    """

    spec = _STAGE_REVIEW_SPECS.get(str(review_type or "").strip().lower())
    if spec is None:
        return None
    try:
        parent_uuid = UUID(str(parent_run_id))
        session_uuid = UUID(str(session_id))
        user_uuid = UUID(str(user_id))
    except ValueError as exc:
        _fail("invalid_review_context", f"review persistence requires UUID context: {exc}")

    await _assert_parent_ownership(
        parent_run_id=parent_uuid,
        session_id=session_uuid,
        user_id=user_uuid,
    )
    client = get_r2_client()
    bundle, _bundle_bytes, bundle_ref, reviewer_artifacts = await _load_and_verify_bundle(
        client,
        spec=spec,
        user_id=user_uuid,
        session_id=session_uuid,
        review_input=review_input,
    )
    bundle_sha256 = str(bundle_ref.sha256)
    reviewer_uuid = _deterministic_uuid(
        "review-run",
        user_id=user_uuid,
        session_id=session_uuid,
        workflow_id=bundle.workflow_id,
        stage=bundle.stage,
        bundle_id=bundle.bundle_id,
        bundle_sha256=bundle_sha256,
    )
    review_result_uuid = _deterministic_uuid(
        "review-result",
        user_id=user_uuid,
        session_id=session_uuid,
        workflow_id=bundle.workflow_id,
        stage=bundle.stage,
        bundle_id=bundle.bundle_id,
        bundle_sha256=bundle_sha256,
    )
    review_output_bundle_uuid = _deterministic_uuid(
        "review-output-bundle",
        user_id=user_uuid,
        session_id=session_uuid,
        workflow_id=bundle.workflow_id,
        stage=bundle.stage,
        bundle_id=bundle.bundle_id,
        bundle_sha256=bundle_sha256,
    )
    namespaced_bundle_path, receipt_path = code_design_review_artifact_paths(
        workflow_id=bundle.workflow_id,
        stage=bundle.stage,
        bundle_id=bundle.bundle_id,
        bundle_sha256=bundle_sha256,
        bundle_filename=spec.bundle_filename,
        receipt_filename=spec.receipt_filename,
    )
    if bundle_ref.path != namespaced_bundle_path:
        _fail(
            "active_bundle_reference_mismatch",
            "review input manifest does not use the active content-addressed bundle",
        )
    source_bundle_path, _source_bundle_sha256 = _select_review_bundle_binding(
        review_input,
        spec=spec,
    )
    receipt_key = _storage_key(
        user_id=user_uuid,
        session_id=session_uuid,
        path=receipt_path,
    )
    existing_receipt = await _r2_try_read(client, receipt_key)
    existing_result: ReviewResult | None = None
    if existing_receipt is not None:
        existing_result = _validate_existing_review_result(
            existing_receipt,
            reviewer_run_id=str(reviewer_uuid),
            bundle=bundle,
            bundle_sha256=bundle_sha256,
        )
    elif source_bundle_path in spec.legacy_bundle_paths:
        legacy = await _matching_legacy_receipt(
            client,
            spec=spec,
            user_id=user_uuid,
            session_id=session_uuid,
            reviewer_run_id=str(reviewer_uuid),
            bundle=bundle,
            bundle_sha256=bundle_sha256,
        )
        if legacy is not None:
            receipt_path, existing_receipt, existing_result = legacy
            receipt_key = _storage_key(
                user_id=user_uuid,
                session_id=session_uuid,
                path=receipt_path,
            )
            legacy_bundle_ref = bundle_ref.model_copy(
                update={"path": source_bundle_path}
            )
            reviewer_artifacts = [
                legacy_bundle_ref
                if artifact.role
                == CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST
                and artifact.path == bundle_ref.path
                else artifact
                for artifact in reviewer_artifacts
            ]
            bundle_ref = legacy_bundle_ref
    created_at = (
        existing_result.created_at
        if existing_result is not None
        else datetime.now(timezone.utc)
    )

    (
        review_result,
        receipt_bytes,
        receipt_ref,
        input_manifest,
        output_bundle,
    ) = _build_review_contracts(
        reviewer_run_id=str(reviewer_uuid),
        review_result_id="review_result_" + review_result_uuid.hex,
        review_output_bundle_id="bundle_review_" + review_output_bundle_uuid.hex,
        created_at=created_at,
        bundle=bundle,
        bundle_ref=bundle_ref,
        reviewer_artifacts=reviewer_artifacts,
        bundle_sha256=bundle_sha256,
        receipt_path=receipt_path,
    )
    if existing_receipt is not None and existing_receipt != receipt_bytes:
        _fail("immutable_receipt_conflict", "existing review result bytes are not canonical")
    # A final contract equality check catches any future field added to
    # ReviewResult but omitted from the replay verifier above.
    if existing_receipt is not None and ReviewResult.model_validate(
        _load_json_bytes(existing_receipt, label="existing review result")
    ) != review_result:
        _fail("immutable_receipt_conflict", "existing review result fields differ")

    if existing_receipt is None:
        observed_receipt = await _r2_create_immutable(
            client,
            receipt_key,
            receipt_bytes,
        )
        if observed_receipt != receipt_bytes:
            winning_result = _validate_existing_review_result(
                observed_receipt,
                reviewer_run_id=str(reviewer_uuid),
                bundle=bundle,
                bundle_sha256=bundle_sha256,
            )
            created_at = winning_result.created_at
            (
                review_result,
                receipt_bytes,
                receipt_ref,
                input_manifest,
                output_bundle,
            ) = _build_review_contracts(
                reviewer_run_id=str(reviewer_uuid),
                review_result_id="review_result_" + review_result_uuid.hex,
                review_output_bundle_id=(
                    "bundle_review_" + review_output_bundle_uuid.hex
                ),
                created_at=created_at,
                bundle=bundle,
                bundle_ref=bundle_ref,
                reviewer_artifacts=reviewer_artifacts,
                bundle_sha256=bundle_sha256,
                receipt_path=receipt_path,
            )
            if observed_receipt != receipt_bytes:
                _fail(
                    "immutable_receipt_conflict",
                    "concurrent winning review result bytes are not canonical",
                )
    else:
        observed_receipt = existing_receipt
    if observed_receipt != receipt_bytes:
        _fail(
            "immutable_receipt_conflict",
            "persisted review result differs from the converged receipt bytes",
        )
    await _persist_database_audit(
        parent_run_id=parent_uuid,
        reviewer_run_id=reviewer_uuid,
        user_id=user_uuid,
        session_id=session_uuid,
        spec=spec,
        bundle=bundle,
        bundle_ref=bundle_ref,
        bundle_sha256=bundle_sha256,
        receipt_path=receipt_path,
        receipt_bytes=receipt_bytes,
        receipt_ref=receipt_ref,
        input_manifest=input_manifest,
        output_bundle=output_bundle,
        created_at=created_at,
    )
    return StageReviewReceiptMaterialization(
        reviewer_run_id=str(reviewer_uuid),
        review_result_path=receipt_path,
        review_result_sha256=_sha256(receipt_bytes),
        reviewed_bundle_path=bundle_ref.path,
        reviewed_bundle_sha256=bundle_sha256,
        workflow_id=bundle.workflow_id,
        bundle_id=bundle.bundle_id,
        stage=bundle.stage,
        review_result_artifact=receipt_ref,
    )


__all__ = [
    "CodeDesignReviewReceiptError",
    "StageReviewReceiptMaterialization",
    "materialize_approved_stage_review",
]
