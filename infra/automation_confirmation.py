"""Authenticated confirmation for a skill-declared offline AlphaTool profile.

This operation is deliberately server-owned. The caller selects one installed
profile and confirms the fields declared by the capability artifact; it cannot
submit pre-confirmed hardware or action JSON.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from mimetypes import guess_type
from typing import Any, Mapping
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import false
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from contracts.code_design import (
    ArtifactBundle,
    CodeDesignArtifactRef,
    ReviewResult,
    StageInputManifest,
    StageOutputManifest,
)
from contracts.enums import (
    CodeDesignArtifactRole,
    CodeDesignBundleKind,
    CodeDesignRunKind,
    CodeDesignStage,
)
from contracts.lab_automation import (
    AlphaToolHardwareBindingV2,
    ProtocolActionDraftV2,
)
from infra.artifact_repo import R2ObjectMeta, upsert_artifacts_for_run
from infra.automation_profile_capability import (
    AutomationProfileCapabilityError,
    resolve_automation_profile,
    validate_confirmation_fields,
    validate_confirmation_receipt,
)
from infra.config import settings
from infra.r2_client import compute_storage_prefix
from models.run import Run
from models.run_event import RunEvent
from models.session import Session

from infra.r2_client import get_r2_client as get_s3_client


_STEP_ID_RE = re.compile(r"^(S[0-9]+-[A-Za-z0-9.-]+)(?:\s|$)")
_HEADING_RE = re.compile(r"(?m)^(#{1,3})[ \t]+(.+?)[ \t]*\r?$", re.MULTILINE)


class AutomationConfirmationError(ValueError):
    """The requested confirmation cannot be bound to current reviewed bytes."""


def _sha256_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _canonical_json_bytes(value: Any) -> bytes:
    return (
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")


def _validated_receipt_confirmation_at(
    existing: bytes,
    *,
    expected: dict[str, Any],
) -> tuple[datetime, str]:
    """Recover the first confirmation instant after an object-only write.

    The object store write intentionally precedes the database commit.  If the
    commit fails, a retry must reuse the immutable receipt timestamp instead of
    manufacturing different bytes.  Every non-time field remains exact so an
    unrelated or tampered receipt cannot be adopted by the retry.
    """

    try:
        payload = json.loads(existing.decode("utf-8"))
    except Exception as exc:
        raise AutomationConfirmationError(
            "existing immutable confirmation receipt is invalid JSON"
        ) from exc
    if not isinstance(payload, dict) or set(payload) != set(expected):
        raise AutomationConfirmationError(
            "existing immutable confirmation receipt has an invalid shape"
        )
    for key, value in expected.items():
        if key != "created_at" and payload.get(key) != value:
            raise AutomationConfirmationError(
                "existing immutable confirmation receipt does not match this "
                "confirmation"
            )

    created_at_text = payload.get("created_at")
    if not isinstance(created_at_text, str) or not created_at_text.strip():
        raise AutomationConfirmationError(
            "existing immutable confirmation receipt has no confirmation time"
        )
    try:
        confirmation_at = datetime.fromisoformat(
            created_at_text.strip().replace("Z", "+00:00")
        )
    except ValueError as exc:
        raise AutomationConfirmationError(
            "existing immutable confirmation receipt has an invalid confirmation time"
        ) from exc
    if confirmation_at.tzinfo is None or confirmation_at.utcoffset() is None:
        raise AutomationConfirmationError(
            "existing immutable confirmation receipt confirmation time must be "
            "timezone-aware"
        )
    return confirmation_at.astimezone(timezone.utc), created_at_text


def _relative_path(value: str) -> str:
    raw = str(value or "").strip()
    prefix = "/home/user/bucket/"
    if raw.startswith(prefix):
        raw = raw[len(prefix) :]
    raw = raw.lstrip("/")
    if not raw or ".." in raw.split("/") or "//" in raw:
        raise AutomationConfirmationError(f"invalid workspace artifact path: {value}")
    return raw


def _storage_key(user_id: UUID, session_id: UUID, relative_path: str) -> str:
    prefix = compute_storage_prefix(str(user_id), str(session_id)).rstrip("/")
    return f"{prefix}/{_relative_path(relative_path)}"


def _object_storage_error_code(exc: Exception) -> str:
    """Return a normalized S3-compatible error code when one is available."""

    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return ""
    error = response.get("Error")
    code = error.get("Code") if isinstance(error, dict) else None
    if code is None:
        metadata = response.get("ResponseMetadata")
        if isinstance(metadata, dict):
            code = metadata.get("HTTPStatusCode")
    return re.sub(r"[^a-z0-9]", "", str(code or "").lower())


def _is_object_not_found(exc: Exception) -> bool:
    return _object_storage_error_code(exc) in {
        "404",
        "nosuchkey",
        "nosuchobject",
        "notfound",
    }


def _is_conditional_create_conflict(exc: Exception) -> bool:
    return _object_storage_error_code(exc) in {
        "409",
        "412",
        "conditionalrequestconflict",
        "operationaborted",
        "preconditionfailed",
    }


def _read_optional_confirmation_object(
    *,
    client: Any,
    key: str,
    path: str,
) -> bytes | None:
    """Read an immutable confirmation object, treating only 404 as absent."""

    try:
        response = client.get_object(Bucket=settings.R2_GLOBAL_BUCKET, Key=key)
    except Exception as exc:
        if _is_object_not_found(exc):
            return None
        raise AutomationConfirmationError(
            f"failed to read immutable confirmation artifact: {path}"
        ) from exc
    try:
        content = response["Body"].read()
    except Exception as exc:
        raise AutomationConfirmationError(
            f"failed to read immutable confirmation artifact body: {path}"
        ) from exc
    if not isinstance(content, (bytes, bytearray, memoryview)):
        raise AutomationConfirmationError(
            f"immutable confirmation artifact is not binary data: {path}"
        )
    return bytes(content)


def _conditionally_create_confirmation_object(
    *,
    client: Any,
    key: str,
    path: str,
    content: bytes,
) -> bool:
    """Create one object iff absent; return False when another writer won."""

    try:
        client.put_object(
            Bucket=settings.R2_GLOBAL_BUCKET,
            Key=key,
            Body=content,
            ContentType="application/json",
            IfNoneMatch="*",
        )
    except Exception as exc:
        if _is_conditional_create_conflict(exc):
            return False
        raise AutomationConfirmationError(
            f"failed to create immutable confirmation artifact: {path}"
        ) from exc
    return True


def _create_or_validate_confirmation_object(
    *,
    client: Any,
    key: str,
    path: str,
    content: bytes,
) -> bytes:
    """Converge concurrent writers on exactly one immutable byte string."""

    for _attempt in range(3):
        existing = _read_optional_confirmation_object(
            client=client,
            key=key,
            path=path,
        )
        if existing is not None:
            if existing != content:
                raise AutomationConfirmationError(
                    f"immutable confirmation artifact conflict: {path}"
                )
            return existing
        if not _conditionally_create_confirmation_object(
            client=client,
            key=key,
            path=path,
            content=content,
        ):
            continue
        persisted = _read_optional_confirmation_object(
            client=client,
            key=key,
            path=path,
        )
        if persisted is None:
            continue
        if persisted != content:
            raise AutomationConfirmationError(
                f"immutable confirmation artifact changed after creation: {path}"
            )
        return persisted
    raise AutomationConfirmationError(
        f"concurrent confirmation artifact creation did not converge: {path}"
    )


def _validated_existing_receipt(
    existing: bytes,
    *,
    expected: dict[str, Any],
    path: str,
) -> tuple[datetime, bytes]:
    confirmation_at, created_at_text = _validated_receipt_confirmation_at(
        existing,
        expected=expected,
    )
    resolved = dict(expected)
    resolved["created_at"] = created_at_text
    canonical = _canonical_json_bytes(resolved)
    if canonical != existing:
        raise AutomationConfirmationError(
            f"immutable confirmation artifact conflict: {path}"
        )
    return confirmation_at, canonical


def _create_or_resolve_confirmation_receipt(
    *,
    client: Any,
    key: str,
    path: str,
    payload: dict[str, Any],
    confirmation_at: datetime,
) -> tuple[datetime, bytes]:
    """Create the receipt once or adopt the concurrent writer's valid instant."""

    candidate = _canonical_json_bytes(payload)
    for _attempt in range(3):
        existing = _read_optional_confirmation_object(
            client=client,
            key=key,
            path=path,
        )
        if existing is not None:
            return _validated_existing_receipt(
                existing,
                expected=payload,
                path=path,
            )
        if not _conditionally_create_confirmation_object(
            client=client,
            key=key,
            path=path,
            content=candidate,
        ):
            continue
        persisted = _read_optional_confirmation_object(
            client=client,
            key=key,
            path=path,
        )
        if persisted is None:
            continue
        if persisted != candidate:
            raise AutomationConfirmationError(
                f"immutable confirmation artifact changed after creation: {path}"
            )
        return confirmation_at, persisted
    raise AutomationConfirmationError(
        f"concurrent confirmation artifact creation did not converge: {path}"
    )


def _read_ref_bytes(
    *,
    user_id: UUID,
    session_id: UUID,
    ref: CodeDesignArtifactRef,
) -> bytes:
    client = get_s3_client()
    key = _storage_key(user_id, session_id, ref.path)
    try:
        response = client.get_object(Bucket=settings.R2_GLOBAL_BUCKET, Key=key)
        content = response["Body"].read()
    except Exception as exc:
        raise AutomationConfirmationError(
            f"review input artifact is unavailable: {_relative_path(ref.path)}"
        ) from exc
    if _sha256_bytes(content) != ref.sha256 or len(content) != ref.size_bytes:
        raise AutomationConfirmationError(
            f"review input artifact changed after approval: {_relative_path(ref.path)}"
        )
    return content


def _one_role(
    refs: list[CodeDesignArtifactRef], role: CodeDesignArtifactRole
) -> CodeDesignArtifactRef:
    matches = [ref for ref in refs if ref.role == role]
    if len(matches) != 1:
        raise AutomationConfirmationError(
            f"reviewer input requires exactly one role={role.value}"
        )
    return matches[0]


def _extract_manual_sop_steps(manual_sop_bytes: bytes) -> list[tuple[str, bytes]]:
    try:
        text = manual_sop_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AutomationConfirmationError("manual SOP must be UTF-8") from exc
    headings = list(_HEADING_RE.finditer(text))
    steps: list[tuple[str, bytes]] = []
    seen: set[str] = set()
    for index, heading in enumerate(headings):
        if len(heading.group(1)) != 3:
            continue
        match = _STEP_ID_RE.match(heading.group(2).strip())
        if match is None:
            continue
        step_id = match.group(1)
        if step_id in seen:
            raise AutomationConfirmationError(f"manual SOP repeats step {step_id}")
        seen.add(step_id)
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        steps.append((step_id, text[heading.start() : end].encode("utf-8")))
    if not steps:
        raise AutomationConfirmationError(
            "manual SOP contains no machine-addressable Stage 2 steps"
        )
    return steps


def _artifact_ref(
    *,
    path: str,
    role: CodeDesignArtifactRole,
    stage: CodeDesignStage,
    content: bytes,
    producer_run_id: str,
    metadata: dict[str, Any],
) -> CodeDesignArtifactRef:
    return CodeDesignArtifactRef(
        path=path,
        role=role,
        stage=stage,
        source="authenticated_user_confirmation",
        media_type=guess_type(path)[0] or "application/json",
        sha256=_sha256_bytes(content),
        size_bytes=len(content),
        producer_run_id=producer_run_id,
        metadata=metadata,
    )


def _find_existing_confirmation_run(
    rows: list[Run], source_review_run_id: UUID
) -> Run | None:
    expected_parent = source_review_run_id
    matches = [row for row in rows if row.code_design_parent_run_id == expected_parent]
    if len(matches) > 1:
        raise AutomationConfirmationError(
            "multiple automation-profile confirmation runs exist for one review"
        )
    return matches[0] if matches else None


async def _latest_verified_stage1_review(
    db: AsyncSession,
    *,
    session_id: UUID,
    user_id: UUID,
) -> tuple[Run, StageInputManifest, ArtifactBundle, ReviewResult]:
    stmt = (
        select(Run)
        .where(
            Run.session_id == session_id,
            Run.user_id == user_id,
            Run.status == "completed",
            Run.code_design_stage
            == CodeDesignStage.STAGE1_PROTOCOL_TO_MANUAL_SOP.value,
            Run.code_design_run_kind == CodeDesignRunKind.REVIEW.value,
            Run.is_deleted == false(),
        )
        .order_by(Run.created_at.desc())
    )
    rows = list((await db.execute(stmt)).scalars().all())
    for row in rows:
        try:
            manifest = StageInputManifest.model_validate(row.code_design_input_manifest)
            output = ArtifactBundle.model_validate(row.code_design_output_bundle)
        except Exception:
            continue
        receipts = [
            artifact
            for artifact in output.artifacts
            if artifact.role == CodeDesignArtifactRole.REVIEW_RESULT
        ]
        if len(receipts) != 1:
            continue
        receipt_bytes = _read_ref_bytes(
            user_id=user_id,
            session_id=session_id,
            ref=receipts[0],
        )
        try:
            review = ReviewResult.model_validate_json(receipt_bytes)
        except Exception:
            continue
        bundle_ref = _one_role(
            manifest.allowed_artifacts,
            CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST,
        )
        if (
            manifest.run_kind == CodeDesignRunKind.REVIEW
            and manifest.workflow_id == row.code_design_workflow_id
            and manifest.stage.value == row.code_design_stage
            and output.kind == CodeDesignBundleKind.REVIEW_OUTPUT
            and output.workflow_id == manifest.workflow_id
            and output.stage == manifest.stage
            and output.producer_run_id == str(row.id)
            and output.parent_bundle_id == manifest.upstream_bundle_id
            and review.decision.value == "approved"
            and review.reviewer_run_id == str(row.id)
            and review.workflow_id == manifest.workflow_id
            and review.reviewed_bundle_id == manifest.upstream_bundle_id
            and review.approved_bundle_id == manifest.upstream_bundle_id
            and review.reviewed_bundle_sha256 == bundle_ref.sha256
            and review.approved_bundle_sha256 == bundle_ref.sha256
            and receipts[0].producer_run_id == str(row.id)
            and bundle_ref.metadata.get("workflow_type") == "PCA_ASSEMBLY_V1"
            and bundle_ref.metadata.get("workflow_id") == manifest.workflow_id
            and bundle_ref.metadata.get("bundle_id")
            == manifest.upstream_bundle_id
            and bundle_ref.metadata.get("frozen") is True
        ):
            _read_ref_bytes(user_id=user_id, session_id=session_id, ref=bundle_ref)
            return row, manifest, output, review
    raise AutomationConfirmationError(
        "no current DB-verified approved Stage 1 review is available"
    )


def _validated_existing_result(
    run: Run,
    *,
    user_id: UUID,
    session_id: UUID,
) -> dict[str, Any]:
    if run.status != "completed" or run.user_id != user_id or run.session_id != session_id:
        raise AutomationConfirmationError(
            "existing confirmation run does not belong to this completed session"
        )
    try:
        bundle = ArtifactBundle.model_validate(run.code_design_output_bundle)
    except Exception as exc:
        raise AutomationConfirmationError(
            "existing confirmation run has an invalid output bundle"
        ) from exc
    by_role = {artifact.role: artifact for artifact in bundle.artifacts}
    hardware = by_role.get(CodeDesignArtifactRole.HARDWARE_BINDING)
    draft = by_role.get(CodeDesignArtifactRole.PROTOCOL_ACTION_DRAFT)
    receipt = by_role.get(CodeDesignArtifactRole.OTHER)
    if hardware is None or draft is None or receipt is None:
        raise AutomationConfirmationError(
            "existing confirmation run has an incomplete output bundle"
        )
    persisted: dict[CodeDesignArtifactRole, bytes] = {}
    for ref in (hardware, draft, receipt):
        persisted[ref.role] = _read_ref_bytes(
            user_id=user_id,
            session_id=session_id,
            ref=ref,
        )
    try:
        receipt_payload = json.loads(
            persisted[CodeDesignArtifactRole.OTHER].decode("utf-8")
        )
        profile_id = str(receipt_payload.get("profile_id") or "").strip()
        profile_capability_sha256 = str(
            receipt_payload.get("profile_capability_sha256") or ""
        ).strip()
        validate_confirmation_receipt(receipt_payload)
    except Exception as exc:
        raise AutomationConfirmationError(
            "existing confirmation run has an invalid profile receipt"
        ) from exc
    return {
        "status": "confirmed",
        "profile_id": profile_id,
        "profile_capability_sha256": profile_capability_sha256,
        "confirmation_run_id": str(run.id),
        "hardware_binding": hardware.model_dump(mode="json"),
        "protocol_action_draft": draft.model_dump(mode="json"),
        "confirmation_receipt": receipt.model_dump(mode="json"),
    }


async def confirm_automation_profile(
    db: AsyncSession,
    *,
    session_id: UUID,
    user_id: UUID,
    profile_id: str,
    profile_capability_sha256: str,
    confirmation_fields: Mapping[str, Any],
) -> dict[str, Any]:
    """Create receipt-bound strict inputs after one explicit authenticated action."""

    try:
        profile, profile_reference = resolve_automation_profile(
            profile_id,
            expected_capability_sha256=profile_capability_sha256,
        )
        confirmed_fields = validate_confirmation_fields(
            profile,
            confirmation_fields,
        )
    except AutomationProfileCapabilityError as exc:
        raise AutomationConfirmationError(str(exc)) from exc
    receipt_contract = profile["receipt_contract"]
    materialization = profile["materialization"]
    profile_definition_sha256 = profile["profile_definition_sha256"]
    owned = (
        await db.execute(
            select(Session.id).where(
                Session.id == session_id,
                Session.user_id == user_id,
                Session.is_deleted == false(),
            )
        )
    ).scalar_one_or_none()
    if owned is None:
        raise AutomationConfirmationError("session not found")

    source_review, source_manifest, _source_output, _review = (
        await _latest_verified_stage1_review(
            db,
            session_id=session_id,
            user_id=user_id,
        )
    )
    confirmation_run_id = uuid5(
        NAMESPACE_URL,
        (
            f"aio-dna:{session_id}:{source_review.id}:{profile_id}:"
            f"{profile_definition_sha256}"
        ),
    )
    existing_rows = list(
        (
            await db.execute(
                select(Run).where(
                    Run.id == confirmation_run_id,
                    Run.session_id == session_id,
                    Run.user_id == user_id,
                    Run.is_deleted == false(),
                )
            )
        ).scalars().all()
    )
    existing = _find_existing_confirmation_run(existing_rows, source_review.id)
    if existing is not None:
        return _validated_existing_result(
            existing,
            user_id=user_id,
            session_id=session_id,
        )

    refs = source_manifest.allowed_artifacts
    bundle_ref = _one_role(refs, CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST)
    manual_ref = _one_role(refs, CodeDesignArtifactRole.MANUAL_SOP)
    parameter_ref = _one_role(
        refs, CodeDesignArtifactRole.PROTOCOL_PARAMETER_MANIFEST
    )
    review_ref = _one_role(
        ArtifactBundle.model_validate(source_review.code_design_output_bundle).artifacts,
        CodeDesignArtifactRole.REVIEW_RESULT,
    )
    manual_bytes = _read_ref_bytes(
        user_id=user_id, session_id=session_id, ref=manual_ref
    )
    parameter_bytes = _read_ref_bytes(
        user_id=user_id, session_id=session_id, ref=parameter_ref
    )
    _read_ref_bytes(user_id=user_id, session_id=session_id, ref=bundle_ref)
    _read_ref_bytes(user_id=user_id, session_id=session_id, ref=review_ref)
    try:
        parameter = json.loads(parameter_bytes)
    except Exception as exc:
        raise AutomationConfirmationError("invalid protocol parameter manifest") from exc
    workflow_id = str(parameter.get("workflow_id") or "")
    if (
        not workflow_id
        or workflow_id != source_manifest.workflow_id
        or parameter.get("workflow_type") != "PCA_ASSEMBLY_V1"
        or parameter.get("status") != "ready"
    ):
        raise AutomationConfirmationError(
            "protocol parameter manifest is not ready for the reviewed workflow"
        )
    workflow_type = str(parameter["workflow_type"])
    if workflow_type not in profile["applicable_workflow_types"]:
        raise AutomationConfirmationError(
            "selected automation profile does not support the reviewed workflow type"
        )

    event_id = uuid5(
        NAMESPACE_URL,
        f"aio-dna:{confirmation_run_id}:authenticated-confirmation-event",
    )
    confirmation_ref = f"run-event:{event_id}"
    declared_resources = []
    for resource in materialization["resources"]:
        declared_resources.append(
            {
                **dict(resource),
                "confirmed": True,
                "confirmation_ref": confirmation_ref,
            }
        )
    declared_inventory = []
    for inventory in materialization["well_inventory"]:
        declared_inventory.append(
            {
                **dict(inventory),
                "confirmed": True,
                "confirmation_ref": confirmation_ref,
                "concentration_confirmed": True,
                "concentration_confirmation_ref": confirmation_ref,
            }
        )
    binding_payload = AlphaToolHardwareBindingV2.model_validate(
        {
            "schema_version": "alphatool_hardware_binding.v2",
            "workflow_type": workflow_type,
            "binding_id": materialization["binding_id"],
            "status": "confirmed",
            "confirmed_by_user": True,
            "confirmation_ref": confirmation_ref,
            "resources": declared_resources,
            "well_inventory": declared_inventory,
            "resume_checkpoints": [],
            "unresolved": [],
        }
    ).model_dump(mode="json", exclude_none=True)
    binding_bytes = _canonical_json_bytes(binding_payload)

    actions: list[dict[str, Any]] = []
    previous_action_id: str | None = None
    for index, (step_id, content) in enumerate(
        _extract_manual_sop_steps(manual_bytes), start=1
    ):
        digest = _sha256_bytes(content)
        action_id = f"pause_{index:03d}"
        actions.append(
            {
                "action_type": "Pause",
                "action_id": action_id,
                "manual_sop_step_id": step_id,
                "manual_sop_step_sha256": digest,
                "depends_on": [previous_action_id] if previous_action_id else [],
                "operator_instruction": content.decode("utf-8"),
                "operator_instruction_sha256": digest,
                "confirmed_manual_intervention": True,
            }
        )
        previous_action_id = action_id
    draft_payload = ProtocolActionDraftV2.model_validate(
        {
            "schema_version": "protocol_action_draft.v2",
            "workflow_type": workflow_type,
            "draft_id": materialization["draft_id"],
            "status": "confirmed",
            "confirmed_by_user": True,
            "confirmation_ref": confirmation_ref,
            "protocol_parameter_manifest_sha256": _sha256_bytes(parameter_bytes),
            "manual_sop_sha256": _sha256_bytes(manual_bytes),
            "hardware_binding_sha256": _sha256_bytes(binding_bytes),
            "actions": actions,
            "unsupported": [],
            "unresolved": [],
        }
    ).model_dump(mode="json", exclude_none=True)
    draft_bytes = _canonical_json_bytes(draft_payload)

    profile_revision = profile_definition_sha256.split(":", 1)[-1][:16]
    base_path = (
        f"output/strict_v2/confirmations/{workflow_id}/"
        f"{source_review.id}/{profile_id}-{profile_revision}"
    )
    hardware_path = f"{base_path}/alphatool_hardware_binding.json"
    draft_path = f"{base_path}/protocol_action_draft.json"
    receipt_path = f"{base_path}/automation_confirmation_receipt.json"
    confirmation_at = datetime.now(timezone.utc)
    receipt_payload = {
        "schema_version": receipt_contract["schema_version"],
        "profile_id": profile_id,
        "profile_capability_path": profile_reference["path"],
        "profile_capability_sha256": profile_reference["sha256"],
        "profile_definition_sha256": profile_definition_sha256,
        "scope": receipt_contract["scope"],
        "workflow_id": workflow_id,
        "source_review_run_id": str(source_review.id),
        "reviewed_bundle_id": source_manifest.upstream_bundle_id,
        "reviewed_bundle_sha256": bundle_ref.sha256,
        "confirmation_run_id": str(confirmation_run_id),
        "confirmation_event_id": str(event_id),
        "confirmation_ref": confirmation_ref,
        "confirmed_by_user_id": str(user_id),
        "confirmation_fields": confirmed_fields,
        "created_at": confirmation_at.isoformat(),
        "artifacts": {
            "hardware_binding": {
                "path": hardware_path,
                "sha256": _sha256_bytes(binding_bytes),
            },
            "protocol_action_draft": {
                "path": draft_path,
                "sha256": _sha256_bytes(draft_bytes),
            },
        },
    }
    # Preserve the established flat receipt fields while deriving their names
    # and values from the profile contract. Consumers can migrate to the typed
    # confirmation_fields object without invalidating existing audit semantics.
    receipt_payload.update(confirmed_fields)

    client = get_s3_client()
    receipt_key = _storage_key(user_id, session_id, receipt_path)
    confirmation_at, receipt_bytes = _create_or_resolve_confirmation_receipt(
        client=client,
        key=receipt_key,
        path=receipt_path,
        payload=receipt_payload,
        confirmation_at=confirmation_at,
    )

    for path, content in (
        (hardware_path, binding_bytes),
        (draft_path, draft_bytes),
        (receipt_path, receipt_bytes),
    ):
        key = _storage_key(user_id, session_id, path)
        _create_or_validate_confirmation_object(
            client=client,
            key=key,
            path=path,
            content=content,
        )

    stage = CodeDesignStage.STAGE1_PROTOCOL_TO_MANUAL_SOP
    run_id_text = str(confirmation_run_id)
    common_metadata = {
        "workflow_id": workflow_id,
        "workflow_type": workflow_type,
        "confirmation_ref": confirmation_ref,
        "confirmation_event_id": str(event_id),
        "profile_id": profile_id,
        "profile_capability_path": profile_reference["path"],
        "profile_capability_sha256": profile_reference["sha256"],
        "profile_definition_sha256": profile_definition_sha256,
    }
    hardware_artifact = _artifact_ref(
        path=hardware_path,
        role=CodeDesignArtifactRole.HARDWARE_BINDING,
        stage=stage,
        content=binding_bytes,
        producer_run_id=run_id_text,
        metadata={
            **common_metadata,
            "schema_version": "alphatool_hardware_binding.v2",
        },
    )
    draft_artifact = _artifact_ref(
        path=draft_path,
        role=CodeDesignArtifactRole.PROTOCOL_ACTION_DRAFT,
        stage=stage,
        content=draft_bytes,
        producer_run_id=run_id_text,
        metadata={
            **common_metadata,
            "schema_version": "protocol_action_draft.v2",
            "protocol_parameter_manifest_sha256": _sha256_bytes(parameter_bytes),
            "manual_sop_sha256": _sha256_bytes(manual_bytes),
            "hardware_binding_sha256": _sha256_bytes(binding_bytes),
        },
    )
    receipt_artifact = _artifact_ref(
        path=receipt_path,
        role=CodeDesignArtifactRole.OTHER,
        stage=stage,
        content=receipt_bytes,
        producer_run_id=run_id_text,
        metadata={
            **common_metadata,
            "schema_version": receipt_contract["schema_version"],
        },
    )
    input_manifest = StageInputManifest(
        workflow_id=workflow_id,
        stage=stage,
        run_kind=CodeDesignRunKind.REVIEW,
        upstream_bundle_id=source_manifest.upstream_bundle_id,
        allowed_artifacts=[bundle_ref, review_ref, parameter_ref, manual_ref],
        required_artifact_roles=[
            CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST,
            CodeDesignArtifactRole.REVIEW_RESULT,
            CodeDesignArtifactRole.PROTOCOL_PARAMETER_MANIFEST,
            CodeDesignArtifactRole.MANUAL_SOP,
        ],
        prompt_directives=list(materialization["prompt_directives"]),
        created_at=confirmation_at,
    )
    output_manifest = StageOutputManifest(
        workflow_id=workflow_id,
        stage=stage,
        run_kind=CodeDesignRunKind.REVIEW,
        produced_artifacts=[hardware_artifact, draft_artifact, receipt_artifact],
        created_at=confirmation_at,
    )
    output_bundle = ArtifactBundle(
        bundle_id=f"confirmation_{confirmation_run_id.hex}",
        workflow_id=workflow_id,
        stage=stage,
        kind=CodeDesignBundleKind.REVIEW_OUTPUT,
        producer_run_id=run_id_text,
        parent_bundle_id=source_manifest.upstream_bundle_id,
        input_manifest_id=input_manifest.manifest_id,
        artifacts=[hardware_artifact, draft_artifact, receipt_artifact],
        output_manifest=output_manifest,
        frozen=True,
        summary=str(materialization["output_summary"]),
        created_at=confirmation_at,
    )
    run = Run(
        id=confirmation_run_id,
        session_id=session_id,
        user_id=user_id,
        status="completed",
        started_at=confirmation_at,
        ended_at=confirmation_at,
        code_design_workflow_id=workflow_id,
        code_design_stage=stage.value,
        code_design_run_kind=CodeDesignRunKind.REVIEW.value,
        code_design_parent_run_id=source_review.id,
        code_design_input_manifest=input_manifest.model_dump(mode="json"),
        code_design_output_bundle=output_bundle.model_dump(mode="json"),
        created_at=confirmation_at,
        updated_at=confirmation_at,
    )
    event = RunEvent(
        id=event_id,
        run_id=confirmation_run_id,
        event_type="automation_hardware_action_confirmation",
        seq=1,
        payload={
            "schema_version": receipt_contract["event_schema_version"],
            "profile_id": profile_id,
            "profile_capability_path": profile_reference["path"],
            "profile_capability_sha256": profile_reference["sha256"],
            "profile_definition_sha256": profile_definition_sha256,
            "confirmation_fields": confirmed_fields,
            "scope": receipt_contract["scope"],
            "workflow_id": workflow_id,
            "source_review_run_id": str(source_review.id),
            "confirmed_by_user_id": str(user_id),
            "confirmation_ref": confirmation_ref,
            "hardware_binding_sha256": hardware_artifact.sha256,
            "protocol_action_draft_sha256": draft_artifact.sha256,
        },
        started_at=confirmation_at,
        finished_at=confirmation_at,
        duration_ms=0,
        created_at=confirmation_at,
    )
    try:
        db.add(run)
        db.add(event)
        await db.flush()
        await upsert_artifacts_for_run(
            db,
            session_id=session_id,
            run_id=confirmation_run_id,
            objects=[
                R2ObjectMeta(
                    key=_storage_key(user_id, session_id, path),
                    size_bytes=len(content),
                    content_type="application/json",
                    sha256=_sha256_bytes(content),
                )
                for path, content in (
                    (hardware_path, binding_bytes),
                    (draft_path, draft_bytes),
                    (receipt_path, receipt_bytes),
                )
            ],
            source_tool="authenticated_automation_confirmation",
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        concurrent_rows = list(
            (
                await db.execute(
                    select(Run).where(
                        Run.id == confirmation_run_id,
                        Run.session_id == session_id,
                        Run.user_id == user_id,
                        Run.is_deleted == false(),
                    )
                )
            ).scalars().all()
        )
        concurrent = _find_existing_confirmation_run(
            concurrent_rows,
            source_review.id,
        )
        if concurrent is None:
            raise AutomationConfirmationError(
                "confirmation persistence conflict did not resolve to the "
                "deterministic run"
            ) from exc
        return _validated_existing_result(
            concurrent,
            user_id=user_id,
            session_id=session_id,
        )
    return _validated_existing_result(
        run,
        user_id=user_id,
        session_id=session_id,
    )


__all__ = [
    "AutomationConfirmationError",
    "confirm_automation_profile",
]
