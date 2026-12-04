"""Trusted materialization of approved sequence-identity artifacts.

The language model may prepare an expert-review card, but it must never be able
to turn a pending sequence identity into an approved one by writing JSON.  This
module implements that transition in worker code.  It validates a hash-bound
review declaration against the exact pending artifact bytes and returns two new
immutable artifacts: the approved identity and an audit receipt.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Mapping, NoReturn

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from contracts.sequence_identity import SequenceIdentityV3, normalize_sha256


_SHA256_PATTERN = r"^[0-9a-f]{64}$"
_V3_KEYS = frozenset(SequenceIdentityV3.model_fields)


class SequenceIdentityApprovalError(RuntimeError):
    """Fail-closed approval error with a stable audit code."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class SequenceIdentityReviewBinding(BaseModel):
    """Exact identity declaration carried by ``sequence_selection`` data."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["sequence_identity.v3"]
    artifact_path: str = Field(min_length=1)
    artifact_sha256: str = Field(pattern=_SHA256_PATTERN)
    selected_sequence_sha256: str = Field(pattern=_SHA256_PATTERN)
    source_accession: str = Field(min_length=1)
    requested_target: str = Field(min_length=1)

    @field_validator("artifact_sha256", "selected_sequence_sha256", mode="before")
    @classmethod
    def normalize_hash(cls, value: Any) -> str:
        return normalize_sha256(str(value or ""))

    @field_validator("artifact_path", "source_accession", "requested_target")
    @classmethod
    def strip_nonempty(cls, value: str) -> str:
        normalized = str(value or "").strip()
        if not normalized:
            raise ValueError("value must not be blank")
        return normalized


class SequenceIdentityApprovalProvenance(BaseModel):
    """How trusted worker code obtained a V3 approval decision.

    The normal path is a direct, explicit response to the hash-bound V3
    review.  The only derived path is deliberately narrow: a selected-identity
    child can inherit the prior candidate-set decision *only* after the caller
    has verified its receipt and every identity linkage.  Keeping this data in
    the immutable approval receipt prevents history from misrepresenting a
    derived approval as a second human interaction.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_mode: Literal[
        "human_explicit_review",
        "candidate_set_receipt_linked_auto_materialization",
    ] = "human_explicit_review"
    source_candidate_set_receipt_sha256: str | None = None
    selected_candidate_id: str | None = None
    source_control_todo_id: str | None = None
    workflow_run_id: str | None = None
    workflow_instance_id: str | None = None
    candidate_accession: str | None = None
    candidate_sequence_sha256: str | None = None
    candidate_requested_target: str | None = None

    @field_validator(
        "source_candidate_set_receipt_sha256",
        "candidate_sequence_sha256",
        mode="before",
    )
    @classmethod
    def normalize_prefixed_hash(cls, value: Any) -> str | None:
        if value is None:
            return None
        normalized = normalize_sha256(str(value or ""))
        return "sha256:" + normalized

    @field_validator(
        "selected_candidate_id",
        "source_control_todo_id",
        "workflow_run_id",
        "workflow_instance_id",
        "candidate_accession",
        "candidate_requested_target",
    )
    @classmethod
    def strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = str(value).strip()
        if not normalized:
            raise ValueError("linkage value must not be blank")
        return normalized

    @model_validator(mode="after")
    def validate_mode_linkage(self) -> "SequenceIdentityApprovalProvenance":
        linkage_fields = (
            "source_candidate_set_receipt_sha256",
            "selected_candidate_id",
            "source_control_todo_id",
            "workflow_run_id",
            "workflow_instance_id",
            "candidate_accession",
            "candidate_sequence_sha256",
            "candidate_requested_target",
        )
        present = [field for field in linkage_fields if getattr(self, field) is not None]
        if self.approval_mode == "human_explicit_review":
            if present:
                raise ValueError(
                    "human_explicit_review must not carry candidate-set linkage"
                )
            return self
        missing = [field for field in linkage_fields if getattr(self, field) is None]
        if missing:
            raise ValueError(
                "candidate-set receipt-linked approval requires: " + ", ".join(missing)
            )
        return self


@dataclass(frozen=True)
class ApprovalMaterialization:
    """Validated bytes and destinations ready for immutable workspace writes."""

    original_path: str
    approved_path: str
    receipt_path: str
    approved_bytes: bytes
    receipt_bytes: bytes
    approved_sha256: str
    receipt: dict[str, Any]


def _fail(code: str, message: str) -> NoReturn:
    raise SequenceIdentityApprovalError(code, message)


def _approval_provenance(
    value: Mapping[str, Any] | SequenceIdentityApprovalProvenance | None,
) -> SequenceIdentityApprovalProvenance:
    """Validate worker-supplied provenance before it enters an audit receipt."""

    if value is None:
        return SequenceIdentityApprovalProvenance()
    try:
        if isinstance(value, SequenceIdentityApprovalProvenance):
            return value
        if not isinstance(value, Mapping):
            raise TypeError("approval provenance must be an object")
        return SequenceIdentityApprovalProvenance.model_validate(dict(value))
    except Exception as exc:
        _fail("invalid_approval_provenance", f"invalid approval provenance: {exc}")


def _duplicate_rejecting_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _fail("duplicate_json_key", f"duplicate JSON key is not allowed: {key}")
        result[key] = value
    return result


def _load_strict_json(raw: bytes) -> dict[str, Any]:
    if len(raw) > 1_000_000:
        _fail("identity_artifact_too_large", "sequence identity artifact exceeds 1 MB")
    try:
        decoded = raw.decode("utf-8")
        payload = json.loads(decoded, object_pairs_hook=_duplicate_rejecting_object)
    except SequenceIdentityApprovalError:
        raise
    except Exception as exc:
        _fail("invalid_identity_json", f"identity artifact is not strict UTF-8 JSON: {exc}")
    if not isinstance(payload, dict):
        _fail("invalid_identity_json", "identity artifact root must be an object")
    return payload


def _canonical_json(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        _fail("non_canonical_review_response", f"review response is not canonical JSON: {exc}")


def _artifact_json(value: dict[str, Any]) -> bytes:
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


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _approval_tokens(response: Any) -> list[bool]:
    approved_values = {
        "approved",
        "approve",
        "approve_continue",
        "accepted",
        "accept",
        "accept_current",
        "confirm",
        "confirmed",
        "confirm_continue",
        "confirm_approved",
    }

    def token_is_approved(value: Any) -> bool:
        token = str(value or "").strip().lower()
        # This is a trust boundary, not a UI-label heuristic. Dynamic option
        # ids must be normalized by the caller to one of these closed values;
        # prefix matching would misclassify e.g. ``confirmed_reject``.
        return token in approved_values

    if isinstance(response, str):
        return [token_is_approved(response)]
    if not isinstance(response, dict):
        return []

    allowed = {"approved", "decision", "status", "id", "action"}
    extras = sorted(str(key) for key in response if key not in allowed)
    if extras:
        _fail(
            "ambiguous_review_response",
            f"sequence identity approval response has unsupported fields: {extras}",
        )

    decisions: list[bool] = []
    if "approved" in response:
        if not isinstance(response["approved"], bool):
            _fail("ambiguous_review_response", "response.approved must be boolean")
        decisions.append(response["approved"])
    for key in ("decision", "status", "id", "action"):
        if key in response:
            decisions.append(token_is_approved(response[key]))
    return decisions


def _require_explicit_approval(response: Any) -> None:
    decisions = _approval_tokens(response)
    if not decisions or not all(decisions):
        _fail(
            "review_not_explicitly_approved",
            "sequence identity materialization requires one unambiguous explicit approval",
        )


def sequence_identity_review_is_declared(review_input: Any) -> bool:
    """Whether a sequence-selection review claims a V3 identity artifact.

    Reviews for ordinary sequence libraries remain compatible: a candidate card
    with no identity declaration returns ``False``.  Once any identity/V3 marker
    is present, however, callers must materialize it successfully or fail closed.
    """

    if not isinstance(review_input, dict):
        return False
    if str(review_input.get("review_type") or "").strip() != "sequence_selection":
        return False
    data = review_input.get("data")
    if not isinstance(data, dict):
        return False
    if "sequence_identity" in data or "identity_artifact" in data:
        return True
    if str(data.get("schema_version") or "").strip() == "sequence_identity.v3":
        return True
    if any(key in data for key in ("identity_artifact_path", "identity_artifact_sha256")):
        return True
    artifacts = data.get("artifacts")
    return isinstance(artifacts, dict) and "identity" in artifacts


def sequence_identity_review_has_v3_marker(review_input: Any) -> bool:
    """Whether a review structurally claims to approve a V3 identity.

    This is intentionally broader than ``sequence_identity_review_is_declared``:
    malformed model-authored aliases must be caught before an interrupt reaches
    the user, while only the canonical ``data.sequence_identity`` object is
    accepted by the materialization boundary.
    """

    if not isinstance(review_input, dict):
        return False
    data = review_input.get("data")
    if not isinstance(data, dict):
        return False
    # Detect identity claims independently of ``review_type``.  Otherwise an
    # executor could relabel an otherwise complete V3 payload as a generic
    # review and bypass the sequence-identity approval boundary entirely.
    if (
        "sequence_identity" in data
        or "identity_artifact" in data
        or str(data.get("schema_version") or "").strip()
        == "sequence_identity.v3"
        or any(
            key in data
            for key in ("identity_artifact_path", "identity_artifact_sha256")
        )
        or (
            isinstance(data.get("artifacts"), dict)
            and "identity" in data["artifacts"]
        )
    ):
        return True
    if str(data.get("decision_requested") or "").strip() == (
        "sequence_identity_confirmation"
    ):
        return True
    if any(
        key in data
        for key in (
            "pending_identity",
            "pending_identity_artifact",
            "sequence_identity_artifact",
        )
    ):
        return True

    def contains_schema_marker(value: Any, depth: int = 0) -> bool:
        if depth > 4:
            return False
        if isinstance(value, dict):
            if str(value.get("schema_version") or "").strip() == (
                "sequence_identity.v3"
            ):
                return True
            return any(
                contains_schema_marker(item, depth + 1) for item in value.values()
            )
        if isinstance(value, list):
            return any(contains_schema_marker(item, depth + 1) for item in value)
        return False

    return contains_schema_marker(data)


def _review_binding(review_input: dict[str, Any]) -> SequenceIdentityReviewBinding:
    if str(review_input.get("review_type") or "").strip() != "sequence_selection":
        _fail("wrong_review_type", "identity approval requires review_type=sequence_selection")
    data = review_input.get("data")
    if not isinstance(data, dict):
        _fail("missing_review_data", "sequence_selection data must be an object")
    if "identity_artifact" in data or any(
        key in data for key in ("identity_artifact_path", "identity_artifact_sha256")
    ):
        _fail(
            "ambiguous_identity_binding",
            "legacy/parallel identity binding fields are not allowed beside data.sequence_identity",
        )
    raw_binding = data.get("sequence_identity")
    if not isinstance(raw_binding, dict):
        _fail(
            "missing_identity_binding",
            "V3 sequence review must carry data.sequence_identity",
        )
    try:
        binding = SequenceIdentityReviewBinding.model_validate(raw_binding)
    except Exception as exc:
        _fail("invalid_identity_binding", f"invalid data.sequence_identity binding: {exc}")

    duplicate_checks: list[tuple[str, Any, str]] = [
        ("requested_target", data.get("requested_target"), binding.requested_target),
        ("sequence_sha256", data.get("sequence_sha256"), binding.selected_sequence_sha256),
        ("source_accession", data.get("source_accession"), binding.source_accession),
    ]
    selected = data.get("selected_sequence")
    if isinstance(selected, dict):
        duplicate_checks.append(
            ("selected_sequence.sha256", selected.get("sha256"), binding.selected_sequence_sha256)
        )
    source = data.get("source")
    if isinstance(source, dict):
        source_value = source.get("accession_version") or source.get("accession")
        duplicate_checks.append(("source.accession", source_value, binding.source_accession))
    recommended = data.get("recommended_candidate")
    if isinstance(recommended, dict):
        duplicate_checks.extend(
            [
                (
                    "recommended_candidate.accession",
                    recommended.get("source_accession") or recommended.get("accession"),
                    binding.source_accession,
                ),
                (
                    "recommended_candidate.sequence_sha256",
                    recommended.get("sequence_sha256"),
                    binding.selected_sequence_sha256,
                ),
            ]
        )
    artifacts = data.get("artifacts")
    if not isinstance(artifacts, dict):
        _fail(
            "missing_review_artifacts",
            "V3 sequence review must carry data.artifacts",
        )
    identity_artifact = artifacts.get("identity")
    if not isinstance(identity_artifact, str) or not identity_artifact.strip():
        _fail(
            "missing_review_identity_artifact",
            "V3 sequence review must carry data.artifacts.identity",
        )
    duplicate_checks.append(
        ("artifacts.identity", identity_artifact, binding.artifact_path)
    )

    for field, observed, expected in duplicate_checks:
        if observed in (None, ""):
            continue
        observed_text = str(observed).strip()
        if field.endswith("sha256") or field == "sequence_sha256":
            observed_text = normalize_sha256(observed_text)
        if observed_text != expected:
            _fail(
                "ambiguous_identity_binding",
                f"review data {field} does not match data.sequence_identity",
            )
    return binding


def sequence_identity_review_data_sha256(review_input: dict[str, Any]) -> str:
    """Hash the complete, validated resolver review data canonically.

    The compact ``data.sequence_identity`` binding protects the pending
    artifact itself.  This digest additionally binds the complete evidence
    card (candidate rows, recommendation, provenance, and artifact map) so an
    executor cannot rebuild a smaller-but-valid approval card.
    """

    _review_binding(review_input)
    return _sha256(_canonical_json(review_input["data"]))


def sequence_identity_artifact_path(
    review_input: dict[str, Any], workspace_root: str
) -> str:
    """Return the validated absolute sandbox path declared by a review."""

    binding = _review_binding(review_input)
    return normalize_workspace_artifact_path(workspace_root, binding.artifact_path)


def normalize_workspace_artifact_path(workspace_root: str, artifact_path: str) -> str:
    """Lexically constrain a sandbox artifact path to the current workspace."""

    root = posixpath.normpath(str(workspace_root or "").strip())
    if not root.startswith("/") or root == "/":
        _fail("invalid_workspace_root", "workspace root must be a non-root absolute path")
    raw = str(artifact_path or "").strip()
    if not raw or "\x00" in raw:
        _fail("invalid_artifact_path", "identity artifact path is empty or invalid")
    pure = PurePosixPath(raw)
    if ".." in pure.parts:
        _fail("workspace_path_escape", "identity artifact path must not contain '..'")
    candidate = posixpath.normpath(raw if pure.is_absolute() else posixpath.join(root, raw))
    if candidate != root and not candidate.startswith(root.rstrip("/") + "/"):
        _fail("workspace_path_escape", "identity artifact path escapes the current workspace")
    if not candidate.endswith("_sequence_identity.json") and not candidate.endswith(
        "/sequence_identity.json"
    ):
        _fail(
            "invalid_identity_artifact_name",
            "identity artifact must end with _sequence_identity.json or /sequence_identity.json",
        )
    return candidate


def _approved_paths(identity_path: str) -> tuple[str, str]:
    base = identity_path[: -len(".json")]
    return f"{base}_approved.json", f"{base}_approval_receipt.json"


def prepare_sequence_identity_approval(
    *,
    workspace_root: str,
    review_input: dict[str, Any],
    expert_response: Any,
    original_bytes: bytes,
    approval_provenance: Mapping[str, Any] | SequenceIdentityApprovalProvenance | None = None,
    approved_at: datetime | None = None,
) -> ApprovalMaterialization:
    """Validate and prepare an immutable pending→approved transition."""

    _require_explicit_approval(expert_response)
    provenance = _approval_provenance(approval_provenance)
    binding = _review_binding(review_input)
    normalized_original_path = normalize_workspace_artifact_path(
        workspace_root, binding.artifact_path
    )
    root = posixpath.normpath(str(workspace_root).strip())
    original_path = posixpath.relpath(normalized_original_path, root)
    actual_file_hash = _sha256(original_bytes)
    if actual_file_hash != binding.artifact_sha256:
        _fail("identity_artifact_hash_mismatch", "pending identity file hash changed after review")

    payload = _load_strict_json(original_bytes)
    extra_keys = sorted(set(payload) - _V3_KEYS)
    if extra_keys:
        _fail(
            "identity_artifact_has_extra_fields",
            f"strict SequenceIdentityV3 artifact has unsupported fields: {extra_keys}",
        )
    try:
        identity = SequenceIdentityV3.model_validate(payload)
    except Exception as exc:
        _fail("invalid_sequence_identity_v3", f"pending artifact violates SequenceIdentityV3: {exc}")

    if identity.selection_status != "pending":
        _fail(
            "identity_not_pending",
            "only a pending sequence identity can be materialized as approved",
        )
    if identity.requested_target != binding.requested_target:
        _fail("requested_target_mismatch", "review target does not match pending identity")
    if identity.selected_sequence.sha256 != binding.selected_sequence_sha256:
        _fail("selected_sequence_hash_mismatch", "review sequence hash does not match pending identity")
    exact_accession = identity.source.accession_version or identity.source.accession
    if not exact_accession or exact_accession != binding.source_accession:
        _fail("source_accession_mismatch", "review accession does not match pending identity")
    if provenance.approval_mode == "candidate_set_receipt_linked_auto_materialization":
        data = review_input.get("data")
        if not isinstance(data, Mapping):  # pragma: no cover - _review_binding already checks
            _fail("approval_provenance_identity_mismatch", "review data is missing")
        reviewed_candidate_id = str(data.get("selected_candidate_id") or "").strip()
        if (
            not reviewed_candidate_id
            or provenance.selected_candidate_id != reviewed_candidate_id
            or provenance.candidate_accession != exact_accession
            or provenance.candidate_sequence_sha256
            != "sha256:" + identity.selected_sequence.sha256
            or provenance.candidate_requested_target != identity.requested_target
        ):
            _fail(
                "approval_provenance_identity_mismatch",
                "candidate-set approval provenance does not bind this V3 identity",
            )

    approved_payload = identity.model_dump(mode="json")
    approved_payload["selection_status"] = "approved"
    # The sequence-selection decision approves the exact selected bytes/hash,
    # regardless of alphabet.  A protein target may still require a separately
    # verified protein→DNA derivation, but it no longer requires re-confirming
    # the already hash-bound protein identity.
    approved_payload["requires_sequence_confirmation"] = False
    try:
        approved_identity = SequenceIdentityV3.model_validate(approved_payload)
    except Exception as exc:  # pragma: no cover - defensive contract guard
        _fail("invalid_approved_identity", f"approved identity violates SequenceIdentityV3: {exc}")
    approved_bytes = _artifact_json(approved_identity.model_dump(mode="json"))
    approved_sha256 = "sha256:" + _sha256(approved_bytes)
    approved_path, receipt_path = _approved_paths(original_path)

    timestamp = approved_at or datetime.now(timezone.utc)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    timestamp = timestamp.astimezone(timezone.utc)
    response_sha256 = "sha256:" + _sha256(_canonical_json(expert_response))
    binding_sha256 = "sha256:" + _sha256(
        _canonical_json(binding.model_dump(mode="json"))
    )
    receipt: dict[str, Any] = {
        "schema_version": "sequence_identity_approval_receipt.v1",
        "decision": "approved",
        "review_type": "sequence_selection",
        "created_at": timestamp.isoformat().replace("+00:00", "Z"),
        "review_response_sha256": response_sha256,
        "review_binding_sha256": binding_sha256,
        "source_identity": {
            "path": original_path,
            "sha256": "sha256:" + actual_file_hash,
        },
        "approved_identity": {
            "path": approved_path,
            "sha256": approved_sha256,
        },
        "selected_sequence_sha256": "sha256:" + identity.selected_sequence.sha256,
        "source_accession": exact_accession,
        "requested_target": identity.requested_target,
    }
    if provenance.approval_mode == "candidate_set_receipt_linked_auto_materialization":
        # Do not substitute the synthetic "approved" response for the human
        # choice.  The immutable receipt names exactly which earlier
        # candidate-set selection authorized this derived transition.
        receipt.update(
            {
                "approval_mode": provenance.approval_mode,
                "source_candidate_set_receipt_sha256": (
                    provenance.source_candidate_set_receipt_sha256
                ),
                "selected_candidate_id": provenance.selected_candidate_id,
                "candidate_set_selection_linkage": {
                    "source_control_todo_id": provenance.source_control_todo_id,
                    "workflow_run_id": provenance.workflow_run_id,
                    "workflow_instance_id": provenance.workflow_instance_id,
                    "accession": provenance.candidate_accession,
                    "sequence_sha256": provenance.candidate_sequence_sha256,
                    "requested_target": provenance.candidate_requested_target,
                },
            }
        )
    return ApprovalMaterialization(
        original_path=original_path,
        approved_path=approved_path,
        receipt_path=receipt_path,
        approved_bytes=approved_bytes,
        receipt_bytes=_artifact_json(receipt),
        approved_sha256=approved_sha256,
        receipt=receipt,
    )


def _local_workspace_path(workspace_root: Path, sandbox_path: str) -> Path:
    root = workspace_root.resolve(strict=True)
    raw = Path(sandbox_path)
    if raw.is_absolute():
        candidate = raw.resolve(strict=False)
    else:
        candidate = (root / raw).resolve(strict=False)
    try:
        candidate.relative_to(root)
    except ValueError:
        _fail("workspace_path_escape", "local artifact path escapes the workspace")
    return candidate


def _receipt_replay_matches(existing: bytes, expected: bytes) -> bool:
    """Allow crash/retry replay of the same approval with its first timestamp."""

    try:
        actual_payload = _load_strict_json(existing)
        expected_payload = _load_strict_json(expected)
    except SequenceIdentityApprovalError:
        return False
    if set(actual_payload) != set(expected_payload):
        return False
    for key, value in expected_payload.items():
        if key != "created_at" and actual_payload.get(key) != value:
            return False
    try:
        created_at = datetime.fromisoformat(
            str(actual_payload.get("created_at") or "").replace("Z", "+00:00")
        )
    except ValueError:
        return False
    return created_at.tzinfo is not None


def _write_immutable(
    path: Path,
    content: bytes,
    *,
    allow_receipt_replay: bool = False,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.is_symlink():
            _fail("immutable_artifact_conflict", f"refusing to overwrite existing artifact: {path}")
        existing = path.read_bytes()
        if existing != content and not (
            allow_receipt_replay and _receipt_replay_matches(existing, content)
        ):
            _fail("immutable_artifact_conflict", f"refusing to overwrite existing artifact: {path}")
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        offset = 0
        while offset < len(content):
            offset += os.write(fd, content[offset:])
        os.fsync(fd)
    finally:
        os.close(fd)


def materialize_sequence_identity_approval(
    *,
    workspace_root: Path,
    review_input: dict[str, Any],
    expert_response: Any,
    approval_provenance: Mapping[str, Any] | SequenceIdentityApprovalProvenance | None = None,
    approved_at: datetime | None = None,
) -> ApprovalMaterialization:
    """Filesystem convenience wrapper used by local worker/helper tests."""

    binding = _review_binding(review_input)
    original = _local_workspace_path(workspace_root, binding.artifact_path)
    if original.is_symlink() or not original.is_file():
        _fail("identity_artifact_not_regular_file", "pending identity must be a regular file")
    prepared = prepare_sequence_identity_approval(
        workspace_root=str(workspace_root),
        review_input=review_input,
        expert_response=expert_response,
        original_bytes=original.read_bytes(),
        approval_provenance=approval_provenance,
        approved_at=approved_at,
    )
    approved = _local_workspace_path(workspace_root, prepared.approved_path)
    receipt = _local_workspace_path(workspace_root, prepared.receipt_path)
    _write_immutable(approved, prepared.approved_bytes)
    _write_immutable(
        receipt,
        prepared.receipt_bytes,
        allow_receipt_replay=True,
    )
    return prepared


__all__ = [
    "ApprovalMaterialization",
    "SequenceIdentityApprovalError",
    "SequenceIdentityApprovalProvenance",
    "SequenceIdentityReviewBinding",
    "materialize_sequence_identity_approval",
    "normalize_workspace_artifact_path",
    "prepare_sequence_identity_approval",
    "sequence_identity_artifact_path",
    "sequence_identity_review_data_sha256",
    "sequence_identity_review_has_v3_marker",
    "sequence_identity_review_is_declared",
]
