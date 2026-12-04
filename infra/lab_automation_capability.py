"""Load machine contracts owned by the lab-automation workflow Skill."""

from __future__ import annotations

import copy
import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from contracts.enums import CodeDesignArtifactRole, CodeDesignStage


_REPO_ROOT = Path(__file__).resolve().parents[1]
_WORKFLOW_PATH = (
    _REPO_ROOT
    / "skills"
    / "lab-automation-workflow"
    / "contracts"
    / "workflow.json"
)


class LabAutomationCapabilityError(ValueError):
    """The installed workflow Skill contract is missing or malformed."""


@lru_cache(maxsize=1)
def _workflow_manifest() -> tuple[dict[str, Any], dict[str, str]]:
    try:
        raw = _WORKFLOW_PATH.read_bytes()
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise LabAutomationCapabilityError(
            "lab-automation workflow contract is unavailable"
        ) from exc
    if not isinstance(value, Mapping) or value.get("schema_version") != (
        "lab_automation_workflow.v2"
    ):
        raise LabAutomationCapabilityError(
            "lab-automation workflow contract has an unsupported schema"
        )
    return copy.deepcopy(dict(value)), {
        "path": "skills/lab-automation-workflow/contracts/workflow.json",
        "sha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
    }


def _phase_for_stage(
    manifest: Mapping[str, Any],
    stage: CodeDesignStage,
) -> Mapping[str, Any]:
    phases = manifest.get("phases")
    if not isinstance(phases, list):
        raise LabAutomationCapabilityError(
            "lab-automation workflow contract has no phase declarations"
        )
    matches: list[Mapping[str, Any]] = []
    for phase in phases:
        if not isinstance(phase, Mapping):
            continue
        runtime = phase.get("runtime_contract")
        if isinstance(runtime, Mapping) and runtime.get("stage") == stage.value:
            matches.append(phase)
    if len(matches) != 1:
        raise LabAutomationCapabilityError(
            f"workflow must declare exactly one phase for {stage.value}"
        )
    return matches[0]


def _roles(values: Any, *, field: str) -> list[CodeDesignArtifactRole]:
    if not isinstance(values, list) or not values:
        raise LabAutomationCapabilityError(f"{field} must be a non-empty list")
    try:
        roles = [CodeDesignArtifactRole(str(value)) for value in values]
    except ValueError as exc:
        raise LabAutomationCapabilityError(f"{field} names an unknown artifact role") from exc
    if len(roles) != len(set(roles)):
        raise LabAutomationCapabilityError(f"{field} contains duplicate roles")
    return roles


def _non_empty_string(value: Any, *, field: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise LabAutomationCapabilityError(f"{field} must be a non-empty string")
    return normalized


def load_isolated_stage_contract(stage: CodeDesignStage) -> dict[str, Any]:
    """Return the exact isolated-run contract for one declared workflow phase."""

    manifest, contract_ref = _workflow_manifest()
    phase = _phase_for_stage(manifest, stage)
    run_contract = phase.get("isolated_run_contract")
    if not isinstance(run_contract, Mapping) or run_contract.get(
        "schema_version"
    ) != "code_design_isolated_run.v1":
        raise LabAutomationCapabilityError(
            f"workflow phase {stage.value} has no isolated-run contract"
        )
    raw_roles = run_contract.get("required_artifact_roles")
    raw_directives = run_contract.get("build_directives")
    if not isinstance(raw_roles, list) or not raw_roles:
        raise LabAutomationCapabilityError("isolated-run required roles are invalid")
    if not isinstance(raw_directives, list) or not raw_directives:
        raise LabAutomationCapabilityError("isolated-run directives are invalid")
    roles = _roles(raw_roles, field="isolated-run required roles")
    directives = [str(value or "").strip() for value in raw_directives]
    if not all(directives):
        raise LabAutomationCapabilityError(
            "isolated-run contract contains an empty directive"
        )
    display_name = str(phase.get("name") or "").strip()
    if not display_name:
        raise LabAutomationCapabilityError(
            "isolated-run phase requires a display name"
        )
    return {
        "schema_version": "code_design_isolated_run.v1",
        "stage": stage,
        "skill_name": str(phase.get("skill") or "").strip(),
        "display_name": display_name,
        "required_artifact_roles": roles,
        "build_directives": directives,
        "contract_ref": contract_ref,
    }


def _validated_session_context(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or value.get("schema_version") != (
        "code_design_session_context.v1"
    ):
        raise LabAutomationCapabilityError(
            "code-design stage has no supported session-context contract"
        )
    result = copy.deepcopy(dict(value))
    kind = _non_empty_string(result.get("kind"), field="session-context kind")
    directives = result.get("prompt_directives")
    if not isinstance(directives, list) or not directives:
        raise LabAutomationCapabilityError(
            "session-context prompt directives must be a non-empty list"
        )
    result["prompt_directives"] = [
        _non_empty_string(item, field="session-context prompt directive")
        for item in directives
    ]
    if kind == "compiled_protocol_set":
        for field in ("protocol", "experiment_context", "parameter_manifest"):
            declaration = result.get(field)
            if not isinstance(declaration, Mapping):
                raise LabAutomationCapabilityError(
                    f"compiled-protocol session context requires {field}"
                )
            typed = copy.deepcopy(dict(declaration))
            typed["artifact_type"] = _non_empty_string(
                typed.get("artifact_type"), field=f"{field} artifact type"
            )
            try:
                typed["role"] = CodeDesignArtifactRole(str(typed.get("role") or ""))
            except ValueError as exc:
                raise LabAutomationCapabilityError(
                    f"{field} names an unknown artifact role"
                ) from exc
            result[field] = typed
        for field in ("binding_path_field", "binding_sha256_field"):
            result[field] = _non_empty_string(result.get(field), field=field)
    elif kind in {"reviewed_bundle", "reviewed_bundle_with_confirmations"}:
        for field in ("bundle_artifact_type", "receipt_artifact_type"):
            result[field] = _non_empty_string(result.get(field), field=field)
        result["review_input_roles"] = _roles(
            result.get("review_input_roles"), field="session-context review input roles"
        )
        confirmations = result.get("confirmed_inputs")
        if not isinstance(confirmations, list):
            raise LabAutomationCapabilityError(
                "session-context confirmed inputs must be a list"
            )
        typed_confirmations: list[dict[str, Any]] = []
        for declaration in confirmations:
            if not isinstance(declaration, Mapping):
                raise LabAutomationCapabilityError(
                    "session-context confirmation declaration must be an object"
                )
            typed = copy.deepcopy(dict(declaration))
            typed["artifact_type"] = _non_empty_string(
                typed.get("artifact_type"), field="confirmed artifact type"
            )
            try:
                typed["role"] = CodeDesignArtifactRole(str(typed.get("role") or ""))
            except ValueError as exc:
                raise LabAutomationCapabilityError(
                    "session-context confirmation names an unknown artifact role"
                ) from exc
            typed_confirmations.append(typed)
        if kind == "reviewed_bundle_with_confirmations" and not typed_confirmations:
            raise LabAutomationCapabilityError(
                "reviewed-bundle session context requires confirmed inputs"
            )
        result["confirmed_inputs"] = typed_confirmations
    else:
        raise LabAutomationCapabilityError(
            f"unsupported code-design session-context kind: {kind}"
        )
    return result


def _role(value: Any, *, field: str) -> CodeDesignArtifactRole:
    try:
        return CodeDesignArtifactRole(str(value or ""))
    except ValueError as exc:
        raise LabAutomationCapabilityError(f"{field} names an unknown artifact role") from exc


def _validated_strict_input(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping) or value.get("schema_version") != (
        "code_design_strict_input.v1"
    ):
        raise LabAutomationCapabilityError(
            "strict stage input contract has an unsupported schema"
        )
    result = copy.deepcopy(dict(value))
    result["required_artifact_roles"] = _roles(
        result.get("required_artifact_roles"), field="strict input required roles"
    )
    required_roles = set(result["required_artifact_roles"])
    if result.get("require_workflow_identity_for_all") is not True:
        raise LabAutomationCapabilityError(
            "strict input must require workflow identity for every artifact"
        )
    upstream = result.get("upstream_bundle")
    if not isinstance(upstream, Mapping):
        raise LabAutomationCapabilityError("strict input requires an upstream bundle")
    result["upstream_bundle"] = {
        **copy.deepcopy(dict(upstream)),
        "role": _role(upstream.get("role"), field="upstream bundle role"),
        "id_field": _non_empty_string(
            upstream.get("id_field"), field="upstream bundle id field"
        ),
    }
    if result["upstream_bundle"]["role"] not in required_roles:
        raise LabAutomationCapabilityError(
            "upstream bundle role must be a required artifact role"
        )
    constraints = result.get("metadata_constraints")
    if not isinstance(constraints, list):
        raise LabAutomationCapabilityError(
            "strict input metadata constraints must be a list"
        )
    typed_constraints: list[dict[str, Any]] = []
    constrained_roles: set[CodeDesignArtifactRole] = set()
    for constraint in constraints:
        if not isinstance(constraint, Mapping):
            raise LabAutomationCapabilityError(
                "strict input metadata constraint must be an object"
            )
        equals = constraint.get("equals")
        non_empty = constraint.get("non_empty", [])
        if not isinstance(equals, Mapping) or not isinstance(non_empty, list):
            raise LabAutomationCapabilityError(
                "strict input metadata constraint is malformed"
            )
        typed_role = _role(
            constraint.get("role"), field="metadata constraint role"
        )
        if typed_role not in required_roles:
            raise LabAutomationCapabilityError(
                "metadata constraint role must be a required artifact role"
            )
        if typed_role in constrained_roles:
            raise LabAutomationCapabilityError(
                "strict input contains duplicate metadata constraints for one role"
            )
        constrained_roles.add(typed_role)
        typed_constraints.append(
            {
                **copy.deepcopy(dict(constraint)),
                "role": typed_role,
                "equals": copy.deepcopy(dict(equals)),
                "non_empty": [
                    _non_empty_string(field, field="required metadata field")
                    for field in non_empty
                ],
            }
        )
    result["metadata_constraints"] = typed_constraints
    approval = result.get("approval_receipt")
    if not isinstance(approval, Mapping):
        raise LabAutomationCapabilityError("strict input requires approval-receipt rules")
    typed_approval = copy.deepcopy(dict(approval))
    typed_approval["role"] = _role(
        approval.get("role"), field="approval receipt role"
    )
    if typed_approval["role"] not in required_roles:
        raise LabAutomationCapabilityError(
            "approval receipt role must be a required artifact role"
        )
    for field in ("decision_field", "approved_value", "reviewer_run_id_field"):
        typed_approval[field] = _non_empty_string(approval.get(field), field=field)
    for field in ("bundle_id_fields", "bundle_sha256_fields"):
        values = approval.get(field)
        if not isinstance(values, list) or not values:
            raise LabAutomationCapabilityError(f"{field} must be a non-empty list")
        typed_approval[field] = [
            _non_empty_string(item, field=field) for item in values
        ]
    if not isinstance(
        approval.get("require_producer_run_id_match_at_artifact_gate"), bool
    ):
        raise LabAutomationCapabilityError(
            "approval receipt producer-binding rule must be boolean"
        )
    result["approval_receipt"] = typed_approval
    bindings = result.get("hash_bindings")
    if not isinstance(bindings, list):
        raise LabAutomationCapabilityError("strict input hash bindings must be a list")
    typed_bindings: list[dict[str, Any]] = []
    binding_targets: set[tuple[CodeDesignArtifactRole, str]] = set()
    for binding in bindings:
        if not isinstance(binding, Mapping):
            raise LabAutomationCapabilityError("strict input hash binding is malformed")
        typed_binding = {
            **copy.deepcopy(dict(binding)),
            "target_role": _role(
                binding.get("target_role"), field="hash-binding target role"
            ),
            "target_metadata_field": _non_empty_string(
                binding.get("target_metadata_field"),
                field="hash-binding target metadata field",
            ),
            "source_role": _role(
                binding.get("source_role"), field="hash-binding source role"
            ),
        }
        if "error_message" in binding:
            typed_binding["error_message"] = _non_empty_string(
                binding.get("error_message"), field="hash-binding error message"
            )
        if (
            typed_binding["target_role"] not in required_roles
            or typed_binding["source_role"] not in required_roles
        ):
            raise LabAutomationCapabilityError(
                "hash-binding roles must be required artifact roles"
            )
        binding_target = (
            typed_binding["target_role"],
            typed_binding["target_metadata_field"],
        )
        if binding_target in binding_targets:
            raise LabAutomationCapabilityError(
                "strict input contains a duplicate hash-binding target"
            )
        binding_targets.add(binding_target)
        typed_bindings.append(typed_binding)
    result["hash_bindings"] = typed_bindings
    persisted = result.get("persisted_review")
    if not isinstance(persisted, Mapping):
        raise LabAutomationCapabilityError(
            "strict input requires persisted-review provenance rules"
        )
    try:
        reviewed_stage = CodeDesignStage(str(persisted.get("reviewed_stage") or ""))
    except ValueError as exc:
        raise LabAutomationCapabilityError(
            "persisted-review contract names an unknown reviewed stage"
        ) from exc
    result["persisted_review"] = {
        **copy.deepcopy(dict(persisted)),
        "reviewed_stage": reviewed_stage,
        "output_bundle_kind": _non_empty_string(
            persisted.get("output_bundle_kind"),
            field="persisted-review output bundle kind",
        ),
        "consumer_label": _non_empty_string(
            persisted.get("consumer_label"),
            field="persisted-review consumer label",
        ),
        "reviewed_stage_label": _non_empty_string(
            persisted.get("reviewed_stage_label"),
            field="persisted-review reviewed-stage label",
        ),
    }
    return result


def _code_design_stage_contract(
    *,
    stage: CodeDesignStage,
    phase: Mapping[str, Any],
    contract_ref: dict[str, str],
) -> dict[str, Any]:
    declaration = phase.get("code_design_contract")
    if not isinstance(declaration, Mapping) or declaration.get(
        "schema_version"
    ) != "code_design_stage_capability.v1":
        raise LabAutomationCapabilityError(
            f"workflow phase {stage.value} has no code-design capability contract"
        )
    workflow_type = _non_empty_string(
        declaration.get("workflow_type"), field="code-design workflow type"
    )
    gates = phase.get("capability_gates", [])
    if not isinstance(gates, list):
        raise LabAutomationCapabilityError("phase capability gates must be a list")
    typed_gates: list[dict[str, str]] = []
    for gate in gates:
        if not isinstance(gate, Mapping):
            raise LabAutomationCapabilityError("phase capability gate must be an object")
        typed_gates.append(
            {
                "setting": _non_empty_string(
                    gate.get("setting"), field="capability-gate setting"
                ),
                "blocker": _non_empty_string(
                    gate.get("blocker"), field="capability-gate blocker"
                ),
                "message": _non_empty_string(
                    gate.get("message"), field="capability-gate message"
                ),
            }
        )
    isolated = load_isolated_stage_contract(stage)
    return {
        "schema_version": "code_design_stage_capability.v1",
        "stage": stage,
        "skill_name": isolated["skill_name"],
        "display_name": isolated["display_name"],
        "workflow_type": workflow_type,
        "session_context": _validated_session_context(
            declaration.get("session_context")
        ),
        "strict_input": _validated_strict_input(declaration.get("strict_input")),
        "capability_gates": typed_gates,
        "isolated_run_contract": isolated,
        "contract_ref": contract_ref,
    }


def load_code_design_stage_contract(stage: CodeDesignStage) -> dict[str, Any]:
    """Return one Skill-owned strict-stage capability declaration."""

    manifest, contract_ref = _workflow_manifest()
    phase = _phase_for_stage(manifest, stage)
    return _code_design_stage_contract(
        stage=stage,
        phase=phase,
        contract_ref=contract_ref,
    )


def load_code_design_stage_contract_for_skill(skill_name: str) -> dict[str, Any]:
    """Resolve a strict code-design stage from its Skill declaration."""

    normalized = str(skill_name or "").strip()
    manifest, contract_ref = _workflow_manifest()
    phases = manifest.get("phases")
    if not isinstance(phases, list):
        raise LabAutomationCapabilityError(
            "lab-automation workflow contract has no phase declarations"
        )
    matches = [
        phase
        for phase in phases
        if isinstance(phase, Mapping)
        and str(phase.get("skill") or "").strip() == normalized
        and isinstance(phase.get("code_design_contract"), Mapping)
    ]
    if len(matches) != 1:
        raise LabAutomationCapabilityError(
            f"workflow must declare exactly one code-design phase for skill={normalized}"
        )
    runtime = matches[0].get("runtime_contract")
    try:
        stage = CodeDesignStage(
            str(runtime.get("stage") if isinstance(runtime, Mapping) else "")
        )
    except ValueError as exc:
        raise LabAutomationCapabilityError(
            f"skill={normalized} does not declare a supported code-design stage"
        ) from exc
    return _code_design_stage_contract(
        stage=stage,
        phase=matches[0],
        contract_ref=contract_ref,
    )


def clear_lab_automation_capability_cache() -> None:
    _workflow_manifest.cache_clear()


__all__ = [
    "LabAutomationCapabilityError",
    "clear_lab_automation_capability_cache",
    "load_code_design_stage_contract",
    "load_code_design_stage_contract_for_skill",
    "load_isolated_stage_contract",
]
