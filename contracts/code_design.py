"""Shared contracts for the v9 protocol-to-code design workflow.

These models describe the artifact-first workflow used by the expert harness:
each build, review, repair, and preflight run declares exactly what it can read
and writes a frozen output bundle for the next isolated context.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Literal, Optional
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from contracts.enums import (
    CodeDesignArtifactRole,
    CodeDesignBundleKind,
    CodeDesignCheckStatus,
    CodeDesignContextPolicy,
    CodeDesignRunKind,
    CodeDesignStage,
    ReviewDecision,
    ReviewFindingSeverity,
)


ALPHATOOL_MODULE_NAMES = frozenset(
    {
        "heaterShakerModuleV1",
        "magneticModuleV2",
        "temperatureModuleV2",
        "thermocyclerModuleV2",
        "transportModuleSenderV1",
        "transportModuleReceiverV1",
    }
)

ALPHATOOL_PIPETTE_NAMES = frozenset(
    {
        "p200_single",
        "p200_multi",
        "p1000_single",
    }
)

ALPHATOOL_ADAPTER_NAMES = frozenset(
    {
        "mgi_96_pcr_adapter",
        "mgi_universal_solid_adapter",
        "mgi_universal_solid_low_adapter",
        "mgi_universal_hollow_adapter",
        "mgi_universal_flat_adapter",
        "mgi_universal_flat_heater_shaker_adapter",
        "mdk_pcrPlate_plateAdapter_general",
        "mdk_fix_solid_elevatedBlock_h16",
        "mdk_fix_solid_elevatedBlock_h32",
        "mdk_fix_solid_elevatedBlock_h91",
        "mdk_fix_hollow_elevatedBlock_h91",
    }
)

ALPHATOOL_LABWARE_NAMES = frozenset(
    {
        *ALPHATOOL_ADAPTER_NAMES,
        "mdk_84_aluminumBlock_12x1.5ml_72x200ul",
        "mdk_56_aluminumblock_24x1.5ml_32x200ul",
        "mdk_26_aluminumBlock_24x1.5ml_2x50ml",
        "mdk_24_well_aluminumBlock_24x1.5ml_screwcap",
        "mdk_24_aluminumBlock_24x1.5ml_screwcap",
        "mdk_24_aluminumBlock_24x2ml_snapcap",
        "mdk_24_aluminumblock_5ml",
        "biorad_96_wellplate_200ul_pcr",
        "corning_96_wellplate_200ul_pcr",
        "gsbio_96_wellplate_100ul",
        "gsbio_96_wellplate_200ul",
        "sangon_384_wellplate_40ul",
        "mgi_96_wellplate_2.2ml_deep",
        "mgi_96_wellplate_1.3ml_deep",
        "mdk_96_filtertiprack_50ul",
        "mdk_96_filtertiprack_50ul_black",
        "mdk_96_filtertiprack_200ul",
        "mdk_96_filtertiprack_200ul_black",
        "mdk_96_filtertiprack_1000ul",
        "mdk_96_filtertiprack_1000ul_black",
        "mgi_96_filtertiprack_200ul",
        "mgi_4_reservoir_45ml",
        "mgi_8_reservoir_22ml",
        "mgi_12_reservoir_15ml",
        "mgi_12_reservoir_22ml",
        "mgi_8_generic_pcr_strip_200ul",
    }
)

ALPHATOOL_TIPRACK_NAMES = frozenset(
    {
        "mdk_96_filtertiprack_50ul",
        "mdk_96_filtertiprack_50ul_black",
        "mdk_96_filtertiprack_200ul",
        "mdk_96_filtertiprack_200ul_black",
        "mdk_96_filtertiprack_1000ul",
        "mdk_96_filtertiprack_1000ul_black",
        "mgi_96_filtertiprack_200ul",
    }
)

ALPHATOOL_DEFERRED_RUNTIME_OPERATIONS = (
    "connect_device",
    "submit_protocol",
    "start_run",
    "pause_run",
    "resume_run",
    "stop_run",
    "hardware_sse",
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def _require_known_name(value: str, valid_names: frozenset[str], label: str) -> None:
    if value not in valid_names:
        raise ValueError(f"{label} must use an exact AlphaTool SDK name: {value}")


def _is_strict_sha256(value: object) -> bool:
    return bool(re.fullmatch(r"sha256:[0-9a-f]{64}", str(value or "")))


def sanitize_code_design_storage_component(value: object) -> str:
    """Return a bounded, collision-resistant object-key component."""

    raw = str(value or "").strip()
    if not raw:
        raise ValueError("code-design storage identity must not be empty")
    readable = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("._-") or "identity"
    readable = readable[:64].rstrip("._-") or "identity"
    identity_sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"{readable}--{identity_sha}"


def code_design_review_artifact_paths(
    *,
    workflow_id: str,
    stage: CodeDesignStage | str,
    bundle_id: str,
    bundle_sha256: str,
    bundle_filename: str,
    receipt_filename: str,
) -> tuple[str, str]:
    """Build immutable content-addressed paths for one reviewed bundle."""

    if not _is_strict_sha256(bundle_sha256):
        raise ValueError("bundle_sha256 must be a strict sha256")
    for filename in (bundle_filename, receipt_filename):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", str(filename or "")):
            raise ValueError("review artifact filename must be one safe basename")
    stage_value = stage.value if isinstance(stage, CodeDesignStage) else str(stage)
    namespace = "/".join(
        (
            "code_design_reviews",
            sanitize_code_design_storage_component(workflow_id),
            sanitize_code_design_storage_component(stage_value),
            sanitize_code_design_storage_component(bundle_id),
            bundle_sha256.removeprefix("sha256:"),
        )
    )
    return (
        f"{namespace}/{bundle_filename}",
        f"{namespace}/{receipt_filename}",
    )


_ONE_ROUND_T7E1_PARAMETERS: dict[str, object] = {
    "protocol_schema": "t7e1_correction_protocol.v1",
    "rounds": 1,
    "repeat_cycle_status": "not_required",
    "target_dna_ng": 600.0,
    "pca_product_concentration_measurement": "Qubit_or_equivalent_fluorometer",
    "pca_product_volume_formula": "min(600 / C_PCA, 23)",
    "max_pca_product_ul": 23.0,
    "insufficient_mass_policy": "use_all_available_up_to_23_ul_and_record_actual_mass",
    "slow_anneal_reaction_ul": 45.0,
    "slow_anneal_buffer_name": "T7 10x Reaction Buffer",
    "slow_anneal_buffer_ul": 4.5,
    "slow_anneal_initial_temperature_c": 95.0,
    "slow_anneal_initial_seconds": 300,
    "slow_anneal_cool_temperature_c": 4.0,
    "slow_anneal_cool_seconds": 300,
    "slow_anneal_reanneal_temperature_c": 37.0,
    "slow_anneal_reanneal_seconds": 300,
    "slow_anneal_hold_temperature_c": 4.0,
    "digest_reaction_ul": 25.0,
    "digest_buffer_name": "T7 10x Reaction Buffer",
    "digest_buffer_ul": 1.0,
    "digest_water_ul": 8.0,
    "digest_slow_anneal_product_ul": 15.0,
    "enzyme_name": "T7 Endonuclease I",
    "enzyme_concentration_u_per_ul": 10.0,
    "enzyme_ul": 1.0,
    "enzyme_addition_order": "last",
    "digest_temperature_c": 37.0,
    "digest_seconds": 1200,
    "inactivation_temperature_c": 85.0,
    "inactivation_seconds": 900,
    "digest_hold_temperature_c": 4.0,
    "post_pcr_template_source": "error_corrected_product",
}


def _validate_one_round_t7e1_parameter_group(values: object) -> None:
    if not isinstance(values, dict):
        raise ValueError(
            "recommended=true requires protocol_parameters.error_correction"
        )
    reviewed_keys = set(_ONE_ROUND_T7E1_PARAMETERS)
    unexpected = set(values) - reviewed_keys - {"provenance"}
    if unexpected:
        raise ValueError(
            "one-round T7E1 parameter group contains unreviewed fields: "
            + ", ".join(sorted(unexpected))
        )
    for field, expected in _ONE_ROUND_T7E1_PARAMETERS.items():
        actual = values.get(field)
        if isinstance(expected, float):
            matches = (
                not isinstance(actual, bool)
                and isinstance(actual, (int, float))
                and math.isclose(float(actual), expected, abs_tol=1e-9)
            )
        else:
            matches = actual == expected
        if not matches:
            raise ValueError(
                "invalid one-round T7E1 parameter "
                f"error_correction.{field}: expected {expected!r}"
            )
    digest_total = sum(
        float(values[field])
        for field in (
            "digest_buffer_ul",
            "digest_water_ul",
            "digest_slow_anneal_product_ul",
            "enzyme_ul",
        )
    )
    if not math.isclose(
        digest_total,
        float(values["digest_reaction_ul"]),
        abs_tol=1e-9,
    ):
        raise ValueError("T7E1 digest component volumes do not sum to the reaction volume")


def _require_artifact_role(
    artifact: CodeDesignArtifactRef,
    role: CodeDesignArtifactRole,
    field_name: str,
) -> None:
    if artifact.role != role:
        raise ValueError(f"{field_name} must have role={role.value}")


class CodeDesignContractModel(BaseModel):
    """Base model for code-design contracts."""

    model_config = ConfigDict(extra="forbid")


class CodeDesignArtifactRef(CodeDesignContractModel):
    """Stable reference to one file in a code-design input/output bundle."""

    path: str = Field(min_length=1)
    role: CodeDesignArtifactRole
    stage: Optional[CodeDesignStage] = None
    required: bool = True
    source: Optional[str] = None
    media_type: Optional[str] = None
    sha256: Optional[str] = None
    size_bytes: Optional[int] = Field(default=None, ge=0)
    producer_run_id: Optional[str] = None
    summary: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ValidationFinding(CodeDesignContractModel):
    """Machine-readable finding emitted by a validator or preflight check."""

    finding_id: str = Field(default_factory=lambda: _new_id("validation_finding"))
    severity: ReviewFindingSeverity = ReviewFindingSeverity.MINOR
    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    criterion_id: Optional[str] = None
    file_path: Optional[str] = None
    line_start: Optional[int] = Field(default=None, ge=1)
    line_end: Optional[int] = Field(default=None, ge=1)
    evidence: list[str] = Field(default_factory=list)
    required_fix: Optional[str] = None


class ValidationResult(CodeDesignContractModel):
    """Result for one validator, rubric gate, or static preflight check."""

    name: str = Field(min_length=1)
    status: CodeDesignCheckStatus
    command: list[str] = Field(default_factory=list)
    exit_code: Optional[int] = None
    report_artifact: Optional[CodeDesignArtifactRef] = None
    summary: Optional[str] = None
    findings: list[ValidationFinding] = Field(default_factory=list)


class StageInputManifest(CodeDesignContractModel):
    """Explicit read set for an isolated stage/review/repair run."""

    manifest_id: str = Field(default_factory=lambda: _new_id("input_manifest"))
    schema_version: str = "code_design.stage_input_manifest.v1"
    workflow_id: str = Field(min_length=1)
    stage: CodeDesignStage
    run_kind: CodeDesignRunKind
    context_policy: CodeDesignContextPolicy = CodeDesignContextPolicy.ARTIFACT_ONLY
    upstream_bundle_id: Optional[str] = None
    allowed_artifacts: list[CodeDesignArtifactRef] = Field(default_factory=list)
    required_artifact_roles: list[CodeDesignArtifactRole] = Field(default_factory=list)
    user_feedback: Optional[str] = None
    prompt_directives: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def validate_required_artifacts_present(self) -> "StageInputManifest":
        roles = {artifact.role for artifact in self.allowed_artifacts}
        missing = [role.value for role in self.required_artifact_roles if role not in roles]
        if missing:
            raise ValueError(f"missing required artifact roles: {', '.join(missing)}")

        if (
            self.context_policy == CodeDesignContextPolicy.ARTIFACT_ONLY
            and self.user_feedback
        ):
            raise ValueError("artifact_only manifests cannot carry user_feedback")

        return self


class StageOutputManifest(CodeDesignContractModel):
    """Explicit write set for a completed stage run."""

    manifest_id: str = Field(default_factory=lambda: _new_id("output_manifest"))
    schema_version: str = "code_design.stage_output_manifest.v1"
    workflow_id: str = Field(min_length=1)
    stage: CodeDesignStage
    run_kind: CodeDesignRunKind
    produced_artifacts: list[CodeDesignArtifactRef] = Field(default_factory=list)
    validation_results: list[ValidationResult] = Field(default_factory=list)
    review_payload: Optional[dict[str, Any]] = None
    created_at: datetime = Field(default_factory=_utc_now)


class AuthorizedOverride(CodeDesignContractModel):
    """Explicit Stage 3 compatibility override approved by a user or expert."""

    override_id: str = Field(default_factory=lambda: _new_id("override"))
    stage: CodeDesignStage = CodeDesignStage.STAGE3_DEVICE_SOP_TO_SCRIPT
    source: str = Field(min_length=1)
    original_value: Optional[str] = None
    override_value: Optional[str] = None
    rationale: str = Field(min_length=1)
    preserves_liquid_handling: bool
    approved_by: Optional[str] = None
    approved_at: Optional[datetime] = None
    evidence_artifacts: list[CodeDesignArtifactRef] = Field(default_factory=list)


class ArtifactBundle(CodeDesignContractModel):
    """Frozen set of artifacts handed from one isolated run to the next."""

    bundle_id: str = Field(default_factory=lambda: _new_id("bundle"))
    schema_version: str = "code_design.artifact_bundle.v1"
    workflow_id: str = Field(min_length=1)
    stage: CodeDesignStage
    kind: CodeDesignBundleKind = CodeDesignBundleKind.STAGE_OUTPUT
    revision: int = Field(default=1, ge=1)
    producer_run_id: Optional[str] = None
    parent_bundle_id: Optional[str] = None
    input_manifest_id: Optional[str] = None
    artifacts: list[CodeDesignArtifactRef] = Field(default_factory=list)
    output_manifest: Optional[StageOutputManifest] = None
    frozen: bool = True
    summary: Optional[str] = None
    created_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def validate_output_manifest_matches_bundle(self) -> "ArtifactBundle":
        if self.output_manifest is None:
            return self
        if self.output_manifest.workflow_id != self.workflow_id:
            raise ValueError("output_manifest.workflow_id must match bundle.workflow_id")
        if self.output_manifest.stage != self.stage:
            raise ValueError("output_manifest.stage must match bundle.stage")
        return self


class StageHandoff(CodeDesignContractModel):
    """Compressed stage memory passed downstream instead of chat history."""

    handoff_id: str = Field(default_factory=lambda: _new_id("handoff"))
    schema_version: str = "code_design.stage_handoff.v1"
    workflow_id: str = Field(min_length=1)
    stage: CodeDesignStage
    source_bundle_id: str = Field(min_length=1)
    target_stage: Optional[CodeDesignStage] = None
    handoff_artifact: CodeDesignArtifactRef
    decisions: list[dict[str, Any]] = Field(default_factory=list)
    parameters: dict[str, Any] = Field(default_factory=dict)
    open_questions: list[str] = Field(default_factory=list)
    authorized_overrides: list[AuthorizedOverride] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_handoff_artifact_role(self) -> "StageHandoff":
        if self.handoff_artifact.role != CodeDesignArtifactRole.CONTEXT_HANDOFF:
            raise ValueError("handoff_artifact must have role=context_handoff")
        return self


class ReviewFinding(CodeDesignContractModel):
    """Structured reviewer finding used by repair runs."""

    finding_id: str = Field(default_factory=lambda: _new_id("review_finding"))
    severity: ReviewFindingSeverity
    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    criterion_id: Optional[str] = None
    evidence_artifacts: list[CodeDesignArtifactRef] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    file_path: Optional[str] = None
    line_start: Optional[int] = Field(default=None, ge=1)
    line_end: Optional[int] = Field(default=None, ge=1)
    required_fix: Optional[str] = None
    blocks_approval: Optional[bool] = None

    @model_validator(mode="after")
    def default_blocking_from_severity(self) -> "ReviewFinding":
        if self.blocks_approval is None:
            self.blocks_approval = self.severity in {
                ReviewFindingSeverity.MAJOR,
                ReviewFindingSeverity.FATAL,
            }
        if self.blocks_approval and not self.required_fix:
            raise ValueError("blocking review findings require required_fix")
        if self.blocks_approval and not (
            self.evidence_artifacts or self.file_path or self.evidence
        ):
            raise ValueError("blocking review findings require evidence")
        return self


class ReviewResult(CodeDesignContractModel):
    """Output of an isolated review run."""

    schema_version: str = "code_design.review_result.v1"
    review_result_id: str = Field(default_factory=lambda: _new_id("review_result"))
    workflow_id: Optional[str] = Field(default=None, min_length=1)
    reviewed_bundle_id: str = Field(min_length=1)
    reviewed_bundle_sha256: Optional[str] = None
    reviewer_run_id: Optional[str] = None
    decision: ReviewDecision
    findings: list[ReviewFinding] = Field(default_factory=list)
    approved_bundle_id: Optional[str] = None
    approved_bundle_sha256: Optional[str] = None
    required_fix_summary: Optional[str] = None
    created_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def validate_decision_consistency(self) -> "ReviewResult":
        has_blocking = any(finding.blocks_approval for finding in self.findings)
        if self.decision == ReviewDecision.APPROVED and has_blocking:
            raise ValueError("approved review cannot contain blocking findings")
        if self.decision == ReviewDecision.APPROVED and not self.approved_bundle_id:
            raise ValueError("approved review requires approved_bundle_id")
        if (
            self.decision == ReviewDecision.APPROVED
            and self.approved_bundle_id != self.reviewed_bundle_id
        ):
            raise ValueError(
                "approved_bundle_id must match reviewed_bundle_id"
            )
        if self.decision == ReviewDecision.APPROVED and (
            self.reviewed_bundle_sha256 is None
        ) != (self.approved_bundle_sha256 is None):
            raise ValueError(
                "approved review bundle hashes must be supplied together"
            )
        if (
            self.reviewed_bundle_sha256 is not None
            and self.approved_bundle_sha256 is not None
            and self.reviewed_bundle_sha256 != self.approved_bundle_sha256
        ):
            raise ValueError("approved review bundle hashes must match")
        if self.reviewed_bundle_sha256 is not None and not _is_strict_sha256(
            self.reviewed_bundle_sha256
        ):
            raise ValueError("reviewed_bundle_sha256 must be a strict sha256")
        if self.approved_bundle_sha256 is not None and not _is_strict_sha256(
            self.approved_bundle_sha256
        ):
            raise ValueError("approved_bundle_sha256 must be a strict sha256")
        if self.decision in {
            ReviewDecision.CHANGES_REQUESTED,
            ReviewDecision.BLOCKED,
        } and not self.findings:
            raise ValueError(f"{self.decision.value} review requires findings")
        if self.decision == ReviewDecision.CHANGES_REQUESTED and not any(
            finding.required_fix for finding in self.findings
        ):
            raise ValueError("changes_requested review requires required_fix findings")
        return self


class CodeDesignReviewInputContract(CodeDesignContractModel):
    """Artifact-only input contract for an independent review run."""

    schema_version: str = "code_design.review_input.v1"
    workflow_id: str = Field(min_length=1)
    stage: CodeDesignStage
    reviewed_bundle_id: str = Field(min_length=1)
    reviewed_bundle_artifact: CodeDesignArtifactRef
    reviewed_bundle_artifacts: list[CodeDesignArtifactRef] = Field(min_length=1)
    rubric_artifacts: list[CodeDesignArtifactRef] = Field(min_length=1)
    validator_artifacts: list[CodeDesignArtifactRef] = Field(min_length=1)
    review_payload_artifact: Optional[CodeDesignArtifactRef] = None
    created_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def validate_review_inputs(self) -> "CodeDesignReviewInputContract":
        bundle_artifact = self.reviewed_bundle_artifact
        _require_artifact_role(
            bundle_artifact,
            CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST,
            "reviewed_bundle_artifact",
        )
        if bundle_artifact.required is not True:
            raise ValueError("reviewed_bundle_artifact must be required")
        if bundle_artifact.stage != self.stage:
            raise ValueError("reviewed_bundle_artifact.stage must match review stage")
        if not _is_strict_sha256(bundle_artifact.sha256):
            raise ValueError("reviewed_bundle_artifact requires a strict sha256")
        if bundle_artifact.size_bytes is None:
            raise ValueError("reviewed_bundle_artifact requires size_bytes")
        bundle_metadata = bundle_artifact.metadata
        if bundle_metadata.get("schema_version") != "code_design.artifact_bundle.v1":
            raise ValueError(
                "reviewed_bundle_artifact must identify an artifact_bundle.v1"
            )
        if bundle_metadata.get("bundle_id") != self.reviewed_bundle_id:
            raise ValueError(
                "reviewed_bundle_artifact bundle_id must match reviewed_bundle_id"
            )
        if bundle_metadata.get("workflow_id") != self.workflow_id:
            raise ValueError(
                "reviewed_bundle_artifact workflow_id must match review workflow_id"
            )
        if bundle_metadata.get("stage") != self.stage.value:
            raise ValueError(
                "reviewed_bundle_artifact metadata stage must match review stage"
            )
        if (
            bundle_metadata.get("kind") != CodeDesignBundleKind.STAGE_OUTPUT.value
            or bundle_metadata.get("frozen") is not True
        ):
            raise ValueError(
                "reviewed_bundle_artifact must identify a frozen stage_output bundle"
            )
        if any(
            artifact.role == CodeDesignArtifactRole.SESSION_LOG
            for artifact in self.reviewed_bundle_artifacts
        ):
            raise ValueError("review inputs must not include session_log artifacts")
        if any(
            artifact.role == CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST
            for artifact in self.reviewed_bundle_artifacts
        ):
            raise ValueError(
                "reviewed_bundle_artifacts must not duplicate reviewed_bundle_artifact"
            )
        for artifact in self.rubric_artifacts:
            if artifact.role not in {
                CodeDesignArtifactRole.RUBRIC_JSON,
                CodeDesignArtifactRole.RUBRIC_REPORT,
            }:
                raise ValueError("rubric_artifacts must use rubric roles")
        for artifact in self.validator_artifacts:
            if artifact.role not in {
                CodeDesignArtifactRole.BUILD_REPORT,
                CodeDesignArtifactRole.PREFLIGHT_REPORT,
                CodeDesignArtifactRole.VALIDATION_REPORT,
            }:
                raise ValueError("validator_artifacts must use validation/report roles")
        if self.review_payload_artifact is not None:
            _require_artifact_role(
                self.review_payload_artifact,
                CodeDesignArtifactRole.REVIEW_PAYLOAD,
                "review_payload_artifact",
            )
        return self

    def to_input_manifest(self) -> StageInputManifest:
        """Return the artifact-only manifest for an independent review run."""

        artifacts = [
            self.reviewed_bundle_artifact,
            *self.reviewed_bundle_artifacts,
            *self.rubric_artifacts,
            *self.validator_artifacts,
        ]
        if self.review_payload_artifact is not None:
            artifacts.append(self.review_payload_artifact)
        required_roles: list[CodeDesignArtifactRole] = []
        for artifact in artifacts:
            if artifact.required and artifact.role not in required_roles:
                required_roles.append(artifact.role)

        return StageInputManifest(
            workflow_id=self.workflow_id,
            stage=self.stage,
            run_kind=CodeDesignRunKind.REVIEW,
            upstream_bundle_id=self.reviewed_bundle_id,
            allowed_artifacts=artifacts,
            required_artifact_roles=required_roles,
            prompt_directives=[
                "Review only the exact frozen output bundle identified by the stage_bundle_manifest path and SHA-256, plus the declared bundle artifacts, rubric artifacts, validator reports, and review payload.",
                "Do not read build chat history, reviewer chat history, or session logs as prompt memory.",
                "Output only a structured ReviewResult whose reviewed_bundle_id and reviewed_bundle_sha256 exactly repeat the declared stage_bundle_manifest identity, with findings carrying severity, evidence, required_fix, and decision.",
            ],
        )


class CodeDesignRepairInputContract(CodeDesignContractModel):
    """Artifact-only input contract for a repair run after review."""

    schema_version: str = "code_design.repair_input.v1"
    workflow_id: str = Field(min_length=1)
    stage: CodeDesignStage
    target_bundle_id: str = Field(min_length=1)
    review_result_artifact: CodeDesignArtifactRef
    review_result: ReviewResult
    frozen_input_artifacts: list[CodeDesignArtifactRef] = Field(min_length=1)
    frozen_output_artifacts: list[CodeDesignArtifactRef] = Field(min_length=1)
    authorized_overrides: list[AuthorizedOverride] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def validate_repair_inputs(self) -> "CodeDesignRepairInputContract":
        _require_artifact_role(
            self.review_result_artifact,
            CodeDesignArtifactRole.REVIEW_RESULT,
            "review_result_artifact",
        )
        if self.review_result.reviewed_bundle_id != self.target_bundle_id:
            raise ValueError("review_result.reviewed_bundle_id must match target_bundle_id")
        if self.review_result.decision == ReviewDecision.APPROVED:
            raise ValueError("approved review does not require a repair input")
        if not self.review_result.findings:
            raise ValueError("repair input requires structured review findings")
        if any(
            artifact.role == CodeDesignArtifactRole.SESSION_LOG
            for artifact in [*self.frozen_input_artifacts, *self.frozen_output_artifacts]
        ):
            raise ValueError("repair inputs must not include session_log artifacts")
        for override in self.authorized_overrides:
            if not override.preserves_liquid_handling:
                raise ValueError("repair overrides must preserve liquid handling")
        return self

    def to_input_manifest(self) -> StageInputManifest:
        """Return the artifact-only manifest for a repair run."""

        return StageInputManifest(
            workflow_id=self.workflow_id,
            stage=self.stage,
            run_kind=CodeDesignRunKind.REPAIR,
            upstream_bundle_id=self.target_bundle_id,
            allowed_artifacts=[
                self.review_result_artifact,
                *self.frozen_input_artifacts,
                *self.frozen_output_artifacts,
            ],
            required_artifact_roles=[CodeDesignArtifactRole.REVIEW_RESULT],
            prompt_directives=[
                "Repair only from structured review findings and frozen input/output artifacts.",
                "Do not read reviewer chat, build chat, or undeclared session history.",
                "Preserve Stage 2 liquid-handling logic unless an authorized_override explicitly permits a non-semantic SDK compatibility change.",
                "Write a new revision bundle instead of mutating the reviewed bundle.",
            ],
        )


class PreflightResult(CodeDesignContractModel):
    """Static preflight aggregate for code-design artifacts."""

    preflight_id: str = Field(default_factory=lambda: _new_id("preflight"))
    workflow_id: str = Field(min_length=1)
    stage: CodeDesignStage
    status: CodeDesignCheckStatus
    checks: list[ValidationResult] = Field(default_factory=list)
    report_artifact: Optional[CodeDesignArtifactRef] = None
    summary: Optional[str] = None
    created_at: datetime = Field(default_factory=_utc_now)

    @property
    def passed(self) -> bool:
        return self.status == CodeDesignCheckStatus.PASS

    @model_validator(mode="after")
    def validate_preflight_consistency(self) -> "PreflightResult":
        if self.report_artifact is not None and self.report_artifact.role not in {
            CodeDesignArtifactRole.PREFLIGHT_REPORT,
            CodeDesignArtifactRole.VALIDATION_REPORT,
        }:
            raise ValueError("report_artifact must have role=preflight_report")

        if not self.checks:
            if self.status != CodeDesignCheckStatus.SKIPPED:
                raise ValueError("preflight without checks must be status=skipped")
            return self

        statuses = {check.status for check in self.checks}
        if CodeDesignCheckStatus.ERROR in statuses:
            expected = CodeDesignCheckStatus.ERROR
        elif CodeDesignCheckStatus.FAIL in statuses:
            expected = CodeDesignCheckStatus.FAIL
        elif statuses == {CodeDesignCheckStatus.SKIPPED}:
            expected = CodeDesignCheckStatus.SKIPPED
        elif CodeDesignCheckStatus.WARN in statuses or CodeDesignCheckStatus.SKIPPED in statuses:
            expected = CodeDesignCheckStatus.WARN
        else:
            expected = CodeDesignCheckStatus.PASS

        if self.status != expected:
            raise ValueError(
                f"preflight status must be {expected.value} for check statuses"
            )
        return self


class AlphaToolMdkResourceContract(CodeDesignContractModel):
    """Whitelisted AlphaTool SDK resources visible to code-design stages."""

    modules: list[str] = Field(default_factory=lambda: sorted(ALPHATOOL_MODULE_NAMES))
    pipettes: list[str] = Field(default_factory=lambda: sorted(ALPHATOOL_PIPETTE_NAMES))
    adapters: list[str] = Field(default_factory=lambda: sorted(ALPHATOOL_ADAPTER_NAMES))
    labware: list[str] = Field(default_factory=lambda: sorted(ALPHATOOL_LABWARE_NAMES))
    tipracks: list[str] = Field(default_factory=lambda: sorted(ALPHATOOL_TIPRACK_NAMES))

    @model_validator(mode="after")
    def validate_resource_names(self) -> "AlphaToolMdkResourceContract":
        for name in self.modules:
            _require_known_name(name, ALPHATOOL_MODULE_NAMES, "module")
        for name in self.pipettes:
            _require_known_name(name, ALPHATOOL_PIPETTE_NAMES, "pipette")
        for name in self.adapters:
            _require_known_name(name, ALPHATOOL_ADAPTER_NAMES, "adapter")
        for name in self.labware:
            _require_known_name(name, ALPHATOOL_LABWARE_NAMES, "labware")
        for name in self.tipracks:
            _require_known_name(name, ALPHATOOL_TIPRACK_NAMES, "tiprack")
        return self


class AlphaToolMdkCommandContract(CodeDesignContractModel):
    """One Python API or CLI boundary used by Stage 3 code-design."""

    name: str = Field(min_length=1)
    interface_kind: Literal["python_api", "cli"]
    signature: str = Field(min_length=1)
    purpose: str = Field(min_length=1)
    required: bool = True
    calls_device_runtime: bool = False

    @model_validator(mode="after")
    def validate_no_device_runtime_call(self) -> "AlphaToolMdkCommandContract":
        if self.calls_device_runtime:
            raise ValueError("code-design command contracts cannot call device runtime")
        return self


class AlphaToolMdkInterfaceContract(CodeDesignContractModel):
    """AlphaTool/MDK SDK interface boundary for code-design only.

    This contract deliberately describes script generation and static export
    surfaces. Real device execution, run control, and hardware events remain
    deferred until the device driver layer exists.
    """

    schema_version: str = "code_design.alphatool_mdk_interface.v1"
    sdk_package: Literal["mgi_alphatool"] = "mgi_alphatool"
    sdk_version: Optional[str] = None
    python_entrypoint: Literal["mgi.init"] = "mgi.init"
    cli_name: Literal["mgi_alphatool"] = "mgi_alphatool"
    runtime_execution_supported: bool = False
    device_driver_supported: bool = False
    supported_commands: list[AlphaToolMdkCommandContract] = Field(
        default_factory=lambda: [
            AlphaToolMdkCommandContract(
                name="initialize_protocol_context",
                interface_kind="python_api",
                signature="mgi.init('alphatool', pick_up_tip_order='bottom_to_top', metadata={...})",
                purpose="Create a code-design protocol context without connecting to hardware.",
            ),
            AlphaToolMdkCommandContract(
                name="load_pipette",
                interface_kind="python_api",
                signature="ctx.load_pipette(pipette_name, mount)",
                purpose="Declare pipette resources used by the generated script.",
            ),
            AlphaToolMdkCommandContract(
                name="load_labware",
                interface_kind="python_api",
                signature="ctx.load_labware(labware_name, slot)",
                purpose="Declare deck labware from the frozen Stage 2 slot layout.",
            ),
            AlphaToolMdkCommandContract(
                name="load_module",
                interface_kind="python_api",
                signature="ctx.load_module(module_name, slot)",
                purpose="Declare module placement from the frozen Stage 2 slot layout.",
            ),
            AlphaToolMdkCommandContract(
                name="export_protocol_json",
                interface_kind="cli",
                signature="mgi_alphatool -i <script.py> -o <output_protocol.json>",
                purpose="Export static protocol JSON for validation and expert review.",
            ),
        ]
    )
    resources: AlphaToolMdkResourceContract = Field(
        default_factory=AlphaToolMdkResourceContract
    )
    deferred_runtime_operations: list[str] = Field(
        default_factory=lambda: list(ALPHATOOL_DEFERRED_RUNTIME_OPERATIONS)
    )
    notes: list[str] = Field(
        default_factory=lambda: [
            "Stage 3 may generate Python and output_protocol.json.",
            "Stage 3 must not submit protocols to hardware.",
            "Pause/resume/stop and hardware SSE are execution-layer concerns.",
        ]
    )

    @model_validator(mode="after")
    def validate_design_only_boundary(self) -> "AlphaToolMdkInterfaceContract":
        if self.runtime_execution_supported or self.device_driver_supported:
            raise ValueError("AlphaTool/MDK runtime execution is deferred")
        missing_deferred = set(ALPHATOOL_DEFERRED_RUNTIME_OPERATIONS) - set(
            self.deferred_runtime_operations
        )
        if missing_deferred:
            raise ValueError(
                "deferred_runtime_operations missing: "
                + ", ".join(sorted(missing_deferred))
            )
        for command in self.supported_commands:
            if command.calls_device_runtime:
                raise ValueError("supported_commands must be code-design only")
        return self


class HardwareInventoryItem(CodeDesignContractModel):
    """User-confirmed hardware, module, adapter, labware, or tiprack item."""

    name: str = Field(min_length=1)
    category: str = Field(min_length=1)
    quantity: Optional[int] = Field(default=None, ge=0)
    slot: Optional[int] = Field(default=None, ge=1, le=12)
    confirmed: bool = False
    confirmation_source: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class HardwareProfile(CodeDesignContractModel):
    """User-confirmed AlphaTool device state used by Stage 2/3 design."""

    profile_id: str = Field(default_factory=lambda: _new_id("hardware_profile"))
    device_name: str = "alphatool"
    pipette_config: Optional[str] = None
    modules: list[HardwareInventoryItem] = Field(default_factory=list)
    labware: list[HardwareInventoryItem] = Field(default_factory=list)
    adapters: list[HardwareInventoryItem] = Field(default_factory=list)
    tipracks: list[HardwareInventoryItem] = Field(default_factory=list)
    confirmations: list[str] = Field(default_factory=list)
    source_artifacts: list[CodeDesignArtifactRef] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=_utc_now)


class DeviceConfigConfirmation(CodeDesignContractModel):
    """Traceable user confirmation for Stage 2 hardware and inventory inputs."""

    confirmation_id: str = Field(default_factory=lambda: _new_id("device_confirm"))
    round_id: Optional[str] = None
    source_excerpt: str = Field(min_length=1)
    option_mapping: dict[str, str] = Field(default_factory=dict)
    confirmed_inventory: list[HardwareInventoryItem] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def validate_confirmed_inventory(self) -> "DeviceConfigConfirmation":
        for item in self.confirmed_inventory:
            if not item.confirmed:
                raise ValueError("confirmed_inventory items must be confirmed=true")
            if item.category == "module":
                _require_known_name(item.name, ALPHATOOL_MODULE_NAMES, "module")
            elif item.category == "pipette":
                _require_known_name(item.name, ALPHATOOL_PIPETTE_NAMES, "pipette")
            elif item.category == "tiprack":
                _require_known_name(item.name, ALPHATOOL_TIPRACK_NAMES, "tiprack")
            elif item.category in {"adapter", "labware", "reservoir"}:
                _require_known_name(item.name, ALPHATOOL_LABWARE_NAMES, item.category)
        return self


class AlphaToolDeckItem(CodeDesignContractModel):
    """One deck layout truth row for a Stage 2 device SOP."""

    slots: list[int] = Field(min_length=1, max_length=2)
    module_name: Optional[str] = None
    labware_name: Optional[str] = None
    adapter_name: Optional[str] = None
    variable_name: Optional[str] = None
    purpose: str = Field(min_length=1)
    confirmed_by: Optional[str] = None
    movable: bool = False

    @model_validator(mode="after")
    def validate_deck_item(self) -> "AlphaToolDeckItem":
        unique_slots = set(self.slots)
        if len(unique_slots) != len(self.slots):
            raise ValueError("slots must not contain duplicates")
        if any(slot < 1 or slot > 12 for slot in self.slots):
            raise ValueError("slots must be in the AlphaTool deck range 1..12")

        if self.module_name is not None:
            _require_known_name(self.module_name, ALPHATOOL_MODULE_NAMES, "module")
            if self.module_name == "thermocyclerModuleV2":
                if unique_slots != {9, 10}:
                    raise ValueError("thermocyclerModuleV2 must occupy slots 9 and 10")
            elif unique_slots & {6, 7}:
                raise ValueError("slots 6 and 7 cannot host modules")

        if self.labware_name is not None:
            _require_known_name(self.labware_name, ALPHATOOL_LABWARE_NAMES, "labware")

        if self.adapter_name is not None:
            _require_known_name(self.adapter_name, ALPHATOOL_ADAPTER_NAMES, "adapter")

        return self


class AlphaToolLiquidSource(CodeDesignContractModel):
    """Deck liquid loading row with deterministic final volume."""

    liquid_name: str = Field(min_length=1)
    source_position: str = Field(min_length=1)
    carrier_labware_name: str = Field(min_length=1)
    theoretical_use_ul: float = Field(ge=0)
    transfer_loss_ul: float = Field(default=0, ge=0)
    surplus_factor: float = Field(default=1.0, ge=1.0)
    final_load_ul: float = Field(gt=0)
    target_or_use: str = Field(min_length=1)
    generated_on_deck: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_liquid_source(self) -> "AlphaToolLiquidSource":
        _require_known_name(
            self.carrier_labware_name,
            ALPHATOOL_LABWARE_NAMES,
            "carrier_labware_name",
        )
        minimum_required = self.theoretical_use_ul + self.transfer_loss_ul
        if self.final_load_ul < minimum_required:
            raise ValueError(
                "final_load_ul must cover theoretical_use_ul plus transfer_loss_ul"
            )
        return self


class AlphaToolTipUsageLine(CodeDesignContractModel):
    """Tip usage ledger row for one physical tip rack."""

    tiprack_name: str = Field(min_length=1)
    slot: int = Field(ge=1, le=12)
    pipette_mode: str = Field(min_length=1)
    pick_up_events: int = Field(ge=0)
    physical_tip_count: int = Field(ge=0)
    tip_sequence: list[str] = Field(default_factory=list)
    role: Optional[str] = None

    @model_validator(mode="after")
    def validate_tip_usage(self) -> "AlphaToolTipUsageLine":
        _require_known_name(self.tiprack_name, ALPHATOOL_TIPRACK_NAMES, "tiprack")
        _require_known_name(self.pipette_mode, ALPHATOOL_PIPETTE_NAMES, "pipette")
        minimum_physical = (
            self.pick_up_events * 8
            if self.pipette_mode == "p200_multi"
            else self.pick_up_events
        )
        if self.physical_tip_count < minimum_physical:
            raise ValueError("physical_tip_count is lower than required by pipette_mode")
        return self


class AlphaToolTipSummary(CodeDesignContractModel):
    """Aggregated Stage 2 tip ledger."""

    pick_up_events: int = Field(ge=0)
    physical_tip_count: int = Field(ge=0)
    available_tips: int = Field(ge=0)
    per_rack: list[AlphaToolTipUsageLine] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_tip_summary(self) -> "AlphaToolTipSummary":
        if self.per_rack:
            events = sum(row.pick_up_events for row in self.per_rack)
            physical = sum(row.physical_tip_count for row in self.per_rack)
            if events != self.pick_up_events:
                raise ValueError("pick_up_events must equal the per_rack total")
            if physical != self.physical_tip_count:
                raise ValueError("physical_tip_count must equal the per_rack total")
        if self.physical_tip_count > self.available_tips:
            raise ValueError("physical_tip_count cannot exceed available_tips")
        return self


class ProtocolParameterIssue(CodeDesignContractModel):
    """One blocking parameter-resolution issue in a protocol manifest."""

    code: str = Field(min_length=1)
    message: str = Field(min_length=1)


class ProtocolParameterProvenance(CodeDesignContractModel):
    """Origin and evidence for one protocol-affecting parameter."""

    origin: Literal["source", "derived", "user_confirmed", "unresolved"]
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    derivation: Optional[str] = None

    @model_validator(mode="after")
    def require_evidence_for_resolved_value(self) -> "ProtocolParameterProvenance":
        if self.origin != "unresolved" and not self.evidence:
            raise ValueError("resolved protocol parameter provenance requires evidence")
        if any(not isinstance(item, dict) or not item for item in self.evidence):
            raise ValueError("protocol parameter evidence entries cannot be empty")
        return self


class ProtocolParameterIdentity(CodeDesignContractModel):
    """Canonical biological core-insert identity selected for the workflow."""

    gene_id: str = ""
    gene_slug: str = ""
    accession: Optional[str] = None
    source_organism: Optional[str] = None
    expression_host: Optional[str] = None
    sequence_record_id: Optional[str] = None
    sequence_length_bp: int = Field(ge=0)
    sequence_checksum: str
    sequence_identity_artifact: Optional[CodeDesignArtifactRef] = None
    sequence_identity_approval_artifact: Optional[CodeDesignArtifactRef] = None
    sequence_identity_binding: dict[str, Any] = Field(default_factory=dict)


class ProtocolParameterDesign(CodeDesignContractModel):
    """Selected PCA design parameters reconciled with the order artifact."""

    assembly_strategy: str
    primerize_schema_version: Literal["primerize_pca.v1", "primerize_pca.v2"] = (
        "primerize_pca.v1"
    )
    target_scope: Literal["core_insert", "expected_post_pcr_insert"] = (
        "core_insert"
    )
    assembly_target_length_bp: int = Field(default=0, ge=0)
    assembly_target_checksum: str = ""
    core_insert_length_bp: int = Field(default=0, ge=0)
    core_insert_checksum: str = ""
    core_start_0_based: int = Field(default=0, ge=0)
    core_end_0_based: int = Field(default=0, ge=0)
    primer_count: int = Field(ge=0)
    order_row_count: int = Field(ge=0)
    primer_set_sha256: str = ""
    order_sequence_list_sha256: str = ""
    flanking_primers: dict[str, Any] = Field(default_factory=dict)


class ProtocolParameterVector(CodeDesignContractModel):
    """Hash-bound vector and ClonExpress junction identity."""

    name: str
    length_bp: int = Field(ge=0)
    source: str
    sequence_sha256: str = ""
    linearized_sequence_sha256: str = ""
    homology_junction_artifact: Optional[CodeDesignArtifactRef] = None
    linearization: dict[str, Any] = Field(default_factory=dict)
    homology_arms: dict[str, Any] = Field(default_factory=dict)
    primer_binding: dict[str, Any] = Field(default_factory=dict)
    post_pcr_insert: dict[str, Any] = Field(default_factory=dict)
    assembled_construct: dict[str, Any] = Field(default_factory=dict)
    selection: dict[str, Any] = Field(default_factory=dict)
    provenance: Optional[ProtocolParameterProvenance] = None


class ProtocolParameterCorrection(CodeDesignContractModel):
    """Explicit error-correction branch decision."""

    assessed: bool = False
    recommended: Optional[bool] = None
    rounds: Optional[int] = Field(default=None, ge=0)
    round_assessment: dict[str, Any] = Field(default_factory=dict)
    reason: Optional[str] = None
    downstream_action: Optional[str] = None
    provenance: Optional[ProtocolParameterProvenance] = None


class ProtocolParameterManifest(CodeDesignContractModel):
    """Frozen design-to-protocol parameter truth for PCA_ASSEMBLY_V1."""

    schema_version: Literal["protocol_parameter_manifest.v1"] = (
        "protocol_parameter_manifest.v1"
    )
    workflow_type: Literal["PCA_ASSEMBLY_V1"] = "PCA_ASSEMBLY_V1"
    workflow_id: str = Field(min_length=1)
    status: Literal["ready", "blocked"]
    identity: ProtocolParameterIdentity
    design: ProtocolParameterDesign
    vector: ProtocolParameterVector
    error_correction: ProtocolParameterCorrection
    protocol_parameters: dict[str, Any] = Field(default_factory=dict)
    parameter_policy: dict[str, Any] = Field(default_factory=dict)
    source_artifacts: list[CodeDesignArtifactRef] = Field(default_factory=list)
    discrepancies: list[dict[str, Any]] = Field(default_factory=list)
    unresolved: list[ProtocolParameterIssue] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_ready_manifest(self) -> "ProtocolParameterManifest":
        if self.status == "blocked" and not self.unresolved:
            raise ValueError("blocked parameter manifests require unresolved issues")
        if self.status == "ready":
            if self.unresolved:
                raise ValueError("ready parameter manifests cannot have unresolved issues")
            if self.identity.sequence_length_bp <= 0:
                raise ValueError("ready parameter manifest requires a positive sequence length")
            if not self.identity.gene_id or not self.identity.gene_slug:
                raise ValueError("ready parameter manifest requires gene identity")
            if not _is_strict_sha256(self.identity.sequence_checksum):
                raise ValueError("ready parameter manifest requires a sha256 sequence checksum")
            if self.design.assembly_strategy.upper() != "PCA":
                raise ValueError("PCA_ASSEMBLY_V1 requires assembly_strategy=PCA")
            if self.design.primer_count <= 0:
                raise ValueError("ready parameter manifest requires primers")
            if self.design.order_row_count != self.design.primer_count:
                raise ValueError("order row count must equal primer count")
            if not _is_strict_sha256(self.design.primer_set_sha256):
                raise ValueError("ready parameter manifest requires primer_set_sha256")
            if not _is_strict_sha256(self.design.order_sequence_list_sha256):
                raise ValueError(
                    "ready parameter manifest requires order_sequence_list_sha256"
                )
            if self.design.primerize_schema_version == "primerize_pca.v2":
                if self.design.target_scope != "expected_post_pcr_insert":
                    raise ValueError(
                        "primerize_pca.v2 requires target_scope=expected_post_pcr_insert"
                    )
                if (
                    self.design.assembly_target_length_bp <= 0
                    or not _is_strict_sha256(
                        self.design.assembly_target_checksum
                    )
                    or self.design.core_insert_length_bp
                    != self.identity.sequence_length_bp
                    or self.design.core_insert_checksum
                    != self.identity.sequence_checksum
                    or self.design.core_start_0_based < 0
                    or self.design.core_end_0_based
                    - self.design.core_start_0_based
                    != self.design.core_insert_length_bp
                    or self.design.core_end_0_based
                    > self.design.assembly_target_length_bp
                ):
                    raise ValueError(
                        "primerize_pca.v2 core/assembly-target binding is invalid"
                    )
            elif (
                self.design.target_scope != "core_insert"
                or self.design.assembly_target_length_bp
                not in {0, self.identity.sequence_length_bp}
                or self.design.assembly_target_checksum
                not in {"", self.identity.sequence_checksum}
                or self.design.core_insert_length_bp
                not in {0, self.identity.sequence_length_bp}
                or self.design.core_insert_checksum
                not in {"", self.identity.sequence_checksum}
                or self.design.core_start_0_based != 0
                or self.design.core_end_0_based
                not in {0, self.identity.sequence_length_bp}
            ):
                raise ValueError(
                    "primerize_pca.v1 requires an explicit core-insert target scope"
                )
            if not self.vector.name or self.vector.length_bp <= 0:
                raise ValueError("ready parameter manifest requires an explicit vector")
            if not _is_strict_sha256(self.vector.sequence_sha256):
                raise ValueError("ready parameter manifest requires vector sequence sha256")
            if not _is_strict_sha256(self.vector.linearized_sequence_sha256):
                raise ValueError(
                    "ready parameter manifest requires linearized vector sequence sha256"
                )
            vector_artifact = self.vector.homology_junction_artifact
            if vector_artifact is None:
                raise ValueError(
                    "ready parameter manifest requires vector homology junction artifact"
                )
            _require_artifact_role(
                vector_artifact,
                CodeDesignArtifactRole.VECTOR_HOMOLOGY_JUNCTION,
                "vector.homology_junction_artifact",
            )
            if not _is_strict_sha256(vector_artifact.sha256):
                raise ValueError("vector homology junction artifact requires sha256")
            linearization = self.vector.linearization
            cut_positions = linearization.get("cut_positions_0_based")
            linearized_length = linearization.get("linearized_length_bp")
            if (
                linearization.get("method")
                not in {"pcr", "inverse_pcr", "restriction_digest"}
                or not isinstance(cut_positions, list)
                or len(cut_positions) not in {1, 2}
                or len(set(cut_positions)) != len(cut_positions)
                or any(
                    not isinstance(position, int)
                    or isinstance(position, bool)
                    or not 0 <= position < self.vector.length_bp
                    for position in cut_positions
                )
                or not isinstance(linearized_length, int)
                or isinstance(linearized_length, bool)
                or not 0 < linearized_length <= self.vector.length_bp
                or not str(linearization.get("site_label") or "").strip()
                or linearization.get("material_requirement")
                != "prelinearized_vector"
                or linearization.get("ready_confirmation_required") is not True
                or linearization.get("confirmation_step_id") != "S0-VECTOR"
                or linearization.get("concentration_measurement_required") is not True
                or linearization.get("integrity_confirmation_required") is not True
            ):
                raise ValueError("ready vector linearization metadata is invalid")

            def validate_homology_arm(side: str, vector_end: str) -> str:
                arm = self.vector.homology_arms.get(side)
                if not isinstance(arm, dict):
                    raise ValueError(f"ready vector requires {side} homology arm")
                sequence = re.sub(
                    r"\s+", "", str(arm.get("sequence") or "")
                ).upper()
                length = arm.get("length_bp")
                digest = "sha256:" + hashlib.sha256(
                    sequence.encode("ascii")
                ).hexdigest()
                if (
                    not re.fullmatch(r"[ACGT]+", sequence)
                    or not isinstance(length, int)
                    or isinstance(length, bool)
                    or length != len(sequence)
                    or not 15 <= length <= 20
                    or arm.get("vector_end") != vector_end
                    or arm.get("insert_end")
                    != ("5_prime" if side == "left" else "3_prime")
                    or arm.get("sequence_sha256") != digest
                    or not str(arm.get("primer_name") or "").strip()
                ):
                    raise ValueError(f"ready vector {side} homology arm is invalid")
                return sequence

            left_arm = validate_homology_arm("left", "linearized_3_prime")
            right_arm = validate_homology_arm("right", "linearized_5_prime")
            primer_binding = self.vector.primer_binding
            first_binding = primer_binding.get("first") or {}
            last_binding = primer_binding.get("last") or {}
            if (
                primer_binding.get("primer_set_sha256")
                != self.design.primer_set_sha256
                or first_binding.get("name")
                != self.design.flanking_primers.get("forward_name")
                or last_binding.get("name")
                != self.design.flanking_primers.get("reverse_name")
                or not _is_strict_sha256(first_binding.get("sequence_sha256"))
                or not _is_strict_sha256(last_binding.get("sequence_sha256"))
                or first_binding.get("name")
                != self.vector.homology_arms["left"].get("primer_name")
                or last_binding.get("name")
                != self.vector.homology_arms["right"].get("primer_name")
            ):
                raise ValueError("ready vector primer binding is invalid")
            post_insert = self.vector.post_pcr_insert
            expected_insert_length = (
                len(left_arm) + self.identity.sequence_length_bp + len(right_arm)
            )
            if (
                post_insert.get("length_bp") != expected_insert_length
                or not _is_strict_sha256(post_insert.get("sequence_sha256"))
                or post_insert.get("core_sequence_sha256")
                != self.identity.sequence_checksum
                or post_insert.get("left_arm_sha256")
                != self.vector.homology_arms["left"].get("sequence_sha256")
                or post_insert.get("right_arm_sha256")
                != self.vector.homology_arms["right"].get("sequence_sha256")
            ):
                raise ValueError("ready Post-PCR insert homology binding is invalid")
            if self.design.primerize_schema_version == "primerize_pca.v2" and (
                post_insert.get("length_bp")
                != self.design.assembly_target_length_bp
                or post_insert.get("sequence_sha256")
                != self.design.assembly_target_checksum
                or self.design.core_start_0_based != len(left_arm)
                or self.design.core_end_0_based
                != len(left_arm) + self.identity.sequence_length_bp
            ):
                raise ValueError(
                    "primerize_pca.v2 Post-PCR insert does not equal the physical PCA target"
                )
            assembled = self.vector.assembled_construct
            if (
                assembled.get("length_bp")
                != linearized_length + self.identity.sequence_length_bp
                or not _is_strict_sha256(assembled.get("sequence_sha256"))
                or assembled.get("canonical_origin")
                != "linearized_vector_5_prime"
            ):
                raise ValueError("ready assembled-construct binding is invalid")
            selection = self.vector.selection
            if (
                not str(selection.get("marker_gene") or "").strip()
                or not str(selection.get("antibiotic") or "").strip()
                or not isinstance(
                    selection.get("working_plate_concentration_ug_ml"),
                    (int, float),
                )
                or isinstance(
                    selection.get("working_plate_concentration_ug_ml"), bool
                )
                or float(selection.get("working_plate_concentration_ug_ml")) <= 0
                or selection.get("confirmation_status") != "confirmed"
                or selection.get("confirmation_basis")
                not in {"vector_map", "user_confirmed"}
            ):
                raise ValueError("ready vector requires confirmed selectable marker")
            if self.vector.provenance is None:
                raise ValueError("ready parameter manifest requires vector provenance")
            if self.vector.provenance.origin == "unresolved":
                raise ValueError("ready parameter manifest forbids unresolved vector provenance")
            if not self.error_correction.assessed:
                raise ValueError("ready parameter manifest requires correction assessment")
            if self.error_correction.recommended is None:
                raise ValueError("ready parameter manifest requires correction decision")
            if self.error_correction.rounds is None:
                raise ValueError("ready parameter manifest requires correction rounds")
            if self.error_correction.provenance is None:
                raise ValueError("ready parameter manifest requires correction provenance")
            if self.error_correction.provenance.origin == "unresolved":
                raise ValueError(
                    "ready parameter manifest forbids unresolved correction provenance"
                )
            if (
                self.error_correction.recommended is False
                and self.error_correction.rounds != 0
            ):
                raise ValueError("recommended=false requires rounds=0")
            if self.error_correction.recommended is True:
                if self.error_correction.rounds != 1:
                    raise ValueError(
                        "ready PCA_ASSEMBLY_V1 currently supports exactly one "
                        "reviewed T7E1 correction round"
                    )
                _validate_one_round_t7e1_parameter_group(
                    self.protocol_parameters.get("error_correction")
                )
            elif "error_correction" in self.protocol_parameters:
                raise ValueError(
                    "recommended=false must not include correction reaction parameters"
                )
            round_assessment = self.error_correction.round_assessment
            required_round_fields = {
                "assessed_rounds",
                "executable_rounds",
                "productized_round_limit",
                "execution_cap_applied",
                "additional_rounds_not_executed",
                "residual_risk_review_required",
                "disposition",
            }
            if set(round_assessment) != required_round_fields:
                raise ValueError(
                    "ready correction round_assessment requires the complete reviewed disclosure"
                )
            assessed_rounds = round_assessment.get("assessed_rounds")
            executable_rounds = round_assessment.get("executable_rounds")
            additional_rounds = round_assessment.get(
                "additional_rounds_not_executed"
            )
            cap_applied = round_assessment.get("execution_cap_applied")
            review_required = round_assessment.get(
                "residual_risk_review_required"
            )
            if (
                isinstance(assessed_rounds, bool)
                or not isinstance(assessed_rounds, int)
                or isinstance(executable_rounds, bool)
                or not isinstance(executable_rounds, int)
                or isinstance(additional_rounds, bool)
                or not isinstance(additional_rounds, int)
                or round_assessment.get("productized_round_limit") != 1
                or executable_rounds != self.error_correction.rounds
                or executable_rounds > assessed_rounds
                or additional_rounds != assessed_rounds - executable_rounds
                or not isinstance(cap_applied, bool)
                or cap_applied != (additional_rounds > 0)
                or not isinstance(review_required, bool)
                or review_required != cap_applied
                or round_assessment.get("disposition")
                != (
                    "additional_rounds_not_executed_requires_expert_review"
                    if cap_applied
                    else "none"
                )
                or (
                    self.error_correction.recommended is False
                    and (assessed_rounds != 0 or executable_rounds != 0)
                )
                or (
                    self.error_correction.recommended is True
                    and executable_rounds != 1
                )
            ):
                raise ValueError(
                    "ready correction round_assessment is internally inconsistent"
                )
            if cap_applied and self.error_correction.downstream_action != (
                "protocol_review_must_accept_residual_fidelity_risk"
            ):
                raise ValueError(
                    "capped correction assessment requires an explicit residual-risk review action"
                )
            if not self.source_artifacts:
                raise ValueError("ready parameter manifest requires hashed source artifacts")
            for artifact in self.source_artifacts:
                if not _is_strict_sha256(artifact.sha256) or artifact.size_bytes is None:
                    raise ValueError("parameter source artifacts require sha256 and size")
            roles = {artifact.role for artifact in self.source_artifacts}
            required_roles = {
                CodeDesignArtifactRole.DESIGN_HANDOFF,
                CodeDesignArtifactRole.SEQUENCE_IDENTITY,
                CodeDesignArtifactRole.PRIMER_DESIGN,
                CodeDesignArtifactRole.SOURCE_FASTA,
                CodeDesignArtifactRole.OLIGO_ORDER,
                CodeDesignArtifactRole.ERROR_CORRECTION_PLAN,
                CodeDesignArtifactRole.VECTOR_HOMOLOGY_JUNCTION,
            }
            missing_roles = required_roles - roles
            if missing_roles:
                raise ValueError(
                    "ready parameter manifest is missing source roles: "
                    + ", ".join(sorted(role.value for role in missing_roles))
                )
            if self.identity.sequence_identity_artifact is None:
                raise ValueError("ready parameter manifest requires SequenceIdentityV3")
            _require_artifact_role(
                self.identity.sequence_identity_artifact,
                CodeDesignArtifactRole.SEQUENCE_IDENTITY,
                "identity.sequence_identity_artifact",
            )
            if not _is_strict_sha256(
                self.identity.sequence_identity_artifact.sha256
            ):
                raise ValueError("SequenceIdentityV3 artifact requires a strict sha256")
            binding = self.identity.sequence_identity_binding
            if binding.get("status") not in {
                "direct",
                "derived_through_optimization",
            }:
                raise ValueError("SequenceIdentityV3 must bind to the primer input")
            if binding.get("status") == "derived_through_optimization":
                required_roles.add(CodeDesignArtifactRole.OPTIMIZATION_REPORT)
            selection_status = binding.get("selection_status")
            if selection_status == "approved":
                approval_artifact = self.identity.sequence_identity_approval_artifact
                if approval_artifact is None:
                    raise ValueError(
                        "approved SequenceIdentityV3 requires an approval receipt artifact"
                    )
                _require_artifact_role(
                    approval_artifact,
                    CodeDesignArtifactRole.SEQUENCE_IDENTITY_APPROVAL,
                    "identity.sequence_identity_approval_artifact",
                )
                if not _is_strict_sha256(approval_artifact.sha256):
                    raise ValueError("sequence identity approval receipt requires sha256")
                if binding.get("approval_receipt_status") != "verified":
                    raise ValueError(
                        "approved SequenceIdentityV3 requires a verified approval receipt"
                    )
                approved_suffix = "_sequence_identity_approved.json"
                receipt_suffix = "_sequence_identity_approval_receipt.json"
                if not self.identity.sequence_identity_artifact.path.endswith(
                    approved_suffix
                ) or not approval_artifact.path.endswith(receipt_suffix):
                    raise ValueError(
                        "approved identity and receipt must use the canonical filenames"
                    )
                if self.identity.sequence_identity_artifact.path[
                    : -len(approved_suffix)
                ] != approval_artifact.path[: -len(receipt_suffix)]:
                    raise ValueError(
                        "approved identity and receipt must have the same gene stem"
                    )
                required_roles.add(CodeDesignArtifactRole.SEQUENCE_IDENTITY_APPROVAL)
            elif selection_status == "not_required":
                if self.identity.sequence_identity_approval_artifact is not None:
                    raise ValueError(
                        "selection_status=not_required cannot carry an approval receipt"
                    )
                if binding.get("status") != "direct":
                    raise ValueError(
                        "selection_status=not_required requires direct sequence binding"
                    )
            else:
                raise ValueError(
                    "ready SequenceIdentityV3 requires selection_status approved or not_required"
                )

            roles = {artifact.role for artifact in self.source_artifacts}
            missing_roles = required_roles - roles
            if missing_roles:
                raise ValueError(
                    "ready parameter manifest is missing source roles: "
                    + ", ".join(sorted(role.value for role in missing_roles))
                )
            identity_matches = [
                artifact
                for artifact in self.source_artifacts
                if artifact.role == CodeDesignArtifactRole.SEQUENCE_IDENTITY
                and artifact.path == self.identity.sequence_identity_artifact.path
                and artifact.sha256 == self.identity.sequence_identity_artifact.sha256
            ]
            if len(identity_matches) != 1:
                raise ValueError(
                    "selected SequenceIdentityV3 must appear exactly once in source_artifacts"
                )
            if self.identity.sequence_identity_approval_artifact is not None:
                approval_matches = [
                    artifact
                    for artifact in self.source_artifacts
                    if artifact.role
                    == CodeDesignArtifactRole.SEQUENCE_IDENTITY_APPROVAL
                    and artifact.path
                    == self.identity.sequence_identity_approval_artifact.path
                    and artifact.sha256
                    == self.identity.sequence_identity_approval_artifact.sha256
                ]
                if len(approval_matches) != 1:
                    raise ValueError(
                        "approval receipt must appear exactly once in source_artifacts"
                    )
            vector_matches = [
                artifact
                for artifact in self.source_artifacts
                if artifact.role == CodeDesignArtifactRole.VECTOR_HOMOLOGY_JUNCTION
                and artifact.path == vector_artifact.path
                and artifact.sha256 == vector_artifact.sha256
            ]
            if len(vector_matches) != 1:
                raise ValueError(
                    "vector homology junction must appear exactly once in source_artifacts"
                )

            if not _is_strict_sha256(self.parameter_policy.get("sha256")):
                raise ValueError("ready parameter manifest requires a hashed parameter policy")
            required_groups = {
                "oligo_pool",
                "pca",
                "bead_cleanup",
                "post_pcr",
                "colony_pcr",
                "gibson",
                "transformation",
                "handling",
                "selection",
            }
            missing_groups = required_groups - self.protocol_parameters.keys()
            if missing_groups:
                raise ValueError(
                    "ready manifest is missing parameter groups: "
                    + ", ".join(sorted(missing_groups))
                )
            for group, values in self.protocol_parameters.items():
                if not isinstance(values, dict) or not values:
                    raise ValueError(f"ready manifest has invalid {group} parameters")
                provenance = values.get("provenance")
                if not isinstance(provenance, dict):
                    raise ValueError(f"ready manifest is missing {group} provenance")
                scalar_fields = {
                    field
                    for field, value in values.items()
                    if field != "provenance"
                    and isinstance(value, (str, int, float, bool))
                }
                if not scalar_fields:
                    raise ValueError(f"ready manifest has no scalar {group} parameters")
                missing_provenance = scalar_fields - provenance.keys()
                if missing_provenance:
                    raise ValueError(
                        f"ready manifest is missing {group} provenance for: "
                        + ", ".join(sorted(missing_provenance))
                    )
                for field in scalar_fields:
                    field_provenance = ProtocolParameterProvenance.model_validate(
                        provenance[field]
                    )
                    if field_provenance.origin == "unresolved":
                        raise ValueError(
                            "ready manifest forbids unresolved provenance for "
                            f"{group}.{field}"
                        )

            expected_p510_binding = {
                "master_mix_vendor": "Vazyme",
                "master_mix_name": "2 × Phanta Flash Master Mix",
                "master_mix_catalog": "P510",
                "master_mix_variant": "non-dye",
            }
            selection_parameters = self.protocol_parameters["selection"]
            for field in (
                "marker_gene",
                "antibiotic",
                "working_plate_concentration_ug_ml",
                "confirmation_status",
                "confirmation_basis",
            ):
                if selection_parameters.get(field) != self.vector.selection.get(field):
                    raise ValueError(
                        f"selection.{field} must bind the vector junction artifact"
                    )
            for group in ("pca", "post_pcr"):
                values = self.protocol_parameters[group]
                for field, expected in expected_p510_binding.items():
                    if values.get(field) != expected:
                        raise ValueError(
                            f"{group}.{field} must bind Vazyme P510 non-dye"
                        )
            expected_bead_binding = {
                "bead_vendor": "MGI Tech",
                "bead_product_name": "MGIEasy DNA Clean Beads",
                "bead_catalog": "1000005278",
                "bead_specification": "8 mL",
            }
            bead_cleanup = self.protocol_parameters["bead_cleanup"]
            for field, expected in expected_bead_binding.items():
                if bead_cleanup.get(field) != expected:
                    raise ValueError(
                        f"bead_cleanup.{field} must bind MGI 1000005278"
                    )
            expected_colony_binding = {
                "master_mix_vendor": "Vazyme",
                "master_mix_name": "2 × Rapid Taq Master Mix",
                "master_mix_catalog": "P222",
                "master_mix_variant": "green_loading_buffer",
            }
            colony_product = self.protocol_parameters["colony_pcr"]
            for field, expected in expected_colony_binding.items():
                if colony_product.get(field) != expected:
                    raise ValueError(
                        f"colony_pcr.{field} must bind Vazyme P222"
                    )
            expected_colony_gate = {
                "screen_count_status": "requires_user_confirmation_after_plating",
                "screen_count_confirmation_step_id": "S11-0",
                "screen_count_manual_only": True,
                "positive_control_required": True,
                "negative_control_required": True,
                "reaction_count_formula": (
                    "N_colonies + positive_control + negative_control"
                ),
                "master_mix_dead_volume_status": "requires_user_confirmation",
            }
            for field, expected in expected_colony_gate.items():
                if colony_product.get(field) != expected:
                    raise ValueError(
                        f"colony_pcr.{field} must preserve the manual screening gate"
                    )

            assembly = self.protocol_parameters["gibson"]
            expected_assembly_binding = {
                "assembly_method": "clonexpress_ii",
                "kit_vendor": "Vazyme",
                "kit_name": "ClonExpress II One Step Cloning Kit",
                "kit_catalog": "C112",
            }
            for field, expected in expected_assembly_binding.items():
                if assembly.get(field) != expected:
                    raise ValueError(
                        f"gibson.{field} must bind the C112 product policy: {expected}"
                    )
            transformation = self.protocol_parameters["transformation"]
            expected_cell_binding = {
                "competent_cell_vendor": "Vazyme",
                "competent_cell_name": "Fast-T1 Chemically Competent Cell",
                "competent_cell_catalog": "C505",
                "protocol_variant": "standard_30min_ice_high_efficiency_recovery",
                "mixing_method": "finger_flick_until_mixed",
                "vortex_allowed": False,
                "manual_only": True,
                "automation_mode": "manual_only",
            }
            for field, expected in expected_cell_binding.items():
                if transformation.get(field) != expected:
                    raise ValueError(
                        "transformation product binding mismatch for "
                        f"{field}: expected {expected}"
                    )
            def numeric(group: str, field: str) -> float:
                value = self.protocol_parameters[group].get(field)
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError(f"{group}.{field} must be numeric")
                return float(value)

            assembly_product_ul = numeric(
                "transformation", "assembly_product_ul"
            )
            competent_cells_ul = numeric("transformation", "competent_cells_ul")
            max_product_fraction = numeric(
                "transformation", "max_assembly_product_fraction"
            )
            if assembly_product_ul > competent_cells_ul * max_product_fraction:
                raise ValueError(
                    "ClonExpress II product exceeds the competent-cell volume limit"
                )

            pool = self.protocol_parameters["oligo_pool"]
            if (
                pool.get("target_concentration_basis")
                != "aggregate_total_oligo"
                or pool.get("stock_preparation_mode")
                != "label_nmole_or_confirmed_stock"
                or pool.get("stock_confirmation_required") is not True
                or pool.get("stock_confirmation_manual_only") is not True
                or pool.get("stock_confirmation_step_id") != "S1-2"
            ):
                raise ValueError(
                    "ready oligo pool requires the manual S1-2 stock confirmation gate"
                )
            pool_source_concentration = numeric(
                "oligo_pool", "source_concentration_um"
            )
            pool_target_concentration = numeric(
                "oligo_pool", "target_concentration_um"
            )
            working_concentration = numeric(
                "oligo_pool", "working_concentration_um"
            )
            working_volume_per_oligo = numeric(
                "oligo_pool", "working_solution_volume_per_oligo_ul"
            )
            stock_target_concentration = numeric(
                "oligo_pool", "stock_target_concentration_um"
            )
            stock_ul_per_nmole = numeric(
                "oligo_pool", "stock_reconstitution_ul_per_label_nmole"
            )
            if not math.isclose(
                stock_target_concentration,
                pool_source_concentration,
                abs_tol=1e-9,
            ) or not math.isclose(
                stock_ul_per_nmole,
                1000.0 / stock_target_concentration,
                abs_tol=1e-9,
            ):
                raise ValueError("oligo stock reconstitution formula is inconsistent")
            if (
                not 0 < working_concentration < pool_source_concentration
                or not math.isclose(
                    pool_target_concentration, working_concentration, abs_tol=1e-9
                )
            ):
                raise ValueError("oligo pool target concentration is physically invalid")
            pool_total = numeric("oligo_pool", "total_volume_ul")
            pool_aliquot = numeric("oligo_pool", "aliquot_per_oligo_ul")
            stock_input_per_oligo = numeric(
                "oligo_pool", "stock_input_per_oligo_ul"
            )
            working_water_per_oligo = numeric(
                "oligo_pool", "working_dilution_water_per_oligo_ul"
            )
            stock_input_total = numeric("oligo_pool", "stock_input_total_ul")
            working_water_total = numeric(
                "oligo_pool", "working_dilution_water_total_ul"
            )
            working_solution_total = numeric(
                "oligo_pool", "working_solution_total_ul"
            )
            working_remaining_per_oligo = numeric(
                "oligo_pool", "working_solution_remaining_per_oligo_ul"
            )
            pool_per_oligo = numeric(
                "oligo_pool", "per_oligo_final_concentration_um"
            )
            pool_working = numeric("oligo_pool", "working_aliquot_ul")
            pool_requested_working = numeric(
                "oligo_pool", "requested_working_aliquot_ul"
            )
            pool_remaining = numeric(
                "oligo_pool", "remaining_storage_volume_ul"
            )
            nominal_capacity = numeric(
                "oligo_pool", "pool_container_nominal_capacity_ul"
            )
            max_fill_fraction = numeric(
                "oligo_pool", "pool_container_max_fill_fraction"
            )
            working_capacity = numeric(
                "oligo_pool", "pool_container_working_capacity_ul"
            )
            expected_stock_input = (
                working_volume_per_oligo
                * working_concentration
                / pool_source_concentration
            )
            if not math.isclose(
                stock_input_per_oligo,
                expected_stock_input,
                abs_tol=0.001,
            ) or not math.isclose(
                working_water_per_oligo,
                working_volume_per_oligo - expected_stock_input,
                abs_tol=0.001,
            ):
                raise ValueError(
                    "oligo working-solution C1V1=C2V2 derivation is inconsistent"
                )
            if not math.isclose(
                stock_input_total,
                self.design.primer_count * stock_input_per_oligo,
                abs_tol=0.001,
            ) or not math.isclose(
                working_water_total,
                self.design.primer_count * working_water_per_oligo,
                abs_tol=0.001,
            ) or not math.isclose(
                working_solution_total,
                self.design.primer_count * working_volume_per_oligo,
                abs_tol=0.001,
            ):
                raise ValueError("oligo working-solution totals are inconsistent")
            if not math.isclose(
                pool_total,
                self.design.primer_count * pool_aliquot,
                abs_tol=0.001,
            ) or not math.isclose(
                working_remaining_per_oligo,
                working_volume_per_oligo - pool_aliquot,
                abs_tol=0.001,
            ):
                raise ValueError("oligo pool/working-stock volumes are inconsistent")
            if not math.isclose(
                pool_per_oligo,
                pool_target_concentration / self.design.primer_count,
                abs_tol=1e-6,
            ):
                raise ValueError(
                    "oligo_pool.per_oligo_final_concentration_um is inconsistent"
                )
            if not math.isclose(
                pool_working,
                min(pool_requested_working, pool_total),
                abs_tol=0.001,
            ) or not math.isclose(
                pool_remaining,
                pool_total - pool_working,
                abs_tol=0.001,
            ):
                raise ValueError("oligo pool aliquot/storage volumes are inconsistent")
            if (
                not 0 < max_fill_fraction < 1
                or not math.isclose(
                    working_capacity,
                    nominal_capacity * max_fill_fraction,
                    abs_tol=0.001,
                )
                or pool_total > working_capacity
            ):
                raise ValueError(
                    "oligo pool exceeds or misstates the validated working capacity"
                )
            handling = self.protocol_parameters["handling"]
            pool_mix_fraction = numeric("handling", "pool_mix_fraction")
            pool_mix_cap = numeric("handling", "pool_mix_volume_cap_ul")
            pool_mix_volume = numeric("handling", "pool_mix_volume_ul")
            expected_pool_mix = min(pool_total * pool_mix_fraction, pool_mix_cap)
            if not 0 < pool_mix_fraction <= 1 or not math.isclose(
                pool_mix_volume, expected_pool_mix, abs_tol=0.001
            ):
                raise ValueError("handling.pool_mix_volume_ul is inconsistent")
            expected_pipette = (
                "P20"
                if pool_mix_volume <= 20
                else "P200"
                if pool_mix_volume <= 200
                else "P1000"
            )
            if handling.get("pool_mix_pipette") != expected_pipette:
                raise ValueError("handling.pool_mix_pipette is inconsistent")

            pca_total = numeric("pca", "reaction_volume_ul")
            pca_components = sum(
                numeric("pca", field)
                for field in ("master_mix_ul", "water_ul", "oligo_pool_input_ul")
            )
            if not math.isclose(pca_total, pca_components, abs_tol=0.001):
                raise ValueError("PCA component volumes do not sum to reaction volume")
            protocol_target_length = (
                self.design.assembly_target_length_bp
                or self.identity.sequence_length_bp
            )
            expected_pca_extension = max(
                int(numeric("pca", "minimum_extension_seconds")),
                math.ceil(protocol_target_length / 1000)
                * int(numeric("pca", "extension_seconds_per_kb")),
            )
            if int(numeric("pca", "extension_seconds")) != expected_pca_extension:
                raise ValueError("pca.extension_seconds derivation is inconsistent")

            post_total = numeric("post_pcr", "reaction_volume_ul")
            post_components = sum(
                numeric("post_pcr", field)
                for field in (
                    "master_mix_ul",
                    "water_ul",
                    "forward_primer_ul",
                    "reverse_primer_ul",
                    "template_ul",
                )
            )
            if not math.isclose(post_total, post_components, abs_tol=0.001):
                raise ValueError("Post-PCR component volumes do not sum to reaction volume")
            flanking = self.design.flanking_primers
            if (
                self.protocol_parameters["post_pcr"].get("primer_working_source")
                != "first_and_last_oligo_working_solutions"
                or self.protocol_parameters["post_pcr"].get("forward_primer_name")
                != flanking.get("forward_name")
                or self.protocol_parameters["post_pcr"].get("reverse_primer_name")
                != flanking.get("reverse_name")
                or not math.isclose(
                    numeric("post_pcr", "primer_concentration_um"),
                    working_concentration,
                    abs_tol=1e-9,
                )
                or not math.isclose(
                    numeric("colony_pcr", "primer_concentration_um"),
                    working_concentration,
                    abs_tol=1e-9,
                )
            ):
                raise ValueError(
                    "Post-PCR/colony F/R must bind the first/last oligo working solutions"
                )
            required_flanking_use = max(
                numeric("post_pcr", "forward_primer_ul")
                + numeric("colony_pcr", "forward_primer_ul"),
                numeric("post_pcr", "reverse_primer_ul")
                + numeric("colony_pcr", "reverse_primer_ul"),
            )
            if working_remaining_per_oligo < required_flanking_use:
                raise ValueError("flanking-primer working solution volume is insufficient")

            bead_ratio = numeric("bead_cleanup", "bead_to_sample_ratio")
            if not math.isclose(
                numeric("bead_cleanup", "pca_bead_volume_ul"),
                pca_total * bead_ratio,
                abs_tol=0.001,
            ):
                raise ValueError("PCA bead-volume derivation is inconsistent")
            if not math.isclose(
                numeric("bead_cleanup", "post_pcr_bead_volume_ul"),
                post_total * bead_ratio,
                abs_tol=0.001,
            ):
                raise ValueError("Post-PCR bead-volume derivation is inconsistent")

            colony_total = numeric("colony_pcr", "reaction_volume_ul")
            colony_components = sum(
                numeric("colony_pcr", field)
                for field in (
                    "rapid_taq_master_mix_ul",
                    "forward_primer_ul",
                    "reverse_primer_ul",
                    "water_ul",
                )
            )
            if not math.isclose(colony_total, colony_components, abs_tol=0.001):
                raise ValueError("colony-PCR component volumes do not sum to reaction volume")
            expected_colony_annealing = round(
                float(flanking.get("mean_tm_c") or 0)
                + numeric("colony_pcr", "annealing_delta_from_mean_flanking_tm_c")
            )
            if int(numeric("colony_pcr", "annealing_temperature_c")) != int(
                expected_colony_annealing
            ):
                raise ValueError(
                    "colony_pcr.annealing_temperature_c derivation is inconsistent"
                )
            expected_colony_extension = max(
                int(numeric("colony_pcr", "minimum_extension_seconds")),
                math.ceil(protocol_target_length / 1000)
                * int(numeric("colony_pcr", "extension_seconds_per_kb")),
            )
            if int(numeric("colony_pcr", "extension_seconds")) != expected_colony_extension:
                raise ValueError("colony_pcr.extension_seconds derivation is inconsistent")

            mass_factor = numeric("gibson", "dsdna_mass_ng_per_pmol_bp")
            expected_vector_mass = (
                numeric("gibson", "vector_target_pmol")
                * int(self.vector.linearization.get("linearized_length_bp") or 0)
                * mass_factor
            )
            expected_insert_mass = (
                numeric("gibson", "insert_target_pmol")
                * int(self.vector.post_pcr_insert.get("length_bp") or 0)
                * mass_factor
            )
            if not math.isclose(
                numeric("gibson", "vector_target_mass_ng"),
                expected_vector_mass,
                abs_tol=0.001,
            ):
                raise ValueError("ClonExpress II vector mass derivation is inconsistent")
            if not math.isclose(
                numeric("gibson", "insert_target_mass_ng"),
                expected_insert_mass,
                abs_tol=0.001,
            ):
                raise ValueError("ClonExpress II insert mass derivation is inconsistent")
        return self


class ProtocolToManualSopInputContract(CodeDesignContractModel):
    """Stage 1 input contract for an isolated protocol-to-manual-SOP run."""

    schema_version: str = "code_design.protocol_to_manual_sop.input.v1"
    workflow_id: str = Field(min_length=1)
    source_protocol_artifact: CodeDesignArtifactRef
    experiment_context_artifact: CodeDesignArtifactRef
    parameter_manifest_artifact: CodeDesignArtifactRef
    upstream_bundle_id: Optional[str] = None
    unresolved_questions: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_stage1_input(self) -> "ProtocolToManualSopInputContract":
        _require_artifact_role(
            self.source_protocol_artifact,
            CodeDesignArtifactRole.SOURCE_PROTOCOL,
            "source_protocol_artifact",
        )
        _require_artifact_role(
            self.experiment_context_artifact,
            CodeDesignArtifactRole.EXPERIMENT_CONTEXT,
            "experiment_context_artifact",
        )
        _require_artifact_role(
            self.parameter_manifest_artifact,
            CodeDesignArtifactRole.PROTOCOL_PARAMETER_MANIFEST,
            "parameter_manifest_artifact",
        )
        return self

    def to_input_manifest(self) -> StageInputManifest:
        """Return the artifact-only manifest used to start the Stage 1 build run."""

        artifacts = [self.source_protocol_artifact]
        artifacts.append(self.experiment_context_artifact)
        artifacts.append(self.parameter_manifest_artifact)
        return StageInputManifest(
            workflow_id=self.workflow_id,
            stage=CodeDesignStage.STAGE1_PROTOCOL_TO_MANUAL_SOP,
            run_kind=CodeDesignRunKind.BUILD,
            upstream_bundle_id=self.upstream_bundle_id,
            allowed_artifacts=artifacts,
            required_artifact_roles=[
                CodeDesignArtifactRole.SOURCE_PROTOCOL,
                CodeDesignArtifactRole.EXPERIMENT_CONTEXT,
                CodeDesignArtifactRole.PROTOCOL_PARAMETER_MANIFEST,
            ],
            prompt_directives=[
                "Read only the declared source protocol, experiment context, and ready parameter manifest.",
                "Write manual SOP, handoff, session log, rubric files, review payload, and review form.",
                "Do not generate device SOP, Python, output_protocol.json, or hardware execution artifacts.",
            ],
        )


class ManualSopCorrectionReview(CodeDesignContractModel):
    """Explicit Stage 1 disclosure of correction-round execution and residual risk."""

    applicable: bool
    recommended: Optional[bool]
    assessed_rounds: int = Field(ge=0)
    executable_rounds: int = Field(ge=0)
    additional_rounds_not_executed: int = Field(ge=0)
    residual_risk_review_required: bool
    explicit_residual_risk_acceptance_required: bool
    disposition: Literal[
        "not_applicable",
        "none",
        "additional_rounds_not_executed_requires_expert_review",
    ]
    review_question: Optional[str] = None

    @classmethod
    def from_parameter_manifest(
        cls,
        parameter_manifest: Mapping[str, Any],
    ) -> "ManualSopCorrectionReview":
        """Derive the only legal Stage 1 disclosure from one PCA manifest."""

        if parameter_manifest.get("workflow_type") != "PCA_ASSEMBLY_V1":
            raise ValueError(
                "correction review requires a PCA_ASSEMBLY_V1 parameter manifest"
            )
        correction = parameter_manifest.get("error_correction")
        if not isinstance(correction, Mapping):
            raise ValueError(
                "parameter manifest is missing error_correction disclosure"
            )
        assessment = correction.get("round_assessment")
        required_assessment_fields = {
            "assessed_rounds",
            "executable_rounds",
            "productized_round_limit",
            "execution_cap_applied",
            "additional_rounds_not_executed",
            "residual_risk_review_required",
            "disposition",
        }
        if not isinstance(assessment, Mapping) or set(assessment) != (
            required_assessment_fields
        ):
            raise ValueError(
                "parameter manifest correction round_assessment is incomplete"
            )
        recommended = correction.get("recommended")
        rounds = correction.get("rounds")
        assessed = assessment.get("assessed_rounds")
        executable = assessment.get("executable_rounds")
        additional = assessment.get("additional_rounds_not_executed")
        limit = assessment.get("productized_round_limit")
        cap_applied = assessment.get("execution_cap_applied")
        residual_required = assessment.get("residual_risk_review_required")
        expected_cap = isinstance(additional, int) and not isinstance(
            additional, bool
        ) and additional > 0
        expected_disposition = (
            "additional_rounds_not_executed_requires_expert_review"
            if expected_cap
            else "none"
        )
        if (
            correction.get("assessed") is not True
            or not isinstance(recommended, bool)
            or isinstance(rounds, bool)
            or not isinstance(rounds, int)
            or isinstance(assessed, bool)
            or not isinstance(assessed, int)
            or isinstance(executable, bool)
            or not isinstance(executable, int)
            or isinstance(additional, bool)
            or not isinstance(additional, int)
            or assessed < 0
            or executable < 0
            or additional < 0
            or limit != 1
            or executable != rounds
            or executable > assessed
            or additional != assessed - executable
            or not isinstance(cap_applied, bool)
            or cap_applied != expected_cap
            or not isinstance(residual_required, bool)
            or residual_required != expected_cap
            or assessment.get("disposition") != expected_disposition
            or (recommended is False and (assessed != 0 or executable != 0))
            or (recommended is True and executable != 1)
            or (
                expected_cap
                and correction.get("downstream_action")
                != "protocol_review_must_accept_residual_fidelity_risk"
            )
        ):
            raise ValueError(
                "parameter manifest correction disclosure is internally inconsistent"
            )
        question = (
            "Do you explicitly accept proceeding with one reviewed T7E1 round while "
            f"{additional} risk-indicated additional round(s) remain unexecuted, "
            "with the associated residual construct-fidelity risk?"
            if residual_required
            else None
        )
        return cls(
            applicable=True,
            recommended=recommended,
            assessed_rounds=assessed,
            executable_rounds=executable,
            additional_rounds_not_executed=additional,
            residual_risk_review_required=residual_required,
            explicit_residual_risk_acceptance_required=residual_required,
            disposition=expected_disposition,
            review_question=question,
        )

    @model_validator(mode="after")
    def validate_correction_review(self) -> "ManualSopCorrectionReview":
        if not self.applicable:
            if (
                self.recommended is not None
                or self.assessed_rounds != 0
                or self.executable_rounds != 0
                or self.additional_rounds_not_executed != 0
                or self.residual_risk_review_required
                or self.explicit_residual_risk_acceptance_required
                or self.disposition != "not_applicable"
                or self.review_question is not None
            ):
                raise ValueError(
                    "non-applicable correction review must not carry a correction decision"
                )
            return self
        if self.recommended is None:
            raise ValueError("applicable correction review requires a decision")
        if self.executable_rounds > self.assessed_rounds:
            raise ValueError("executable correction rounds exceed assessed rounds")
        if self.additional_rounds_not_executed != (
            self.assessed_rounds - self.executable_rounds
        ):
            raise ValueError("additional correction rounds are inconsistent")
        residual_required = self.additional_rounds_not_executed > 0
        if (
            self.residual_risk_review_required != residual_required
            or self.explicit_residual_risk_acceptance_required
            != residual_required
            or self.disposition
            != (
                "additional_rounds_not_executed_requires_expert_review"
                if residual_required
                else "none"
            )
        ):
            raise ValueError("correction residual-risk disclosure is inconsistent")
        if self.recommended is False and (
            self.assessed_rounds != 0 or self.executable_rounds != 0
        ):
            raise ValueError("recommended=false requires zero correction rounds")
        if self.recommended is True and self.executable_rounds != 1:
            raise ValueError(
                "Stage 1 currently supports one executable correction round"
            )
        if residual_required:
            if not str(self.review_question or "").strip():
                raise ValueError(
                    "residual correction risk requires an explicit acceptance question"
                )
        elif self.review_question is not None:
            raise ValueError(
                "a correction review question is allowed only for residual risk"
            )
        return self


class ManualSopReviewPayload(CodeDesignContractModel):
    """Structured payload for the Stage 1 SOP review card."""

    schema_version: str = "code_design.manual_sop_review_payload.v1"
    review_type: Literal["sop_review"] = "sop_review"
    workflow_id: str = Field(min_length=1)
    bundle_id: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    manual_sop_artifact: CodeDesignArtifactRef
    validation_results: list[ValidationResult] = Field(default_factory=list)
    output_files: list[CodeDesignArtifactRef] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    error_correction_review: ManualSopCorrectionReview
    requires_expert_review: bool = True

    @model_validator(mode="after")
    def validate_manual_sop_review_payload(self) -> "ManualSopReviewPayload":
        _require_artifact_role(
            self.manual_sop_artifact,
            CodeDesignArtifactRole.MANUAL_SOP,
            "manual_sop_artifact",
        )
        if not self.requires_expert_review:
            raise ValueError("Stage 1 manual SOP payload requires independent review")
        correction_review = self.error_correction_review
        if correction_review.explicit_residual_risk_acceptance_required:
            disclosure = (
                f"assessed={correction_review.assessed_rounds}; "
                f"executable={correction_review.executable_rounds}; "
                "additional_not_executed="
                f"{correction_review.additional_rounds_not_executed}; "
                "explicit residual-risk acceptance required"
            )
            if disclosure not in self.summary:
                raise ValueError(
                    "Stage 1 review summary omits the correction residual-risk disclosure"
                )
            if correction_review.review_question not in self.open_questions:
                raise ValueError(
                    "Stage 1 open questions omit residual-risk acceptance"
                )
        if not self.validation_results or any(
            result.status != CodeDesignCheckStatus.PASS
            for result in self.validation_results
        ):
            raise ValueError("Stage 1 review payload requires passing validation")
        roles = {artifact.role for artifact in self.output_files}
        required_roles = {
            CodeDesignArtifactRole.MANUAL_SOP,
            CodeDesignArtifactRole.SOURCE_PROTOCOL,
            CodeDesignArtifactRole.PROTOCOL_PARAMETER_MANIFEST,
            CodeDesignArtifactRole.VALIDATION_REPORT,
        }
        missing = required_roles - roles
        if missing:
            raise ValueError(
                "Stage 1 review payload is missing roles: "
                + ", ".join(sorted(role.value for role in missing))
            )
        for role in required_roles:
            matching = [
                artifact for artifact in self.output_files if artifact.role == role
            ]
            if len(matching) != 1:
                raise ValueError(
                    "Stage 1 review payload requires exactly one artifact for role="
                    f"{role.value}"
                )
        output_manual = next(
            artifact
            for artifact in self.output_files
            if artifact.role == CodeDesignArtifactRole.MANUAL_SOP
        )
        if output_manual != self.manual_sop_artifact:
            raise ValueError(
                "manual_sop_artifact must equal the manual SOP in output_files"
            )
        if any(
            artifact.sha256 is None or artifact.size_bytes is None
            for artifact in self.output_files
        ):
            raise ValueError("Stage 1 review artifacts require sha256 and size")
        return self

    def assert_matches_parameter_manifest(
        self,
        parameter_manifest: Mapping[str, Any],
    ) -> None:
        """Fail when correction review semantics differ from the frozen manifest."""

        if parameter_manifest.get("workflow_id") != self.workflow_id:
            raise ValueError(
                "Stage 1 review payload identifies another parameter manifest"
            )
        expected = ManualSopCorrectionReview.from_parameter_manifest(
            parameter_manifest
        )
        if self.error_correction_review.model_dump(mode="json") != (
            expected.model_dump(mode="json")
        ):
            raise ValueError(
                "Stage 1 correction review does not match the parameter manifest"
            )


class ProtocolToManualSopOutputContract(CodeDesignContractModel):
    """Stage 1 output contract and frozen handoff bundle source."""

    schema_version: str = "code_design.protocol_to_manual_sop.output.v1"
    workflow_id: str = Field(min_length=1)
    revision: int = Field(default=1, ge=1)
    input_manifest_id: Optional[str] = None
    producer_run_id: Optional[str] = None
    parent_bundle_id: Optional[str] = None
    manual_sop_artifact: CodeDesignArtifactRef
    context_handoff_artifact: CodeDesignArtifactRef
    session_log_artifact: CodeDesignArtifactRef
    expert_review_form_artifact: CodeDesignArtifactRef
    rubric_json_artifact: CodeDesignArtifactRef
    rubric_report_artifact: CodeDesignArtifactRef
    validation_report_artifact: CodeDesignArtifactRef
    review_payload_artifact: CodeDesignArtifactRef
    validation_results: list[ValidationResult] = Field(default_factory=list)
    review_payload: ManualSopReviewPayload
    created_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def validate_stage1_output(self) -> "ProtocolToManualSopOutputContract":
        role_fields = {
            "manual_sop_artifact": (
                self.manual_sop_artifact,
                CodeDesignArtifactRole.MANUAL_SOP,
            ),
            "context_handoff_artifact": (
                self.context_handoff_artifact,
                CodeDesignArtifactRole.CONTEXT_HANDOFF,
            ),
            "session_log_artifact": (
                self.session_log_artifact,
                CodeDesignArtifactRole.SESSION_LOG,
            ),
            "expert_review_form_artifact": (
                self.expert_review_form_artifact,
                CodeDesignArtifactRole.EXPERT_REVIEW_FORM,
            ),
            "rubric_json_artifact": (
                self.rubric_json_artifact,
                CodeDesignArtifactRole.RUBRIC_JSON,
            ),
            "rubric_report_artifact": (
                self.rubric_report_artifact,
                CodeDesignArtifactRole.RUBRIC_REPORT,
            ),
            "validation_report_artifact": (
                self.validation_report_artifact,
                CodeDesignArtifactRole.VALIDATION_REPORT,
            ),
            "review_payload_artifact": (
                self.review_payload_artifact,
                CodeDesignArtifactRole.REVIEW_PAYLOAD,
            ),
        }
        for field_name, (artifact, role) in role_fields.items():
            _require_artifact_role(artifact, role, field_name)

        if self.review_payload.workflow_id != self.workflow_id:
            raise ValueError("review_payload.workflow_id must match workflow_id")
        if self.review_payload.manual_sop_artifact != self.manual_sop_artifact:
            raise ValueError("review_payload.manual_sop_artifact must match output")

        return self

    @property
    def output_artifacts(self) -> list[CodeDesignArtifactRef]:
        return [
            self.manual_sop_artifact,
            self.context_handoff_artifact,
            self.session_log_artifact,
            self.expert_review_form_artifact,
            self.rubric_json_artifact,
            self.rubric_report_artifact,
            self.validation_report_artifact,
            self.review_payload_artifact,
        ]

    def to_artifact_bundle(self) -> ArtifactBundle:
        """Freeze Stage 1 outputs as the downstream bundle for review/Stage 2."""

        output_manifest = StageOutputManifest(
            workflow_id=self.workflow_id,
            stage=CodeDesignStage.STAGE1_PROTOCOL_TO_MANUAL_SOP,
            run_kind=CodeDesignRunKind.BUILD,
            produced_artifacts=self.output_artifacts,
            validation_results=self.validation_results,
            review_payload=self.review_payload.model_dump(mode="json"),
        )
        return ArtifactBundle(
            workflow_id=self.workflow_id,
            stage=CodeDesignStage.STAGE1_PROTOCOL_TO_MANUAL_SOP,
            kind=CodeDesignBundleKind.STAGE_OUTPUT,
            revision=self.revision,
            producer_run_id=self.producer_run_id,
            parent_bundle_id=self.parent_bundle_id,
            input_manifest_id=self.input_manifest_id,
            artifacts=self.output_artifacts,
            output_manifest=output_manifest,
            summary=self.review_payload.summary,
        )


class ManualSopToDeviceSopInputContract(CodeDesignContractModel):
    """Stage 2 input contract for an isolated manual-SOP-to-device-SOP run."""

    schema_version: str = "code_design.manual_sop_to_device_sop.input.v1"
    workflow_id: str = Field(min_length=1)
    manual_sop_artifact: CodeDesignArtifactRef
    context_handoff_artifact: CodeDesignArtifactRef
    stage1_bundle_artifact: CodeDesignArtifactRef
    stage1_review_result_artifact: CodeDesignArtifactRef
    stage1_bundle: ArtifactBundle
    stage1_review_result: ReviewResult
    hardware_profile: HardwareProfile
    confirmation_records: list[DeviceConfigConfirmation] = Field(min_length=1)
    source_protocol_artifact: Optional[CodeDesignArtifactRef] = None
    upstream_bundle_id: str = Field(min_length=1)
    unresolved_questions: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_stage2_input(self) -> "ManualSopToDeviceSopInputContract":
        _require_artifact_role(
            self.manual_sop_artifact,
            CodeDesignArtifactRole.MANUAL_SOP,
            "manual_sop_artifact",
        )
        _require_artifact_role(
            self.context_handoff_artifact,
            CodeDesignArtifactRole.CONTEXT_HANDOFF,
            "context_handoff_artifact",
        )
        _require_artifact_role(
            self.stage1_bundle_artifact,
            CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST,
            "stage1_bundle_artifact",
        )
        _require_artifact_role(
            self.stage1_review_result_artifact,
            CodeDesignArtifactRole.REVIEW_RESULT,
            "stage1_review_result_artifact",
        )
        if not self.stage1_bundle.frozen:
            raise ValueError("stage1_bundle must be frozen")
        if self.stage1_bundle.stage != CodeDesignStage.STAGE1_PROTOCOL_TO_MANUAL_SOP:
            raise ValueError("stage1_bundle must be a Stage 1 bundle")
        if self.stage1_bundle.workflow_id != self.workflow_id:
            raise ValueError("stage1_bundle.workflow_id must match workflow_id")
        if self.stage1_bundle.bundle_id != self.upstream_bundle_id:
            raise ValueError("stage1_bundle.bundle_id must match upstream_bundle_id")
        stage1_manual_sops = [
            artifact
            for artifact in self.stage1_bundle.artifacts
            if artifact.role == CodeDesignArtifactRole.MANUAL_SOP
        ]
        if len(stage1_manual_sops) != 1:
            raise ValueError("stage1_bundle must contain exactly one manual_sop artifact")
        bundled_manual = stage1_manual_sops[0]
        if (
            bundled_manual.sha256 != self.manual_sop_artifact.sha256
            or bundled_manual.size_bytes != self.manual_sop_artifact.size_bytes
        ):
            raise ValueError("stage1_bundle manual_sop must match manual_sop_artifact")
        if self.stage1_review_result.schema_version != "code_design.review_result.v1":
            raise ValueError("stage1_review_result must use code_design.review_result.v1")
        if self.stage1_review_result.workflow_id != self.workflow_id:
            raise ValueError("stage1_review_result.workflow_id must match workflow_id")
        if (
            not self.stage1_review_result.reviewer_run_id
            or self.stage1_review_result_artifact.producer_run_id
            != self.stage1_review_result.reviewer_run_id
        ):
            raise ValueError(
                "stage1_review_result artifact must identify its reviewer run"
            )
        if not _is_strict_sha256(self.stage1_review_result_artifact.sha256):
            raise ValueError("stage1_review_result_artifact requires a strict sha256")
        if self.stage1_review_result.decision != ReviewDecision.APPROVED:
            raise ValueError("stage1_review_result must be approved")
        if (
            self.stage1_review_result.reviewed_bundle_id != self.upstream_bundle_id
            or self.stage1_review_result.approved_bundle_id != self.upstream_bundle_id
        ):
            raise ValueError(
                "stage1_review_result must approve the exact upstream Stage 1 bundle"
            )
        if (
            not _is_strict_sha256(self.stage1_bundle_artifact.sha256)
            or self.stage1_review_result.reviewed_bundle_sha256
            != self.stage1_bundle_artifact.sha256
            or self.stage1_review_result.approved_bundle_sha256
            != self.stage1_bundle_artifact.sha256
        ):
            raise ValueError(
                "stage1_review_result must bind the exact Stage 1 bundle sha256"
            )
        if self.source_protocol_artifact is not None:
            _require_artifact_role(
                self.source_protocol_artifact,
                CodeDesignArtifactRole.SOURCE_PROTOCOL,
                "source_protocol_artifact",
            )
        return self

    def to_input_manifest(self) -> StageInputManifest:
        """Return the artifact-only manifest used to start the Stage 2 build run."""

        artifacts = [
            self.manual_sop_artifact,
            self.context_handoff_artifact,
            self.stage1_bundle_artifact,
            self.stage1_review_result_artifact,
        ]
        if self.source_protocol_artifact is not None:
            artifacts.append(self.source_protocol_artifact)

        return StageInputManifest(
            workflow_id=self.workflow_id,
            stage=CodeDesignStage.STAGE2_MANUAL_TO_DEVICE_SOP,
            run_kind=CodeDesignRunKind.BUILD,
            upstream_bundle_id=self.upstream_bundle_id,
            allowed_artifacts=artifacts,
            required_artifact_roles=[
                CodeDesignArtifactRole.MANUAL_SOP,
                CodeDesignArtifactRole.CONTEXT_HANDOFF,
                CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST,
                CodeDesignArtifactRole.REVIEW_RESULT,
            ],
            prompt_directives=[
                "Read only declared artifacts and confirmed hardware inventory.",
                "Do not infer unavailable labware from the SDK whitelist.",
                "Write device SOP, handoff, session log, rubric files, and review form.",
            ],
        )


class DeviceSopReviewPayload(CodeDesignContractModel):
    """Structured payload for the Stage 2 device_sop_review card."""

    review_type: Literal["device_sop_review"] = "device_sop_review"
    workflow_id: str = Field(min_length=1)
    bundle_id: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    device_sop_artifact: CodeDesignArtifactRef
    hardware_profile: HardwareProfile
    slot_layout: list[AlphaToolDeckItem] = Field(min_length=1)
    source_liquids: list[AlphaToolLiquidSource] = Field(default_factory=list)
    tip_summary: AlphaToolTipSummary
    validation_results: list[ValidationResult] = Field(default_factory=list)
    output_files: list[CodeDesignArtifactRef] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    requires_expert_review: bool = True

    @model_validator(mode="after")
    def validate_device_sop_review_payload(self) -> "DeviceSopReviewPayload":
        _require_artifact_role(
            self.device_sop_artifact,
            CodeDesignArtifactRole.DEVICE_SOP,
            "device_sop_artifact",
        )
        return self


class ManualSopToDeviceSopOutputContract(CodeDesignContractModel):
    """Stage 2 output contract and frozen handoff bundle source."""

    schema_version: str = "code_design.manual_sop_to_device_sop.output.v1"
    workflow_id: str = Field(min_length=1)
    revision: int = Field(default=1, ge=1)
    input_manifest_id: Optional[str] = None
    producer_run_id: Optional[str] = None
    parent_bundle_id: Optional[str] = None
    device_sop_artifact: CodeDesignArtifactRef
    context_handoff_artifact: CodeDesignArtifactRef
    session_log_artifact: CodeDesignArtifactRef
    expert_review_form_artifact: CodeDesignArtifactRef
    rubric_json_artifact: CodeDesignArtifactRef
    rubric_report_artifact: CodeDesignArtifactRef
    hardware_profile: HardwareProfile
    slot_layout: list[AlphaToolDeckItem] = Field(min_length=1)
    source_liquids: list[AlphaToolLiquidSource] = Field(default_factory=list)
    tip_summary: AlphaToolTipSummary
    validation_results: list[ValidationResult] = Field(default_factory=list)
    review_payload: DeviceSopReviewPayload
    created_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def validate_stage2_output(self) -> "ManualSopToDeviceSopOutputContract":
        role_fields = {
            "device_sop_artifact": (
                self.device_sop_artifact,
                CodeDesignArtifactRole.DEVICE_SOP,
            ),
            "context_handoff_artifact": (
                self.context_handoff_artifact,
                CodeDesignArtifactRole.CONTEXT_HANDOFF,
            ),
            "session_log_artifact": (
                self.session_log_artifact,
                CodeDesignArtifactRole.SESSION_LOG,
            ),
            "expert_review_form_artifact": (
                self.expert_review_form_artifact,
                CodeDesignArtifactRole.EXPERT_REVIEW_FORM,
            ),
            "rubric_json_artifact": (
                self.rubric_json_artifact,
                CodeDesignArtifactRole.RUBRIC_JSON,
            ),
            "rubric_report_artifact": (
                self.rubric_report_artifact,
                CodeDesignArtifactRole.RUBRIC_REPORT,
            ),
        }
        for field_name, (artifact, role) in role_fields.items():
            _require_artifact_role(artifact, role, field_name)

        seen_slots: set[int] = set()
        for item in self.slot_layout:
            overlap = seen_slots & set(item.slots)
            if overlap:
                raise ValueError(
                    f"slot_layout contains duplicate slot(s): {sorted(overlap)}"
                )
            seen_slots.update(item.slots)
        if 12 not in seen_slots:
            raise ValueError("slot_layout must include the fixed waste slot 12")

        if self.review_payload.workflow_id != self.workflow_id:
            raise ValueError("review_payload.workflow_id must match workflow_id")
        if self.review_payload.device_sop_artifact != self.device_sop_artifact:
            raise ValueError("review_payload.device_sop_artifact must match output")

        return self

    @property
    def output_artifacts(self) -> list[CodeDesignArtifactRef]:
        return [
            self.device_sop_artifact,
            self.context_handoff_artifact,
            self.session_log_artifact,
            self.expert_review_form_artifact,
            self.rubric_json_artifact,
            self.rubric_report_artifact,
        ]

    def to_artifact_bundle(self) -> ArtifactBundle:
        """Freeze Stage 2 outputs as the downstream bundle for review/Stage 3."""

        output_manifest = StageOutputManifest(
            workflow_id=self.workflow_id,
            stage=CodeDesignStage.STAGE2_MANUAL_TO_DEVICE_SOP,
            run_kind=CodeDesignRunKind.BUILD,
            produced_artifacts=self.output_artifacts,
            validation_results=self.validation_results,
            review_payload=self.review_payload.model_dump(mode="json"),
        )
        return ArtifactBundle(
            workflow_id=self.workflow_id,
            stage=CodeDesignStage.STAGE2_MANUAL_TO_DEVICE_SOP,
            kind=CodeDesignBundleKind.STAGE_OUTPUT,
            revision=self.revision,
            producer_run_id=self.producer_run_id,
            parent_bundle_id=self.parent_bundle_id,
            input_manifest_id=self.input_manifest_id,
            artifacts=self.output_artifacts,
            output_manifest=output_manifest,
            summary=self.review_payload.summary,
        )


class DeviceSopToAlphaToolInputContract(CodeDesignContractModel):
    """Strict Stage 3 input bound to an approved frozen Stage 2 bundle."""

    schema_version: Literal["code_design.device_sop_to_alphatool.input.v2"] = (
        "code_design.device_sop_to_alphatool.input.v2"
    )
    workflow_id: str = Field(min_length=1)
    stage2_bundle_id: str = Field(min_length=1)
    stage2_bundle_artifact: CodeDesignArtifactRef
    stage2_review_result_artifact: CodeDesignArtifactRef
    stage2_bundle: ArtifactBundle
    stage2_review_result: ReviewResult
    protocol_action_manifest_artifact: CodeDesignArtifactRef
    translation_trace_artifact: CodeDesignArtifactRef
    device_sop_artifact: CodeDesignArtifactRef
    context_handoff_artifact: Optional[CodeDesignArtifactRef] = None
    hardware_profile: Optional[HardwareProfile] = None
    authorized_overrides: list[AuthorizedOverride] = Field(default_factory=list)
    unresolved_translation_questions: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_stage3_input(self) -> "DeviceSopToAlphaToolInputContract":
        _require_artifact_role(
            self.stage2_bundle_artifact,
            CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST,
            "stage2_bundle_artifact",
        )
        _require_artifact_role(
            self.stage2_review_result_artifact,
            CodeDesignArtifactRole.REVIEW_RESULT,
            "stage2_review_result_artifact",
        )
        _require_artifact_role(
            self.protocol_action_manifest_artifact,
            CodeDesignArtifactRole.PROTOCOL_ACTION_MANIFEST,
            "protocol_action_manifest_artifact",
        )
        _require_artifact_role(
            self.translation_trace_artifact,
            CodeDesignArtifactRole.TRANSLATION_TRACE,
            "translation_trace_artifact",
        )
        _require_artifact_role(
            self.device_sop_artifact,
            CodeDesignArtifactRole.DEVICE_SOP,
            "device_sop_artifact",
        )
        if self.context_handoff_artifact is not None:
            _require_artifact_role(
                self.context_handoff_artifact,
                CodeDesignArtifactRole.CONTEXT_HANDOFF,
                "context_handoff_artifact",
            )

        if not _is_strict_sha256(self.stage2_bundle_artifact.sha256):
            raise ValueError("stage2_bundle_artifact requires a strict sha256")
        if self.stage2_bundle_artifact.size_bytes is None:
            raise ValueError("stage2_bundle_artifact requires size_bytes")
        if not _is_strict_sha256(self.stage2_review_result_artifact.sha256):
            raise ValueError("stage2_review_result_artifact requires a strict sha256")
        if self.stage2_review_result_artifact.size_bytes is None:
            raise ValueError("stage2_review_result_artifact requires size_bytes")

        bundle = self.stage2_bundle
        if bundle.schema_version != "code_design.artifact_bundle.v1":
            raise ValueError("stage2_bundle must use code_design.artifact_bundle.v1")
        if bundle.workflow_id != self.workflow_id:
            raise ValueError("stage2_bundle.workflow_id must match workflow_id")
        if bundle.stage != CodeDesignStage.STAGE2_MANUAL_TO_DEVICE_SOP:
            raise ValueError("stage2_bundle must be a Stage 2 bundle")
        if bundle.kind != CodeDesignBundleKind.STAGE_OUTPUT or not bundle.frozen:
            raise ValueError("stage2_bundle must be a frozen stage_output")
        if bundle.bundle_id != self.stage2_bundle_id:
            raise ValueError("stage2_bundle.bundle_id must match stage2_bundle_id")

        required = {
            CodeDesignArtifactRole.PROTOCOL_ACTION_MANIFEST: (
                self.protocol_action_manifest_artifact
            ),
            CodeDesignArtifactRole.TRANSLATION_TRACE: self.translation_trace_artifact,
            CodeDesignArtifactRole.DEVICE_SOP: self.device_sop_artifact,
        }
        for role, supplied in required.items():
            if not _is_strict_sha256(supplied.sha256) or supplied.size_bytes is None:
                raise ValueError(f"{role.value} artifact requires sha256 and size_bytes")
            bundled = [artifact for artifact in bundle.artifacts if artifact.role == role]
            if len(bundled) != 1:
                raise ValueError(
                    f"stage2_bundle must contain exactly one {role.value} artifact"
                )
            frozen = bundled[0]
            if (
                frozen.path != supplied.path
                or frozen.sha256 != supplied.sha256
                or frozen.size_bytes != supplied.size_bytes
            ):
                raise ValueError(
                    f"stage2_bundle {role.value} artifact must match the supplied artifact"
                )

        output_manifest = bundle.output_manifest
        if output_manifest is None:
            raise ValueError("stage2_bundle requires its frozen output_manifest")
        if not output_manifest.validation_results:
            raise ValueError("stage2_bundle requires Stage 2 validation results")
        if any(
            result.status != CodeDesignCheckStatus.PASS
            for result in output_manifest.validation_results
        ):
            raise ValueError("stage2_bundle requires passing Stage 2 validation")
        for role, supplied in required.items():
            produced = [
                artifact
                for artifact in output_manifest.produced_artifacts
                if artifact.role == role
            ]
            if len(produced) != 1 or (
                produced[0].path != supplied.path
                or produced[0].sha256 != supplied.sha256
                or produced[0].size_bytes != supplied.size_bytes
            ):
                raise ValueError(
                    f"stage2 output_manifest must bind the exact {role.value} artifact"
                )

        review = self.stage2_review_result
        if review.schema_version != "code_design.review_result.v1":
            raise ValueError(
                "stage2_review_result must use code_design.review_result.v1"
            )
        if review.workflow_id != self.workflow_id:
            raise ValueError("stage2_review_result.workflow_id must match workflow_id")
        if review.decision != ReviewDecision.APPROVED:
            raise ValueError("stage2_review_result must be approved")
        if not review.reviewer_run_id:
            raise ValueError("stage2_review_result requires reviewer_run_id")
        if (
            review.reviewed_bundle_id != bundle.bundle_id
            or review.approved_bundle_id != bundle.bundle_id
        ):
            raise ValueError(
                "stage2_review_result must approve the exact frozen Stage 2 bundle"
            )
        if (
            review.reviewed_bundle_sha256 != self.stage2_bundle_artifact.sha256
            or review.approved_bundle_sha256 != self.stage2_bundle_artifact.sha256
        ):
            raise ValueError(
                "stage2_review_result must bind the exact Stage 2 bundle sha256"
            )
        if self.stage2_review_result_artifact.producer_run_id != review.reviewer_run_id:
            raise ValueError(
                "stage2 ReviewResult artifact must identify its reviewer run"
            )
        for override in self.authorized_overrides:
            if not override.preserves_liquid_handling:
                raise ValueError("Stage 3 overrides must preserve liquid handling")
        return self

    def to_input_manifest(self) -> StageInputManifest:
        """Return the artifact-only manifest used to start the Stage 3 build run."""

        artifacts = [
            self.stage2_bundle_artifact,
            self.stage2_review_result_artifact,
            self.protocol_action_manifest_artifact,
            self.translation_trace_artifact,
            self.device_sop_artifact,
        ]
        if self.context_handoff_artifact is not None:
            artifacts.append(self.context_handoff_artifact)

        return StageInputManifest(
            workflow_id=self.workflow_id,
            stage=CodeDesignStage.STAGE3_DEVICE_SOP_TO_SCRIPT,
            run_kind=CodeDesignRunKind.BUILD,
            upstream_bundle_id=self.stage2_bundle_id,
            allowed_artifacts=artifacts,
            required_artifact_roles=[
                CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST,
                CodeDesignArtifactRole.REVIEW_RESULT,
                CodeDesignArtifactRole.PROTOCOL_ACTION_MANIFEST,
                CodeDesignArtifactRole.TRANSLATION_TRACE,
                CodeDesignArtifactRole.DEVICE_SOP,
            ],
            prompt_directives=[
                "Read only the frozen Stage 2 bundle, its API-verified approved ReviewResult, and the exact declared artifacts.",
                "Reject any workflow, stage, bundle id, path, size, or SHA-256 mismatch before translation.",
                "Translate the approved device SOP faithfully into mgi_alphatool code.",
                "Do not change source wells, destination wells, volumes, temperatures, timing, tip boundaries, or channel modes.",
                "Only apply explicit authorized_overrides that preserve liquid handling.",
                "Write Python script, output_protocol.json, build report, L4 rubric, handoff, session log, and review payload.",
            ],
        )


class AlphaToolScriptMetadata(CodeDesignContractModel):
    """Metadata for the generated MGI AlphaTool Python script artifact."""

    script_version: str = Field(pattern=r"^v\d{3}$")
    protocol_name: str = Field(min_length=1)
    sdk_package: str = "mgi_alphatool"
    sdk_version: Optional[str] = None
    entrypoint: str = "mgi.init"
    pick_up_tip_order: Literal["bottom_to_top"] = "bottom_to_top"
    generated_from_bundle_id: str = Field(min_length=1)
    authorized_overrides: list[AuthorizedOverride] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_script_metadata(self) -> "AlphaToolScriptMetadata":
        for override in self.authorized_overrides:
            if not override.preserves_liquid_handling:
                raise ValueError("authorized_overrides must preserve liquid handling")
        return self


class AlphaToolOutputProtocolMetadata(CodeDesignContractModel):
    """Metadata for the generated output_protocol.json artifact."""

    export_command: list[str] = Field(min_length=1)
    export_exit_code: int
    json_valid: bool
    command_count: Optional[int] = Field(default=None, ge=0)
    generated_from_script_path: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_output_protocol_metadata(self) -> "AlphaToolOutputProtocolMetadata":
        if self.export_exit_code == 0 and not self.json_valid:
            raise ValueError("successful export requires json_valid=true")
        return self


class AlphaToolBuildReport(CodeDesignContractModel):
    """Structured Stage 3 build report for static code-design validation."""

    build_report_id: str = Field(default_factory=lambda: _new_id("build_report"))
    workflow_id: str = Field(min_length=1)
    status: CodeDesignCheckStatus
    script_metadata: AlphaToolScriptMetadata
    output_protocol_metadata: AlphaToolOutputProtocolMetadata
    validation_results: list[ValidationResult] = Field(min_length=1)
    preflight_result: Optional[PreflightResult] = None
    authorized_overrides: list[AuthorizedOverride] = Field(default_factory=list)
    summary: Optional[str] = None
    created_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def validate_build_report(self) -> "AlphaToolBuildReport":
        if self.script_metadata.generated_from_bundle_id == "":
            raise ValueError("script_metadata.generated_from_bundle_id is required")
        for override in self.authorized_overrides:
            if not override.preserves_liquid_handling:
                raise ValueError("authorized_overrides must preserve liquid handling")
        if self.preflight_result is not None:
            if self.preflight_result.workflow_id != self.workflow_id:
                raise ValueError("preflight_result.workflow_id must match workflow_id")
            if (
                self.preflight_result.stage
                != CodeDesignStage.STAGE3_DEVICE_SOP_TO_SCRIPT
            ):
                raise ValueError("preflight_result.stage must be stage3")

        if self.status == CodeDesignCheckStatus.PASS:
            required = {
                "python_direct_run",
                "mgi_alphatool_export",
                "json_load",
                "validate_step3",
                "static_preflight",
            }
            seen = {result.name for result in self.validation_results}
            missing = sorted(required - seen)
            if missing:
                raise ValueError(
                    "passing build report missing validation results: "
                    + ", ".join(missing)
                )
            failed = [
                result.name
                for result in self.validation_results
                if result.name in required and result.status != CodeDesignCheckStatus.PASS
            ]
            if failed:
                raise ValueError(
                    "passing build report contains failed validation results: "
                    + ", ".join(failed)
                )
            if self.preflight_result is None or not self.preflight_result.passed:
                raise ValueError("passing build report requires passing preflight_result")
        return self


class ProtocolDesign(CodeDesignContractModel):
    """Stage 1 design summary derived from the source protocol."""

    protocol_design_id: str = Field(default_factory=lambda: _new_id("protocol_design"))
    workflow_id: str = Field(min_length=1)
    protocol_name: str = Field(min_length=1)
    sample_count: Optional[int] = Field(default=None, ge=1)
    source_protocol: CodeDesignArtifactRef
    experiment_context: Optional[CodeDesignArtifactRef] = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    barcode_strategy: Optional[str] = None
    created_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def validate_protocol_artifact_roles(self) -> "ProtocolDesign":
        if self.source_protocol.role != CodeDesignArtifactRole.SOURCE_PROTOCOL:
            raise ValueError("source_protocol must have role=source_protocol")
        if (
            self.experiment_context is not None
            and self.experiment_context.role
            != CodeDesignArtifactRole.EXPERIMENT_CONTEXT
        ):
            raise ValueError("experiment_context must have role=experiment_context")
        return self


class AutomationBuild(CodeDesignContractModel):
    """Stage 3 build summary for script/json artifacts and static validation."""

    automation_build_id: str = Field(default_factory=lambda: _new_id("automation_build"))
    workflow_id: str = Field(min_length=1)
    artifact_bundle_id: str = Field(min_length=1)
    script_artifact: CodeDesignArtifactRef
    output_protocol_artifact: CodeDesignArtifactRef
    build_report_artifact: Optional[CodeDesignArtifactRef] = None
    preflight_result: Optional[PreflightResult] = None
    authorized_overrides: list[AuthorizedOverride] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def validate_build_artifact_roles(self) -> "AutomationBuild":
        if self.script_artifact.role != CodeDesignArtifactRole.ALPHATOOL_SCRIPT:
            raise ValueError("script_artifact must have role=alphatool_script")
        if (
            self.output_protocol_artifact.role
            != CodeDesignArtifactRole.OUTPUT_PROTOCOL_JSON
        ):
            raise ValueError(
                "output_protocol_artifact must have role=output_protocol_json"
            )
        if (
            self.build_report_artifact is not None
            and self.build_report_artifact.role != CodeDesignArtifactRole.BUILD_REPORT
        ):
            raise ValueError("build_report_artifact must have role=build_report")
        if self.preflight_result is not None:
            if self.preflight_result.workflow_id != self.workflow_id:
                raise ValueError("preflight_result.workflow_id must match workflow_id")
            if (
                self.preflight_result.stage
                != CodeDesignStage.STAGE3_DEVICE_SOP_TO_SCRIPT
            ):
                raise ValueError("preflight_result.stage must be stage3")
        return self


class AutomationBuildReviewPayload(CodeDesignContractModel):
    """Structured payload for the Stage 3 automation_build_review card."""

    review_type: Literal["automation_build_review"] = "automation_build_review"
    workflow_id: str = Field(min_length=1)
    bundle_id: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    automation_build: AutomationBuild
    build_report: AlphaToolBuildReport
    preflight_result: Optional[PreflightResult] = None
    validation_results: list[ValidationResult] = Field(default_factory=list)
    output_files: list[CodeDesignArtifactRef] = Field(default_factory=list)
    script_preview: Optional[str] = None
    open_questions: list[str] = Field(default_factory=list)
    requires_expert_review: bool = True

    @model_validator(mode="after")
    def validate_automation_build_review_payload(
        self,
    ) -> "AutomationBuildReviewPayload":
        if self.automation_build.workflow_id != self.workflow_id:
            raise ValueError("automation_build.workflow_id must match workflow_id")
        if self.build_report.workflow_id != self.workflow_id:
            raise ValueError("build_report.workflow_id must match workflow_id")
        if self.automation_build.artifact_bundle_id != self.bundle_id:
            raise ValueError("automation_build.artifact_bundle_id must match bundle_id")
        if self.automation_build.script_artifact not in self.output_files:
            raise ValueError("output_files must include the script artifact")
        if self.automation_build.output_protocol_artifact not in self.output_files:
            raise ValueError("output_files must include output_protocol.json artifact")
        preflight = (
            self.preflight_result
            or self.build_report.preflight_result
            or self.automation_build.preflight_result
        )
        if preflight is not None:
            if preflight.workflow_id != self.workflow_id:
                raise ValueError("preflight_result.workflow_id must match workflow_id")
            if self.preflight_result is not None and self.build_report.preflight_result is not None:
                if (
                    self.preflight_result.preflight_id
                    != self.build_report.preflight_result.preflight_id
                ):
                    raise ValueError("preflight_result must match build_report")
            if (
                self.automation_build.preflight_result is not None
                and self.automation_build.preflight_result.preflight_id
                != preflight.preflight_id
            ):
                raise ValueError("automation_build.preflight_result must match payload")
            if preflight.report_artifact and preflight.report_artifact not in self.output_files:
                raise ValueError("output_files must include preflight report artifact")
        return self


class DeviceSopToAlphaToolOutputContract(CodeDesignContractModel):
    """Stage 3 output contract and frozen automation build bundle source."""

    schema_version: str = "code_design.device_sop_to_alphatool.output.v1"
    workflow_id: str = Field(min_length=1)
    revision: int = Field(default=1, ge=1)
    input_manifest_id: Optional[str] = None
    producer_run_id: Optional[str] = None
    parent_bundle_id: str = Field(min_length=1)
    script_artifact: CodeDesignArtifactRef
    output_protocol_artifact: CodeDesignArtifactRef
    build_report_artifact: CodeDesignArtifactRef
    preflight_report_artifact: CodeDesignArtifactRef
    context_handoff_artifact: CodeDesignArtifactRef
    session_log_artifact: CodeDesignArtifactRef
    expert_review_form_artifact: CodeDesignArtifactRef
    rubric_json_artifact: CodeDesignArtifactRef
    rubric_report_artifact: CodeDesignArtifactRef
    review_payload_artifact: CodeDesignArtifactRef
    automation_build: AutomationBuild
    build_report: AlphaToolBuildReport
    validation_results: list[ValidationResult] = Field(default_factory=list)
    review_payload: AutomationBuildReviewPayload
    created_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def validate_stage3_output(self) -> "DeviceSopToAlphaToolOutputContract":
        role_fields = {
            "script_artifact": (
                self.script_artifact,
                CodeDesignArtifactRole.ALPHATOOL_SCRIPT,
            ),
            "output_protocol_artifact": (
                self.output_protocol_artifact,
                CodeDesignArtifactRole.OUTPUT_PROTOCOL_JSON,
            ),
            "build_report_artifact": (
                self.build_report_artifact,
                CodeDesignArtifactRole.BUILD_REPORT,
            ),
            "preflight_report_artifact": (
                self.preflight_report_artifact,
                CodeDesignArtifactRole.PREFLIGHT_REPORT,
            ),
            "context_handoff_artifact": (
                self.context_handoff_artifact,
                CodeDesignArtifactRole.CONTEXT_HANDOFF,
            ),
            "session_log_artifact": (
                self.session_log_artifact,
                CodeDesignArtifactRole.SESSION_LOG,
            ),
            "expert_review_form_artifact": (
                self.expert_review_form_artifact,
                CodeDesignArtifactRole.EXPERT_REVIEW_FORM,
            ),
            "rubric_json_artifact": (
                self.rubric_json_artifact,
                CodeDesignArtifactRole.RUBRIC_JSON,
            ),
            "rubric_report_artifact": (
                self.rubric_report_artifact,
                CodeDesignArtifactRole.RUBRIC_REPORT,
            ),
            "review_payload_artifact": (
                self.review_payload_artifact,
                CodeDesignArtifactRole.REVIEW_PAYLOAD,
            ),
        }
        for field_name, (artifact, role) in role_fields.items():
            _require_artifact_role(artifact, role, field_name)

        if self.automation_build.workflow_id != self.workflow_id:
            raise ValueError("automation_build.workflow_id must match workflow_id")
        if self.automation_build.artifact_bundle_id != self.review_payload.bundle_id:
            raise ValueError(
                "automation_build.artifact_bundle_id must match review bundle_id"
            )
        if self.automation_build.script_artifact != self.script_artifact:
            raise ValueError("automation_build.script_artifact must match output")
        if (
            self.automation_build.output_protocol_artifact
            != self.output_protocol_artifact
        ):
            raise ValueError(
                "automation_build.output_protocol_artifact must match output"
            )
        if self.automation_build.build_report_artifact != self.build_report_artifact:
            raise ValueError("automation_build.build_report_artifact must match output")
        if self.automation_build.preflight_result is None:
            raise ValueError("automation_build.preflight_result is required")
        if self.build_report.preflight_result is None:
            raise ValueError("build_report.preflight_result is required")
        if self.review_payload.preflight_result is None:
            raise ValueError("review_payload.preflight_result is required")
        if (
            self.automation_build.preflight_result.preflight_id
            != self.build_report.preflight_result.preflight_id
        ):
            raise ValueError("automation_build.preflight_result must match build_report")
        if (
            self.review_payload.preflight_result.preflight_id
            != self.build_report.preflight_result.preflight_id
        ):
            raise ValueError("review_payload.preflight_result must match build_report")
        if (
            self.build_report.preflight_result.report_artifact
            != self.preflight_report_artifact
        ):
            raise ValueError("build_report.preflight_result must match output")
        if self.build_report.workflow_id != self.workflow_id:
            raise ValueError("build_report.workflow_id must match workflow_id")
        if self.review_payload.workflow_id != self.workflow_id:
            raise ValueError("review_payload.workflow_id must match workflow_id")
        return self

    @property
    def output_artifacts(self) -> list[CodeDesignArtifactRef]:
        return [
            self.script_artifact,
            self.output_protocol_artifact,
            self.build_report_artifact,
            self.preflight_report_artifact,
            self.context_handoff_artifact,
            self.session_log_artifact,
            self.expert_review_form_artifact,
            self.rubric_json_artifact,
            self.rubric_report_artifact,
            self.review_payload_artifact,
        ]

    def to_artifact_bundle(self) -> ArtifactBundle:
        """Freeze Stage 3 code/json outputs as the automation build bundle."""

        output_manifest = StageOutputManifest(
            workflow_id=self.workflow_id,
            stage=CodeDesignStage.STAGE3_DEVICE_SOP_TO_SCRIPT,
            run_kind=CodeDesignRunKind.BUILD,
            produced_artifacts=self.output_artifacts,
            validation_results=self.validation_results,
            review_payload=self.review_payload.model_dump(mode="json"),
        )
        return ArtifactBundle(
            workflow_id=self.workflow_id,
            stage=CodeDesignStage.STAGE3_DEVICE_SOP_TO_SCRIPT,
            kind=CodeDesignBundleKind.STAGE_OUTPUT,
            revision=self.revision,
            producer_run_id=self.producer_run_id,
            parent_bundle_id=self.parent_bundle_id,
            input_manifest_id=self.input_manifest_id,
            artifacts=self.output_artifacts,
            output_manifest=output_manifest,
            summary=self.review_payload.summary,
        )


class StageRunBase(CodeDesignContractModel):
    """Common envelope for build, review, repair, and preflight runs."""

    run_id: Optional[str] = None
    workflow_id: str = Field(min_length=1)
    stage: CodeDesignStage
    run_kind: CodeDesignRunKind
    parent_run_id: Optional[str] = None
    input_manifest: StageInputManifest
    output_bundle: Optional[ArtifactBundle] = None
    status: Optional[str] = None
    created_at: datetime = Field(default_factory=_utc_now)

    @model_validator(mode="after")
    def validate_manifest_matches_run(self) -> "StageRunBase":
        if self.input_manifest.workflow_id != self.workflow_id:
            raise ValueError("input_manifest.workflow_id must match run.workflow_id")
        if self.input_manifest.stage != self.stage:
            raise ValueError("input_manifest.stage must match run.stage")
        if self.input_manifest.run_kind != self.run_kind:
            raise ValueError("input_manifest.run_kind must match run.run_kind")
        if self.output_bundle and self.output_bundle.workflow_id != self.workflow_id:
            raise ValueError("output_bundle.workflow_id must match run.workflow_id")
        return self


class StageBuildRun(StageRunBase):
    """Isolated builder context for one v9 stage."""

    run_kind: CodeDesignRunKind = CodeDesignRunKind.BUILD

    @model_validator(mode="after")
    def validate_build_kind(self) -> "StageBuildRun":
        if self.run_kind != CodeDesignRunKind.BUILD:
            raise ValueError("StageBuildRun requires run_kind=build")
        return self


class StageReviewRun(StageRunBase):
    """Isolated reviewer context for one frozen artifact bundle."""

    run_kind: CodeDesignRunKind = CodeDesignRunKind.REVIEW
    reviewed_bundle_id: str = Field(min_length=1)
    review_result: Optional[ReviewResult] = None

    @model_validator(mode="after")
    def validate_review_kind(self) -> "StageReviewRun":
        if self.run_kind != CodeDesignRunKind.REVIEW:
            raise ValueError("StageReviewRun requires run_kind=review")
        bundle_artifacts = [
            artifact
            for artifact in self.input_manifest.allowed_artifacts
            if artifact.role == CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST
        ]
        if len(bundle_artifacts) != 1:
            raise ValueError(
                "StageReviewRun requires exactly one stage_bundle_manifest input"
            )
        bundle_artifact = bundle_artifacts[0]
        if self.input_manifest.upstream_bundle_id != self.reviewed_bundle_id:
            raise ValueError(
                "input_manifest.upstream_bundle_id must match reviewed_bundle_id"
            )
        if not _is_strict_sha256(bundle_artifact.sha256):
            raise ValueError("StageReviewRun bundle input requires a strict sha256")
        if bundle_artifact.size_bytes is None:
            raise ValueError("StageReviewRun bundle input requires size_bytes")
        if (
            CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST
            not in self.input_manifest.required_artifact_roles
        ):
            raise ValueError("StageReviewRun bundle input must be required")
        bundle_metadata = bundle_artifact.metadata
        if bundle_metadata.get("bundle_id") != self.reviewed_bundle_id:
            raise ValueError(
                "StageReviewRun bundle artifact must match reviewed_bundle_id"
            )
        if (
            bundle_metadata.get("schema_version")
            != "code_design.artifact_bundle.v1"
            or bundle_metadata.get("workflow_id") != self.workflow_id
            or bundle_metadata.get("stage") != self.stage.value
            or bundle_metadata.get("kind") != CodeDesignBundleKind.STAGE_OUTPUT.value
            or bundle_metadata.get("frozen") is not True
        ):
            raise ValueError(
                "StageReviewRun bundle artifact metadata must identify the exact "
                "frozen stage_output bundle"
            )
        if (
            self.review_result
            and self.review_result.reviewed_bundle_id != self.reviewed_bundle_id
        ):
            raise ValueError("review_result.reviewed_bundle_id must match reviewed_bundle_id")
        if (
            self.review_result
            and self.review_result.reviewed_bundle_sha256 != bundle_artifact.sha256
        ):
            raise ValueError(
                "review_result.reviewed_bundle_sha256 must match the reviewed bundle input"
            )
        return self


class StageRepairRun(StageRunBase):
    """Isolated repair context driven only by review findings and artifacts."""

    run_kind: CodeDesignRunKind = CodeDesignRunKind.REPAIR
    target_bundle_id: str = Field(min_length=1)
    source_review_result: ReviewResult

    @model_validator(mode="after")
    def validate_repair_kind(self) -> "StageRepairRun":
        if self.run_kind != CodeDesignRunKind.REPAIR:
            raise ValueError("StageRepairRun requires run_kind=repair")
        if self.source_review_result.reviewed_bundle_id != self.target_bundle_id:
            raise ValueError(
                "source_review_result.reviewed_bundle_id must match target_bundle_id"
            )
        if self.source_review_result.decision == ReviewDecision.APPROVED:
            raise ValueError("approved review cannot start a repair run")
        return self


class RunCodeDesignMetadata(CodeDesignContractModel):
    """Code-design workflow linkage persisted on a `Run` row and queue payload."""

    workflow_id: str = Field(min_length=1)
    stage: CodeDesignStage
    run_kind: CodeDesignRunKind
    parent_run_id: Optional[UUID] = None
    input_manifest: Optional[StageInputManifest] = None
    output_bundle: Optional[ArtifactBundle] = None

    @model_validator(mode="after")
    def validate_nested_contracts_match_run(self) -> "RunCodeDesignMetadata":
        if self.input_manifest is not None:
            if self.input_manifest.workflow_id != self.workflow_id:
                raise ValueError("input_manifest.workflow_id must match workflow_id")
            if self.input_manifest.stage != self.stage:
                raise ValueError("input_manifest.stage must match stage")
            if self.input_manifest.run_kind != self.run_kind:
                raise ValueError("input_manifest.run_kind must match run_kind")

        if self.output_bundle is not None:
            if self.output_bundle.workflow_id != self.workflow_id:
                raise ValueError("output_bundle.workflow_id must match workflow_id")
            if self.output_bundle.stage != self.stage:
                raise ValueError("output_bundle.stage must match stage")

        return self


__all__ = [
    "ALPHATOOL_ADAPTER_NAMES",
    "ALPHATOOL_DEFERRED_RUNTIME_OPERATIONS",
    "ALPHATOOL_LABWARE_NAMES",
    "ALPHATOOL_MODULE_NAMES",
    "ALPHATOOL_PIPETTE_NAMES",
    "ALPHATOOL_TIPRACK_NAMES",
    "AlphaToolBuildReport",
    "AlphaToolDeckItem",
    "AlphaToolLiquidSource",
    "AlphaToolMdkCommandContract",
    "AlphaToolMdkInterfaceContract",
    "AlphaToolMdkResourceContract",
    "AlphaToolOutputProtocolMetadata",
    "AlphaToolScriptMetadata",
    "AlphaToolTipSummary",
    "AlphaToolTipUsageLine",
    "ArtifactBundle",
    "AuthorizedOverride",
    "AutomationBuildReviewPayload",
    "AutomationBuild",
    "CodeDesignArtifactRef",
    "CodeDesignRepairInputContract",
    "CodeDesignReviewInputContract",
    "code_design_review_artifact_paths",
    "DeviceConfigConfirmation",
    "DeviceSopReviewPayload",
    "DeviceSopToAlphaToolInputContract",
    "DeviceSopToAlphaToolOutputContract",
    "HardwareInventoryItem",
    "HardwareProfile",
    "ManualSopCorrectionReview",
    "ManualSopReviewPayload",
    "ManualSopToDeviceSopInputContract",
    "ManualSopToDeviceSopOutputContract",
    "PreflightResult",
    "ProtocolParameterCorrection",
    "ProtocolParameterDesign",
    "ProtocolParameterIdentity",
    "ProtocolParameterIssue",
    "ProtocolParameterManifest",
    "ProtocolParameterProvenance",
    "ProtocolParameterVector",
    "ProtocolToManualSopInputContract",
    "ProtocolToManualSopOutputContract",
    "ProtocolDesign",
    "ReviewFinding",
    "ReviewResult",
    "RunCodeDesignMetadata",
    "sanitize_code_design_storage_component",
    "StageBuildRun",
    "StageHandoff",
    "StageInputManifest",
    "StageOutputManifest",
    "StageRepairRun",
    "StageReviewRun",
    "ValidationFinding",
    "ValidationResult",
]
