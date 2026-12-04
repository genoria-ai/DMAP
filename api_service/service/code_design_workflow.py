"""Internal orchestration helpers for v9 artifact-first code-design runs."""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

from contracts.code_design import (
    ArtifactBundle,
    AuthorizedOverride,
    CodeDesignArtifactRef,
    CodeDesignRepairInputContract,
    CodeDesignReviewInputContract,
    ReviewResult,
    RunCodeDesignMetadata,
    StageBuildRun,
    StageInputManifest,
    StageRepairRun,
    StageReviewRun,
)
from contracts.lab_automation import is_sha256
from contracts.enums import (
    CodeDesignArtifactRole,
    CodeDesignContextPolicy,
    CodeDesignRunKind,
    CodeDesignStage,
)
from infra.config import settings
from infra.lab_automation_capability import (
    load_code_design_stage_contract,
)

from api_service.service.run_orchestrator import RunOrchestrator, run_orchestrator
from api_service.service.run import RunService


def _assert_stage_build_enabled(stage: CodeDesignStage) -> None:
    """Fail closed at the enqueue boundary for unreleased automation stages."""

    stage_contract = load_code_design_stage_contract(stage)
    for gate in stage_contract["capability_gates"]:
        if not bool(getattr(settings, gate["setting"], False)):
            raise ValueError(gate["message"])


def _stage_capability_gates_enabled(stage_contract: dict[str, Any]) -> bool:
    return all(
        bool(getattr(settings, gate["setting"], False))
        for gate in stage_contract["capability_gates"]
    )


def _assert_strict_automation_artifacts(
    stage: CodeDesignStage,
    artifacts: list[CodeDesignArtifactRef],
    *,
    workflow_id: str | None = None,
    upstream_bundle_id: str | None = None,
) -> None:
    """Reject legacy/unbound inputs after a Stage 2 or 3 gate is enabled."""

    stage_contract = load_code_design_stage_contract(stage)
    strict_contract = stage_contract["strict_input"]
    if strict_contract is None:
        return
    if not workflow_id:
        raise ValueError(f"strict {stage.value} requires a workflow_id")
    required_roles = strict_contract["required_artifact_roles"]
    by_role: dict[CodeDesignArtifactRole, list[CodeDesignArtifactRef]] = {}
    for artifact in artifacts:
        by_role.setdefault(artifact.role, []).append(artifact)
    for role in required_roles:
        matches = by_role.get(role, [])
        if len(matches) != 1:
            raise ValueError(
                f"strict {stage.value} requires exactly one artifact role={role.value}"
            )
    for role in required_roles:
        artifact = by_role[role][0]
        if not is_sha256(artifact.sha256):
            raise ValueError(f"artifact role={role.value} requires a strict sha256")
        if artifact.metadata.get("workflow_type") != stage_contract["workflow_type"]:
            raise ValueError(
                f"artifact role={role.value} requires "
                f"workflow_type={stage_contract['workflow_type']}"
            )
        if (
            strict_contract["require_workflow_identity_for_all"] is True
            and artifact.metadata.get("workflow_id") != workflow_id
        ):
            raise ValueError(
                f"strict {stage.value} artifact role={role.value} workflow_id mismatch"
            )
    required_role_set = set(required_roles)
    unexpected_roles = sorted(
        {artifact.role for artifact in artifacts} - required_role_set,
        key=lambda role: role.value,
    )
    if unexpected_roles:
        raise ValueError(
            f"strict {stage.value} forbids undeclared artifact roles: "
            + ", ".join(role.value for role in unexpected_roles)
        )
    for constraint in strict_contract["metadata_constraints"]:
        artifact = by_role[constraint["role"]][0]
        for field, expected in constraint["equals"].items():
            if artifact.metadata.get(field) != expected:
                raise ValueError(
                    f"strict {stage.value} artifact role={artifact.role.value} "
                    f"metadata mismatch: {field}"
                )
        for field in constraint["non_empty"]:
            if not artifact.metadata.get(field):
                raise ValueError(
                    f"strict {stage.value} artifact role={artifact.role.value} "
                    f"requires metadata field={field}"
                )

    upstream_contract = strict_contract["upstream_bundle"]
    upstream_bundle = by_role[upstream_contract["role"]][0]
    bundle_id = str(
        upstream_bundle.metadata.get(upstream_contract["id_field"]) or ""
    )
    if not bundle_id or upstream_bundle_id != bundle_id:
        raise ValueError(
            f"strict {stage.value} upstream_bundle_id must match the reviewed bundle"
        )

    approval = strict_contract["approval_receipt"]
    receipt = by_role[approval["role"]][0]
    receipt_metadata = receipt.metadata
    if (
        receipt_metadata.get(approval["decision_field"])
        != approval["approved_value"]
    ):
        raise ValueError(f"strict {stage.value} requires an approved review result")
    for field in approval["bundle_id_fields"]:
        if receipt_metadata.get(field) != bundle_id:
            raise ValueError(
                f"strict {stage.value} review result does not approve the exact bundle"
            )
    for field in approval["bundle_sha256_fields"]:
        if receipt_metadata.get(field) != upstream_bundle.sha256:
            raise ValueError(
                f"strict {stage.value} review result does not bind the bundle hash"
            )
    if approval["require_producer_run_id_match_at_artifact_gate"]:
        reviewer_run_id = str(
            receipt_metadata.get(approval["reviewer_run_id_field"]) or ""
        )
        if not reviewer_run_id or receipt.producer_run_id != reviewer_run_id:
            raise ValueError(
                f"strict {stage.value} ReviewResult must identify its reviewer run"
            )

    for binding in strict_contract["hash_bindings"]:
        target = by_role[binding["target_role"]][0]
        source = by_role[binding["source_role"]][0]
        if target.metadata.get(binding["target_metadata_field"]) != source.sha256:
            message = binding.get("error_message") or (
                f"strict {stage.value} hash binding mismatch: "
                f"{binding['target_metadata_field']}"
            )
            raise ValueError(message)


def _context_artifacts_for_isolated_review(
    artifacts: list[CodeDesignArtifactRef],
) -> list[CodeDesignArtifactRef]:
    """Return bundle artifacts safe to pass into review/repair prompt context."""

    return [
        artifact
        for artifact in artifacts
        if artifact.role != CodeDesignArtifactRole.SESSION_LOG
    ]


def _assert_reviewer_input_bundle_provenance(
    *,
    reviewer_run: Any,
    artifacts: list[CodeDesignArtifactRef],
    workflow_id: str,
    upstream_bundle_id: str | None,
    reviewed_stage: CodeDesignStage,
    consumer_label: str,
    reviewed_label: str,
) -> CodeDesignArtifactRef:
    """Return the exact bundle proven to have been visible to the reviewer."""

    bundles = [
        artifact
        for artifact in artifacts
        if artifact.role == CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST
    ]
    if len(bundles) != 1:
        raise ValueError(
            f"{consumer_label} requires exactly one {reviewed_label} bundle"
        )
    bundle = bundles[0]
    try:
        input_manifest = StageInputManifest.model_validate(
            reviewer_run.code_design_input_manifest
        )
    except Exception as exc:
        raise ValueError(
            f"{consumer_label} reviewer run has no valid persisted input manifest"
        ) from exc
    if (
        input_manifest.workflow_id != workflow_id
        or input_manifest.stage != reviewed_stage
        or input_manifest.run_kind != CodeDesignRunKind.REVIEW
        or input_manifest.context_policy != CodeDesignContextPolicy.ARTIFACT_ONLY
        or input_manifest.upstream_bundle_id != upstream_bundle_id
    ):
        raise ValueError(
            f"{consumer_label} reviewer run did not review the upstream bundle"
        )
    reviewed_bundle_inputs = [
        artifact
        for artifact in input_manifest.allowed_artifacts
        if artifact.role == CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST
    ]
    if len(reviewed_bundle_inputs) != 1:
        raise ValueError(
            f"{consumer_label} reviewer input must contain exactly one "
            f"{reviewed_label} bundle reference"
        )
    reviewed_bundle_input = reviewed_bundle_inputs[0]
    if (
        CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST
        not in input_manifest.required_artifact_roles
        or reviewed_bundle_input.required is not True
    ):
        raise ValueError(
            f"{consumer_label} reviewer input bundle reference must be required"
        )
    if (
        reviewed_bundle_input.stage != reviewed_stage
        or reviewed_bundle_input.size_bytes is None
    ):
        raise ValueError(
            f"{consumer_label} reviewer input bundle reference is incomplete"
        )
    if reviewed_bundle_input != bundle:
        raise ValueError(
            f"{consumer_label} reviewer input did not bind the exact "
            f"{reviewed_label} bundle artifact"
        )
    return bundle


async def _assert_persisted_review_run_provenance(
    db: Any,
    *,
    stage: CodeDesignStage,
    artifacts: list[CodeDesignArtifactRef],
    workflow_id: str,
    upstream_bundle_id: str | None,
    session_id: UUID,
    user_id: UUID,
) -> None:
    """Prove the Skill-declared upstream approval from canonical DB state."""

    stage_contract = load_code_design_stage_contract(stage)
    strict_contract = stage_contract["strict_input"]
    if strict_contract is None:
        return
    persisted_contract = strict_contract["persisted_review"]
    approval_contract = strict_contract["approval_receipt"]
    reviewed_stage = persisted_contract["reviewed_stage"]
    receipt_role = approval_contract["role"]
    consumer_label = str(persisted_contract["consumer_label"])
    reviewed_stage_label = str(persisted_contract["reviewed_stage_label"])
    review_artifacts = [
        artifact for artifact in artifacts if artifact.role == receipt_role
    ]
    if len(review_artifacts) != 1:  # already rejected by the synchronous gate
        raise ValueError(
            f"{consumer_label} requires exactly one {receipt_role.value} artifact"
        )
    receipt = review_artifacts[0]
    reviewer_run_id = str(
        receipt.metadata.get(approval_contract["reviewer_run_id_field"]) or ""
    )
    if not reviewer_run_id or receipt.producer_run_id != reviewer_run_id:
        raise ValueError(
            f"{consumer_label} ReviewResult must identify its originating reviewer run"
        )
    try:
        reviewer_uuid = UUID(reviewer_run_id)
    except ValueError as exc:
        raise ValueError(f"{consumer_label} reviewer_run_id must be a UUID") from exc
    reviewer_run = await RunService.get_by_id(db, reviewer_uuid)
    if reviewer_run is None:
        raise ValueError(f"{consumer_label} reviewer run does not exist")
    if (
        str(reviewer_run.status) != "completed"
        or reviewer_run.session_id != session_id
        or reviewer_run.user_id != user_id
        or reviewer_run.code_design_workflow_id != workflow_id
        or reviewer_run.code_design_stage != reviewed_stage.value
        or reviewer_run.code_design_run_kind != CodeDesignRunKind.REVIEW.value
    ):
        raise ValueError(
            f"{consumer_label} ReviewResult did not originate from the matching "
            f"completed {reviewed_stage.value} review run"
        )
    reviewed_bundle = _assert_reviewer_input_bundle_provenance(
        reviewer_run=reviewer_run,
        artifacts=artifacts,
        workflow_id=workflow_id,
        upstream_bundle_id=upstream_bundle_id,
        reviewed_stage=reviewed_stage,
        consumer_label=consumer_label,
        reviewed_label=reviewed_stage_label,
    )
    try:
        output_bundle = ArtifactBundle.model_validate(
            reviewer_run.code_design_output_bundle
        )
    except Exception as exc:
        raise ValueError(
            f"{consumer_label} reviewer run has no valid persisted ReviewResult bundle"
        ) from exc
    if (
        output_bundle.workflow_id != workflow_id
        or output_bundle.stage != reviewed_stage
        or output_bundle.kind.value != persisted_contract["output_bundle_kind"]
        or output_bundle.producer_run_id != reviewer_run_id
        or output_bundle.parent_bundle_id != upstream_bundle_id
    ):
        raise ValueError(f"{consumer_label} reviewer output bundle provenance mismatch")
    persisted_receipts = [
        artifact
        for artifact in output_bundle.artifacts
        if artifact.role == receipt_role
    ]
    if len(persisted_receipts) != 1:
        raise ValueError(f"{consumer_label} reviewer output must contain one ReviewResult")
    persisted = persisted_receipts[0]
    # Canonical model equality is intentional: metadata substitution on an
    # otherwise identical path/hash/size/run id must not change the decision.
    if persisted != receipt or persisted.producer_run_id != reviewer_run_id:
        raise ValueError(
            f"{consumer_label} ReviewResult artifact, including metadata, does not match "
            "the reviewer run output"
        )
    persisted_metadata = persisted.metadata
    receipt_constraints = [
        constraint
        for constraint in strict_contract["metadata_constraints"]
        if constraint["role"] == receipt_role
    ]
    expected_metadata = (
        receipt_constraints[0]["equals"] if len(receipt_constraints) == 1 else {}
    )
    metadata_matches = all(
        persisted_metadata.get(field) == expected
        for field, expected in expected_metadata.items()
    )
    metadata_matches = metadata_matches and (
        persisted_metadata.get("workflow_id") == workflow_id
        and persisted_metadata.get(approval_contract["reviewer_run_id_field"])
        == reviewer_run_id
        and persisted_metadata.get(approval_contract["decision_field"])
        == approval_contract["approved_value"]
        and all(
            persisted_metadata.get(field) == upstream_bundle_id
            for field in approval_contract["bundle_id_fields"]
        )
        and all(
            persisted_metadata.get(field) == reviewed_bundle.sha256
            for field in approval_contract["bundle_sha256_fields"]
        )
    )
    if not metadata_matches:
        raise ValueError(
            f"{consumer_label} persisted ReviewResult does not approve the exact "
            "workflow, bundle id, and bundle hash"
        )


# Backward-compatible private aliases used by strict-v2 validation harnesses.
# Both names resolve through the active stage's Skill contract.
_assert_stage2_review_run_provenance = _assert_persisted_review_run_provenance
_assert_stage3_review_run_provenance = _assert_persisted_review_run_provenance


class CodeDesignWorkflowService:
    """Create isolated build/review/repair run metadata for the v9 workflow."""

    @staticmethod
    def new_workflow_id() -> str:
        """Return a stable opaque workflow id for one protocol-to-code chain."""

        return f"code_design_v9_{uuid4().hex}"

    def build_stage_build_metadata(
        self,
        *,
        workflow_id: str,
        stage: CodeDesignStage,
        allowed_artifacts: list[CodeDesignArtifactRef],
        parent_run_id: UUID | None = None,
        upstream_bundle_id: str | None = None,
        prompt_directives: list[str] | None = None,
    ) -> RunCodeDesignMetadata:
        """Build metadata for an isolated stage builder run."""

        stage_contract = load_code_design_stage_contract(stage)
        strict_contract = stage_contract["strict_input"]
        strict_path_enabled = (
            strict_contract is not None
            and _stage_capability_gates_enabled(stage_contract)
        )
        isolated_contract = stage_contract["isolated_run_contract"]
        required_roles = (
            list(strict_contract["required_artifact_roles"])
            if strict_path_enabled and strict_contract is not None
            else list(isolated_contract["required_artifact_roles"])
        )
        manifest = StageInputManifest(
            workflow_id=workflow_id,
            stage=stage,
            run_kind=CodeDesignRunKind.BUILD,
            context_policy=CodeDesignContextPolicy.ARTIFACT_ONLY,
            upstream_bundle_id=upstream_bundle_id,
            allowed_artifacts=allowed_artifacts,
            required_artifact_roles=required_roles,
            prompt_directives=[
                *isolated_contract["build_directives"],
                *(prompt_directives or []),
            ],
        )
        return RunCodeDesignMetadata(
            workflow_id=workflow_id,
            stage=stage,
            run_kind=CodeDesignRunKind.BUILD,
            parent_run_id=parent_run_id,
            input_manifest=manifest,
        )

    def build_stage_review_metadata(
        self,
        *,
        workflow_id: str,
        stage: CodeDesignStage,
        reviewed_bundle: ArtifactBundle,
        reviewed_bundle_artifact: CodeDesignArtifactRef,
        rubric_artifacts: list[CodeDesignArtifactRef],
        validator_artifacts: list[CodeDesignArtifactRef],
        review_payload_artifact: CodeDesignArtifactRef | None = None,
        parent_run_id: UUID | None = None,
    ) -> RunCodeDesignMetadata:
        """Build metadata for an independent reviewer run."""

        if reviewed_bundle.workflow_id != workflow_id:
            raise ValueError("reviewed bundle workflow_id must match review workflow_id")
        if reviewed_bundle.stage != stage:
            raise ValueError("reviewed bundle stage must match review stage")
        if (
            reviewed_bundle.kind.value != "stage_output"
            or reviewed_bundle.frozen is not True
        ):
            raise ValueError("review requires a frozen stage_output bundle")
        reviewed_artifacts = _context_artifacts_for_isolated_review(
            reviewed_bundle.artifacts
        )
        review_input = CodeDesignReviewInputContract(
            workflow_id=workflow_id,
            stage=stage,
            reviewed_bundle_id=reviewed_bundle.bundle_id,
            reviewed_bundle_artifact=reviewed_bundle_artifact,
            reviewed_bundle_artifacts=reviewed_artifacts,
            rubric_artifacts=rubric_artifacts,
            validator_artifacts=validator_artifacts,
            review_payload_artifact=review_payload_artifact,
        )
        return RunCodeDesignMetadata(
            workflow_id=workflow_id,
            stage=stage,
            run_kind=CodeDesignRunKind.REVIEW,
            parent_run_id=parent_run_id,
            input_manifest=review_input.to_input_manifest(),
        )

    def build_stage_repair_metadata(
        self,
        *,
        workflow_id: str,
        stage: CodeDesignStage,
        target_bundle: ArtifactBundle,
        review_result_artifact: CodeDesignArtifactRef,
        review_result: ReviewResult,
        frozen_input_artifacts: list[CodeDesignArtifactRef],
        authorized_overrides: list[AuthorizedOverride] | None = None,
        parent_run_id: UUID | None = None,
    ) -> RunCodeDesignMetadata:
        """Build metadata for a repair run driven by structured findings only."""

        frozen_input_artifacts = _context_artifacts_for_isolated_review(
            frozen_input_artifacts
        )
        frozen_output_artifacts = _context_artifacts_for_isolated_review(
            target_bundle.artifacts
        )
        repair_input = CodeDesignRepairInputContract(
            workflow_id=workflow_id,
            stage=stage,
            target_bundle_id=target_bundle.bundle_id,
            review_result_artifact=review_result_artifact,
            review_result=review_result,
            frozen_input_artifacts=frozen_input_artifacts,
            frozen_output_artifacts=frozen_output_artifacts,
            authorized_overrides=authorized_overrides or [],
        )
        return RunCodeDesignMetadata(
            workflow_id=workflow_id,
            stage=stage,
            run_kind=CodeDesignRunKind.REPAIR,
            parent_run_id=parent_run_id,
            input_manifest=repair_input.to_input_manifest(),
        )

    @staticmethod
    def as_stage_build_run(
        metadata: RunCodeDesignMetadata,
        *,
        run_id: UUID | None = None,
        status: str | None = None,
    ) -> StageBuildRun:
        """Convert persisted run metadata into the shared StageBuildRun contract."""

        if metadata.input_manifest is None:
            raise ValueError("stage build metadata requires input_manifest")
        return StageBuildRun(
            run_id=str(run_id) if run_id else None,
            workflow_id=metadata.workflow_id,
            stage=metadata.stage,
            parent_run_id=str(metadata.parent_run_id)
            if metadata.parent_run_id
            else None,
            input_manifest=metadata.input_manifest,
            output_bundle=metadata.output_bundle,
            status=status,
        )

    @staticmethod
    def as_stage_review_run(
        metadata: RunCodeDesignMetadata,
        *,
        reviewed_bundle_id: str,
        run_id: UUID | None = None,
        status: str | None = None,
    ) -> StageReviewRun:
        """Convert persisted run metadata into the shared StageReviewRun contract."""

        if metadata.input_manifest is None:
            raise ValueError("stage review metadata requires input_manifest")
        return StageReviewRun(
            run_id=str(run_id) if run_id else None,
            workflow_id=metadata.workflow_id,
            stage=metadata.stage,
            parent_run_id=str(metadata.parent_run_id)
            if metadata.parent_run_id
            else None,
            input_manifest=metadata.input_manifest,
            output_bundle=metadata.output_bundle,
            reviewed_bundle_id=reviewed_bundle_id,
            status=status,
        )

    @staticmethod
    def as_stage_repair_run(
        metadata: RunCodeDesignMetadata,
        *,
        target_bundle_id: str,
        source_review_result: ReviewResult,
        run_id: UUID | None = None,
        status: str | None = None,
    ) -> StageRepairRun:
        """Convert persisted run metadata into the shared StageRepairRun contract."""

        if metadata.input_manifest is None:
            raise ValueError("stage repair metadata requires input_manifest")
        return StageRepairRun(
            run_id=str(run_id) if run_id else None,
            workflow_id=metadata.workflow_id,
            stage=metadata.stage,
            parent_run_id=str(metadata.parent_run_id)
            if metadata.parent_run_id
            else None,
            input_manifest=metadata.input_manifest,
            output_bundle=metadata.output_bundle,
            target_bundle_id=target_bundle_id,
            source_review_result=source_review_result,
            status=status,
        )

    async def enqueue_stage_build(
        self,
        db: Any,
        *,
        session_id: UUID,
        user_id: UUID,
        stage: CodeDesignStage,
        allowed_artifacts: list[CodeDesignArtifactRef],
        workflow_id: str | None = None,
        parent_run_id: UUID | None = None,
        upstream_bundle_id: str | None = None,
        tenant_id: UUID | None = None,
        tenant_run_limit: int | None = None,
        recursion_limit: int = 10000,
        orchestrator: RunOrchestrator = run_orchestrator,
    ) -> UUID:
        """Create and enqueue a stage build run with artifact-only metadata."""

        _assert_stage_build_enabled(stage)
        stage_contract = load_code_design_stage_contract(stage)
        if workflow_id is None and stage_contract["strict_input"] is not None:
            upstream_bundles = [
                artifact
                for artifact in allowed_artifacts
                if artifact.role == CodeDesignArtifactRole.STAGE_BUNDLE_MANIFEST
            ]
            workflow_id = (
                str(upstream_bundles[0].metadata.get("workflow_id") or "")
                if len(upstream_bundles) == 1
                else None
            ) or None
        resolved_workflow_id = workflow_id or self.new_workflow_id()
        _assert_strict_automation_artifacts(
            stage,
            allowed_artifacts,
            workflow_id=resolved_workflow_id,
            upstream_bundle_id=upstream_bundle_id,
        )
        await _assert_persisted_review_run_provenance(
            db,
            stage=stage,
            artifacts=allowed_artifacts,
            workflow_id=resolved_workflow_id,
            upstream_bundle_id=upstream_bundle_id,
            session_id=session_id,
            user_id=user_id,
        )
        metadata = self.build_stage_build_metadata(
            workflow_id=resolved_workflow_id,
            stage=stage,
            allowed_artifacts=allowed_artifacts,
            parent_run_id=parent_run_id,
            upstream_bundle_id=upstream_bundle_id,
        )
        return await orchestrator.create_and_enqueue(
            db,
            session_id=session_id,
            user_id=user_id,
            message=(
                f"{load_code_design_stage_contract(stage)['display_name']} "
                "isolated build run"
            ),
            recursion_limit=recursion_limit,
            tenant_id=tenant_id,
            tenant_run_limit=tenant_run_limit,
            code_design=metadata,
        )

    async def enqueue_stage_review(
        self,
        db: Any,
        *,
        session_id: UUID,
        user_id: UUID,
        stage: CodeDesignStage,
        reviewed_bundle: ArtifactBundle,
        reviewed_bundle_artifact: CodeDesignArtifactRef,
        rubric_artifacts: list[CodeDesignArtifactRef],
        validator_artifacts: list[CodeDesignArtifactRef],
        review_payload_artifact: CodeDesignArtifactRef | None = None,
        workflow_id: str | None = None,
        parent_run_id: UUID | None = None,
        tenant_id: UUID | None = None,
        tenant_run_limit: int | None = None,
        recursion_limit: int = 10000,
        orchestrator: RunOrchestrator = run_orchestrator,
    ) -> UUID:
        """Create and enqueue an independent review run for a frozen stage bundle."""

        resolved_workflow_id = workflow_id or reviewed_bundle.workflow_id
        metadata = self.build_stage_review_metadata(
            workflow_id=resolved_workflow_id,
            stage=stage,
            reviewed_bundle=reviewed_bundle,
            reviewed_bundle_artifact=reviewed_bundle_artifact,
            rubric_artifacts=rubric_artifacts,
            validator_artifacts=validator_artifacts,
            review_payload_artifact=review_payload_artifact,
            parent_run_id=parent_run_id,
        )
        return await orchestrator.create_and_enqueue(
            db,
            session_id=session_id,
            user_id=user_id,
            message=(
                f"{load_code_design_stage_contract(stage)['display_name']} "
                "isolated review run"
            ),
            recursion_limit=recursion_limit,
            tenant_id=tenant_id,
            tenant_run_limit=tenant_run_limit,
            code_design=metadata,
        )

    async def enqueue_stage_repair(
        self,
        db: Any,
        *,
        session_id: UUID,
        user_id: UUID,
        stage: CodeDesignStage,
        target_bundle: ArtifactBundle,
        review_result_artifact: CodeDesignArtifactRef,
        review_result: ReviewResult,
        frozen_input_artifacts: list[CodeDesignArtifactRef],
        authorized_overrides: list[AuthorizedOverride] | None = None,
        workflow_id: str | None = None,
        parent_run_id: UUID | None = None,
        tenant_id: UUID | None = None,
        tenant_run_limit: int | None = None,
        recursion_limit: int = 10000,
        orchestrator: RunOrchestrator = run_orchestrator,
    ) -> UUID:
        """Create and enqueue an artifact-only repair run from review findings."""

        # A repair run can regenerate stage outputs, so it has the same release
        # boundary as a fresh build.  Review remains readable while a gate is
        # closed, but build-like mutations cannot bypass it via repair.
        _assert_stage_build_enabled(stage)
        resolved_workflow_id = workflow_id or target_bundle.workflow_id
        _assert_strict_automation_artifacts(
            stage,
            frozen_input_artifacts,
            workflow_id=resolved_workflow_id,
            upstream_bundle_id=target_bundle.parent_bundle_id,
        )
        await _assert_persisted_review_run_provenance(
            db,
            stage=stage,
            artifacts=frozen_input_artifacts,
            workflow_id=resolved_workflow_id,
            upstream_bundle_id=target_bundle.parent_bundle_id,
            session_id=session_id,
            user_id=user_id,
        )
        metadata = self.build_stage_repair_metadata(
            workflow_id=resolved_workflow_id,
            stage=stage,
            target_bundle=target_bundle,
            review_result_artifact=review_result_artifact,
            review_result=review_result,
            frozen_input_artifacts=frozen_input_artifacts,
            authorized_overrides=authorized_overrides,
            parent_run_id=parent_run_id,
        )
        return await orchestrator.create_and_enqueue(
            db,
            session_id=session_id,
            user_id=user_id,
            message=(
                f"{load_code_design_stage_contract(stage)['display_name']} "
                "isolated repair run"
            ),
            recursion_limit=recursion_limit,
            tenant_id=tenant_id,
            tenant_run_limit=tenant_run_limit,
            code_design=metadata,
        )


code_design_workflow_service = CodeDesignWorkflowService()


__all__ = [
    "CodeDesignWorkflowService",
    "code_design_workflow_service",
]
