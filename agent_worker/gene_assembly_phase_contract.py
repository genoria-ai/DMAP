"""Load the versioned machine contract for gene-assembly phases.

The manifest contains control-plane bindings only.  User-visible Todo names,
descriptions, scientific rationale, and candidate choices remain authored by
the planner after it reads the relevant skills.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from agent_worker.skill_planning_documents import (
    SkillPlanningDocumentsError,
    validate_required_planning_documents,
)


GENE_ASSEMBLY_PHASE_CONTRACT_SCHEMA = "gene_assembly.phase_contracts.v1"
GENE_ASSEMBLY_PLANNER_BINDING_SCHEMA = "gene_assembly.planner_binding.v1"
_REPO_ROOT = Path(__file__).resolve().parents[1]
_GENE_ASSEMBLY_SKILL_DIR = _REPO_ROOT / "skills" / "gene-assembly-workflow"
GENE_ASSEMBLY_PHASE_CONTRACT_PATH = (
    _GENE_ASSEMBLY_SKILL_DIR / "contracts" / "phases.v1.json"
)
_FORBIDDEN_DISPLAY_KEYS = {
    "description",
    "description_suffix",
    "display_name",
    "label",
    "name",
    "options",
    "question",
    "reasoning",
    "summary",
}
_PHASE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9:-]*$")
_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_CONTEXT_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_COMMAND_ARG_RE = re.compile(r"^--[a-z0-9][a-z0-9-]*$")
_SCHEMA_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]*$")
_SELECTION_CONTEXT_SOURCES = {
    "approval",
    "evidence",
    "selected_record",
    "selection_id",
}
_DENIED_RELEASE_TODO_FIELDS = {
    "phase_status",
    "status",
    "validation_status",
    "validation_summary",
}


class GeneAssemblyPhaseContractError(RuntimeError):
    """Raised when the installed phase contract is missing or malformed."""


def _string_list(value: Any, *, field: str, allow_empty: bool = False) -> list[str]:
    if not isinstance(value, list) or (
        not allow_empty and not value
    ) or not all(isinstance(item, str) and bool(item.strip()) for item in value):
        raise GeneAssemblyPhaseContractError(f"invalid_{field}")
    return [item.strip() for item in value]


def _reject_display_copy(value: Any, *, path: tuple[str, ...] = ()) -> None:
    if isinstance(value, Mapping):
        for raw_key, child in value.items():
            key = str(raw_key)
            if key in _FORBIDDEN_DISPLAY_KEYS:
                location = ".".join((*path, key))
                raise GeneAssemblyPhaseContractError(
                    f"display_copy_forbidden:{location}"
                )
            _reject_display_copy(child, path=(*path, key))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _reject_display_copy(child, path=(*path, str(index)))


def _machine_key(value: Any, *, field: str) -> str:
    key = str(value or "").strip()
    if _CONTEXT_KEY_RE.fullmatch(key) is None:
        raise GeneAssemblyPhaseContractError(f"invalid_{field}")
    return key


def _semantic_dimension(value: Any, *, dimension_id: str) -> dict[str, Any]:
    """Validate one independent planner semantic dimension."""

    if not isinstance(value, Mapping):
        raise GeneAssemblyPhaseContractError(
            f"invalid_planner_semantic_dimension:{dimension_id}"
        )
    dimension = copy.deepcopy(dict(value))
    dimension["context_field"] = _machine_key(
        dimension.get("context_field"),
        field=f"planner_semantic_dimension_context:{dimension_id}",
    )
    allowed_values = _string_list(
        dimension.get("allowed_values"),
        field=f"planner_semantic_dimension_values:{dimension_id}",
    )
    if len(allowed_values) != len(set(allowed_values)):
        raise GeneAssemblyPhaseContractError(
            f"duplicate_planner_semantic_dimension_value:{dimension_id}"
        )
    dimension["allowed_values"] = allowed_values

    source_field = dimension.get("source_field")
    if source_field not in (None, ""):
        dimension["source_field"] = _machine_key(
            source_field,
            field=f"planner_semantic_dimension_source:{dimension_id}",
        )
        exact_values = _string_list(
            dimension.get("source_exact_values"),
            field=f"planner_semantic_dimension_source_values:{dimension_id}",
        )
        if len(exact_values) != len(set(exact_values)):
            raise GeneAssemblyPhaseContractError(
                f"duplicate_planner_semantic_dimension_source:{dimension_id}"
            )
        prefix = str(dimension.get("source_clarification_prefix") or "").strip()
        if not prefix or not prefix.endswith(":") or not prefix[:-1].replace(
            "_", ""
        ).isalnum():
            raise GeneAssemblyPhaseContractError(
                f"invalid_planner_semantic_dimension_source_prefix:{dimension_id}"
            )
        dimension["source_exact_values"] = exact_values
        dimension["source_clarification_prefix"] = prefix
    elif any(
        key in dimension
        for key in (
            "source_exact_values",
            "source_clarification_prefix",
            "default",
        )
    ):
        raise GeneAssemblyPhaseContractError(
            f"planner_semantic_dimension_source_missing:{dimension_id}"
        )

    default = dimension.get("default")
    if default is not None:
        if not isinstance(default, Mapping) or not dimension.get("source_field"):
            raise GeneAssemblyPhaseContractError(
                f"invalid_planner_semantic_dimension_default:{dimension_id}"
            )
        default = copy.deepcopy(dict(default))
        default_value = str(default.get("value") or "").strip()
        default_source = str(default.get("source") or "").strip()
        if (
            default_value not in allowed_values
            or default_source not in dimension["source_exact_values"]
        ):
            raise GeneAssemblyPhaseContractError(
                f"invalid_planner_semantic_dimension_default:{dimension_id}"
            )
        dimension["default"] = {
            "value": default_value,
            "source": default_source,
        }
    return dimension


def _artifact_selector(value: Any, *, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise GeneAssemblyPhaseContractError(f"invalid_{field}")
    selector = copy.deepcopy(dict(value))
    roles = _string_list(selector.get("roles"), field=f"{field}_roles")
    if len(roles) != len(set(roles)):
        raise GeneAssemblyPhaseContractError(f"duplicate_{field}_roles")
    canonical_role = _machine_key(
        selector.get("canonical_role"), field=f"{field}_canonical_role"
    )
    exact_filenames = _string_list(
        selector.get("exact_filenames", []),
        field=f"{field}_exact_filenames",
        allow_empty=True,
    )
    filename_suffixes = _string_list(
        selector.get("filename_suffixes", []),
        field=f"{field}_filename_suffixes",
        allow_empty=True,
    )
    if not exact_filenames and not filename_suffixes and not roles:
        raise GeneAssemblyPhaseContractError(f"empty_{field}")
    selector.update(
        roles=roles,
        canonical_role=canonical_role,
        exact_filenames=exact_filenames,
        filename_suffixes=filename_suffixes,
    )
    return selector


def _context_equals(value: Any, *, field: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise GeneAssemblyPhaseContractError(f"invalid_{field}")
    normalized: dict[str, Any] = {}
    for raw_key, expected in value.items():
        key = _machine_key(raw_key, field=f"{field}_key")
        if isinstance(expected, (Mapping, list)):
            raise GeneAssemblyPhaseContractError(f"invalid_{field}_value")
        normalized[key] = expected
    return normalized


def _activation_dependency(value: Any, *, phase_id: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise GeneAssemblyPhaseContractError(
            f"invalid_activation_dependency:{phase_id}"
        )
    dependency = copy.deepcopy(dict(value))
    dependency_phase = str(dependency.get("phase_id") or "").strip()
    if _PHASE_ID_RE.fullmatch(dependency_phase) is None:
        raise GeneAssemblyPhaseContractError(
            f"invalid_dependency_phase_id:{phase_id}"
        )
    dependency["phase_id"] = dependency_phase
    for boolean_field in ("optional_when_absent",):
        if boolean_field in dependency and not isinstance(
            dependency[boolean_field], bool
        ):
            raise GeneAssemblyPhaseContractError(
                f"invalid_{boolean_field}:{phase_id}"
            )
    dependency["skip_if_context_equals"] = _context_equals(
        dependency.get("skip_if_context_equals"),
        field=f"dependency_skip_if_context_equals:{phase_id}",
    )
    scope_policy = str(
        dependency.get("scope_policy") or "same_workflow_target_or_legacy"
    ).strip()
    if scope_policy not in {"same_workflow_target", "same_workflow_target_or_legacy"}:
        raise GeneAssemblyPhaseContractError(
            f"invalid_dependency_scope_policy:{phase_id}"
        )
    dependency["scope_policy"] = scope_policy
    dependency["artifact"] = _artifact_selector(
        dependency.get("artifact"), field=f"dependency_artifact:{phase_id}"
    )
    for field in ("context_artifact_key", "context_dependency_key", "gate_code"):
        dependency[field] = _machine_key(
            dependency.get(field), field=f"dependency_{field}:{phase_id}"
        )
    input_mode = str(dependency.get("input_artifacts_mode") or "none").strip()
    if input_mode not in {"none", "append", "replace"}:
        raise GeneAssemblyPhaseContractError(
            f"invalid_input_artifacts_mode:{phase_id}"
        )
    dependency["input_artifacts_mode"] = input_mode
    command_binding = dependency.get("command_binding")
    if command_binding is not None:
        if not isinstance(command_binding, Mapping):
            raise GeneAssemblyPhaseContractError(
                f"invalid_command_binding:{phase_id}"
            )
        command_binding = copy.deepcopy(dict(command_binding))
        for field in ("contract_key", "artifact_field"):
            command_binding[field] = _machine_key(
                command_binding.get(field),
                field=f"dependency_command_{field}:{phase_id}",
            )
        required_args = _string_list(
            command_binding.get("extend_required_args", []),
            field=f"dependency_command_args:{phase_id}",
            allow_empty=True,
        )
        if any(_COMMAND_ARG_RE.fullmatch(arg) is None for arg in required_args):
            raise GeneAssemblyPhaseContractError(
                f"invalid_dependency_command_arg:{phase_id}"
            )
        command_binding["extend_required_args"] = required_args
        dependency["command_binding"] = command_binding
    return dependency


def _completion_requirements(value: Any, *, phase_id: str) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise GeneAssemblyPhaseContractError(
            f"invalid_completion_requirements:{phase_id}"
        )
    requirements = copy.deepcopy(dict(value))
    requirements["skip_if_context_equals"] = _context_equals(
        requirements.get("skip_if_context_equals"),
        field=f"completion_skip_if_context_equals:{phase_id}",
    )
    raw_context = requirements.get("context_fields", [])
    if not isinstance(raw_context, list):
        raise GeneAssemblyPhaseContractError(
            f"invalid_completion_context_fields:{phase_id}"
        )
    context_fields: list[dict[str, str]] = []
    for entry in raw_context:
        if not isinstance(entry, Mapping):
            raise GeneAssemblyPhaseContractError(
                f"invalid_completion_context_field:{phase_id}"
            )
        normalized = {
            "key": _machine_key(
                entry.get("key"), field=f"completion_context_key:{phase_id}"
            ),
            "missing_code": _machine_key(
                entry.get("missing_code"),
                field=f"completion_context_missing_code:{phase_id}",
            ),
            "owner": _machine_key(
                entry.get("owner"), field=f"completion_context_owner:{phase_id}"
            ),
        }
        context_fields.append(normalized)
    requirements["context_fields"] = context_fields
    requirements["validation_code"] = _machine_key(
        requirements.get("validation_code"),
        field=f"completion_validation_code:{phase_id}",
    )

    artifact = requirements.get("artifact")
    if artifact is not None:
        requirements["artifact"] = _artifact_selector(
            artifact, field=f"completion_artifact:{phase_id}"
        )
        requirements["artifact_missing_code"] = _machine_key(
            requirements.get("artifact_missing_code"),
            field=f"completion_artifact_missing_code:{phase_id}",
        )
        requirements["artifact_owner"] = _machine_key(
            requirements.get("artifact_owner"),
            field=f"completion_artifact_owner:{phase_id}",
        )
    return requirements


def _runtime_binding(value: Any, *, phase_id: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise GeneAssemblyPhaseContractError(f"invalid_runtime_binding:{phase_id}")
    binding = copy.deepcopy(dict(value))
    kind = str(binding.get("kind") or "").strip()
    if kind != "workflow_target_output_scope":
        raise GeneAssemblyPhaseContractError(
            f"unsupported_runtime_binding:{phase_id}"
        )
    binding["kind"] = kind
    for field in ("context_key", "command_contract_key", "command_field"):
        binding[field] = _machine_key(
            binding.get(field), field=f"runtime_binding_{field}:{phase_id}"
        )
    binding["workspace_subdirectory"] = _machine_key(
        binding.get("workspace_subdirectory"),
        field=f"runtime_binding_workspace_subdirectory:{phase_id}",
    )
    return binding


def _auxiliary_todo_declaration(value: Any, *, index: int) -> dict[str, Any]:
    """Validate one phase-free, manifest-owned control Todo declaration."""

    if not isinstance(value, Mapping):
        raise GeneAssemblyPhaseContractError(
            f"invalid_auxiliary_todo:{index}"
        )
    declaration = copy.deepcopy(dict(value))
    required = {
        "todo_type",
        "stage",
        "stage_skill",
        "skills",
        "tools",
        "review_type",
        "expected_outputs",
        "phase_policy",
        "activation",
        "context_bindings",
        "ordering",
    }
    if set(declaration) != required:
        raise GeneAssemblyPhaseContractError(
            f"invalid_auxiliary_todo_fields:{index}"
        )
    for field in ("todo_type", "stage", "stage_skill", "review_type", "phase_policy"):
        value_text = str(declaration.get(field) or "").strip()
        if _IDENTIFIER_RE.fullmatch(value_text) is None:
            raise GeneAssemblyPhaseContractError(
                f"invalid_auxiliary_todo_{field}:{index}"
            )
        declaration[field] = value_text
    declaration["skills"] = _string_list(
        declaration.get("skills"), field=f"auxiliary_todo_skills:{index}"
    )
    if declaration["stage_skill"] not in declaration["skills"]:
        raise GeneAssemblyPhaseContractError(
            f"auxiliary_todo_stage_skill_missing:{index}"
        )
    declaration["tools"] = _string_list(
        declaration.get("tools"), field=f"auxiliary_todo_tools:{index}"
    )
    declaration["expected_outputs"] = _string_list(
        declaration.get("expected_outputs"),
        field=f"auxiliary_todo_expected_outputs:{index}",
    )
    if declaration["phase_policy"] != "control_only_no_phase":
        raise GeneAssemblyPhaseContractError(
            f"unsupported_auxiliary_todo_phase_policy:{index}"
        )
    activation = declaration.get("activation")
    if not isinstance(activation, Mapping) or set(activation) != {
        "context_flag",
        "required_value",
        "source_field",
        "source_value",
    }:
        raise GeneAssemblyPhaseContractError(
            f"invalid_auxiliary_todo_activation:{index}"
        )
    activation = copy.deepcopy(dict(activation))
    activation["context_flag"] = _machine_key(
        activation.get("context_flag"),
        field=f"auxiliary_todo_activation_context_flag:{index}",
    )
    activation["source_field"] = _machine_key(
        activation.get("source_field"),
        field=f"auxiliary_todo_activation_source_field:{index}",
    )
    if activation.get("required_value") is not True:
        raise GeneAssemblyPhaseContractError(
            f"invalid_auxiliary_todo_activation_required_value:{index}"
        )
    source_value = str(activation.get("source_value") or "").strip()
    if _IDENTIFIER_RE.fullmatch(source_value) is None:
        raise GeneAssemblyPhaseContractError(
            f"invalid_auxiliary_todo_activation_source_value:{index}"
        )
    activation["source_value"] = source_value
    declaration["activation"] = activation
    context_bindings = declaration.get("context_bindings")
    if not isinstance(context_bindings, Mapping):
        raise GeneAssemblyPhaseContractError(
            f"invalid_auxiliary_todo_context_bindings:{index}"
        )
    normalized_context = copy.deepcopy(dict(context_bindings))
    if normalized_context.get("selection_control_only") is not True:
        raise GeneAssemblyPhaseContractError(
            f"auxiliary_todo_selection_control_flag_missing:{index}"
        )
    if normalized_context.get("phase_policy") != declaration["phase_policy"]:
        raise GeneAssemblyPhaseContractError(
            f"auxiliary_todo_context_phase_policy_mismatch:{index}"
        )
    declaration["context_bindings"] = normalized_context
    ordering = declaration.get("ordering")
    if not isinstance(ordering, Mapping):
        raise GeneAssemblyPhaseContractError(
            f"invalid_auxiliary_todo_ordering:{index}"
        )
    ordering = copy.deepcopy(dict(ordering))
    if set(ordering) != {
        "after_each_target_phase_id",
        "before_phase_id",
        "minimum_completed_targets",
        "input_artifact_schema_version",
    }:
        raise GeneAssemblyPhaseContractError(
            f"invalid_auxiliary_todo_ordering_fields:{index}"
        )
    for field in ("after_each_target_phase_id", "before_phase_id"):
        phase_id = str(ordering.get(field) or "").strip()
        if _PHASE_ID_RE.fullmatch(phase_id) is None:
            raise GeneAssemblyPhaseContractError(
                f"invalid_auxiliary_todo_ordering_{field}:{index}"
            )
        ordering[field] = phase_id
    minimum = ordering.get("minimum_completed_targets")
    if isinstance(minimum, bool) or not isinstance(minimum, int) or minimum < 1:
        raise GeneAssemblyPhaseContractError(
            f"invalid_auxiliary_todo_minimum_completed_targets:{index}"
        )
    schema_version = str(ordering.get("input_artifact_schema_version") or "").strip()
    if _SCHEMA_ID_RE.fullmatch(schema_version) is None:
        raise GeneAssemblyPhaseContractError(
            f"invalid_auxiliary_todo_input_artifact_schema_version:{index}"
        )
    ordering["minimum_completed_targets"] = minimum
    ordering["input_artifact_schema_version"] = schema_version
    declaration["ordering"] = ordering
    return declaration


def _machine_key_mapping(value: Any, *, field: str) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise GeneAssemblyPhaseContractError(f"invalid_{field}")
    normalized: dict[str, str] = {}
    for raw_source, raw_target in value.items():
        source = _machine_key(raw_source, field=f"{field}_source")
        target = _machine_key(raw_target, field=f"{field}_target")
        normalized[source] = target
    return normalized


def _review_selection(value: Any, *, phase_id: str) -> dict[str, Any] | None:
    """Validate a phase-owned exact-action selection/release contract."""

    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise GeneAssemblyPhaseContractError(
            f"invalid_review_selection:{phase_id}"
        )
    selection = copy.deepcopy(dict(value))
    review_types = _string_list(
        selection.get("review_type_aliases"),
        field=f"selection_review_type_aliases:{phase_id}",
    )
    if (
        len(review_types) != len(set(review_types))
        or any(_IDENTIFIER_RE.fullmatch(item) is None for item in review_types)
    ):
        raise GeneAssemblyPhaseContractError(
            f"invalid_selection_review_type_aliases:{phase_id}"
        )
    selection["review_type_aliases"] = review_types

    raw_action = selection.get("action_binding")
    if not isinstance(raw_action, Mapping):
        raise GeneAssemblyPhaseContractError(
            f"invalid_selection_action_binding:{phase_id}"
        )
    action = copy.deepcopy(dict(raw_action))
    action_field_names = (
        "option_collection_field",
        "option_id_field",
        "option_value_field",
        "approval_effect_field",
        "selection_field",
        "selection_kind_field",
        "selection_id_field",
    )
    for field_name in action_field_names:
        action[field_name] = _machine_key(
            action.get(field_name),
            field=f"selection_action_{field_name}:{phase_id}",
        )
    for field_name in ("approval_effect_value", "selection_kind_value"):
        machine_value = str(action.get(field_name) or "").strip()
        if _IDENTIFIER_RE.fullmatch(machine_value) is None:
            raise GeneAssemblyPhaseContractError(
                f"invalid_selection_action_{field_name}:{phase_id}"
            )
        action[field_name] = machine_value
    selection["action_binding"] = action

    raw_data = selection.get("data_binding")
    if not isinstance(raw_data, Mapping):
        raise GeneAssemblyPhaseContractError(
            f"invalid_selection_data_binding:{phase_id}"
        )
    data = copy.deepcopy(dict(raw_data))
    for field_name in (
        "container_field",
        "candidate_collection_field",
        "candidate_id_field",
        "evidence_field",
    ):
        data[field_name] = _machine_key(
            data.get(field_name),
            field=f"selection_data_{field_name}:{phase_id}",
        )
    selection["data_binding"] = data

    raw_release = selection.get("release_gate")
    if not isinstance(raw_release, Mapping):
        raise GeneAssemblyPhaseContractError(
            f"invalid_selection_release_gate:{phase_id}"
        )
    release = copy.deepcopy(dict(raw_release))
    for field_name in (
        "required_evidence_boolean_field",
        "downstream_phase_boolean_field",
    ):
        release[field_name] = _machine_key(
            release.get(field_name),
            field=f"selection_release_{field_name}:{phase_id}",
        )
    release["legacy_todo_types"] = _string_list(
        release.get("legacy_todo_types", []),
        field=f"selection_release_legacy_todo_types:{phase_id}",
        allow_empty=True,
    )
    if len(release["legacy_todo_types"]) != len(
        set(release["legacy_todo_types"])
    ):
        raise GeneAssemblyPhaseContractError(
            f"duplicate_selection_release_legacy_todo_types:{phase_id}"
        )
    raw_updates = release.get("denied_todo_updates")
    if not isinstance(raw_updates, Mapping) or set(raw_updates) != (
        _DENIED_RELEASE_TODO_FIELDS
    ):
        raise GeneAssemblyPhaseContractError(
            f"invalid_selection_release_denied_todo_updates:{phase_id}"
        )
    denied_updates: dict[str, str] = {}
    for raw_key, raw_value in raw_updates.items():
        key = str(raw_key)
        machine_value = str(raw_value or "").strip()
        if _IDENTIFIER_RE.fullmatch(machine_value) is None:
            raise GeneAssemblyPhaseContractError(
                f"invalid_selection_release_denied_todo_update:{phase_id}"
            )
        denied_updates[key] = machine_value
    release["denied_todo_updates"] = denied_updates
    selection["release_gate"] = release
    return selection


def _selection_recipient(value: Any, *, phase_id: str) -> dict[str, Any] | None:
    """Validate a generic projection from a reviewed record into Todo context."""

    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise GeneAssemblyPhaseContractError(
            f"invalid_selection_recipient:{phase_id}"
        )
    recipient = copy.deepcopy(dict(value))
    source_phase_id = str(recipient.get("source_phase_id") or "").strip()
    if _PHASE_ID_RE.fullmatch(source_phase_id) is None:
        raise GeneAssemblyPhaseContractError(
            f"invalid_selection_recipient_source_phase:{phase_id}"
        )
    recipient["source_phase_id"] = source_phase_id
    recipient["required_true_context_fields"] = [
        _machine_key(
            item,
            field=f"selection_recipient_required_context_field:{phase_id}",
        )
        for item in _string_list(
            recipient.get("required_true_context_fields", []),
            field=f"selection_recipient_required_true_context_fields:{phase_id}",
            allow_empty=True,
        )
    ]
    if len(recipient["required_true_context_fields"]) != len(
        set(recipient["required_true_context_fields"])
    ):
        raise GeneAssemblyPhaseContractError(
            f"duplicate_selection_recipient_required_context_field:{phase_id}"
        )

    context_bindings = _machine_key_mapping(
        recipient.get("context_bindings"),
        field=f"selection_recipient_context_bindings:{phase_id}",
    )
    if set(context_bindings) != _SELECTION_CONTEXT_SOURCES:
        raise GeneAssemblyPhaseContractError(
            f"invalid_selection_recipient_context_sources:{phase_id}"
        )
    recipient["context_bindings"] = context_bindings
    recipient["selected_record_object_field_bindings"] = _machine_key_mapping(
        recipient.get("selected_record_object_field_bindings", {}),
        field=(
            f"selection_recipient_selected_record_object_field_bindings:{phase_id}"
        ),
    )
    recipient["evidence_boolean_field_bindings"] = _machine_key_mapping(
        recipient.get("evidence_boolean_field_bindings", {}),
        field=f"selection_recipient_evidence_boolean_field_bindings:{phase_id}",
    )
    target_fields = list(context_bindings.values()) + list(
        recipient["selected_record_object_field_bindings"].values()
    ) + list(recipient["evidence_boolean_field_bindings"].values())
    if len(target_fields) != len(set(target_fields)):
        raise GeneAssemblyPhaseContractError(
            f"duplicate_selection_recipient_context_target:{phase_id}"
        )
    return recipient


def validate_gene_assembly_phase_contract(payload: Any) -> dict[str, Any]:
    """Validate and normalize one decoded phase-contract manifest.

    Display-copy keys are rejected deliberately: adding canned plan prose to
    this machine manifest would reintroduce the runtime preset this boundary is
    designed to remove.
    """

    if not isinstance(payload, Mapping):
        raise GeneAssemblyPhaseContractError("manifest_not_object")
    manifest = copy.deepcopy(dict(payload))
    if manifest.get("schema_version") != GENE_ASSEMBLY_PHASE_CONTRACT_SCHEMA:
        raise GeneAssemblyPhaseContractError("unsupported_schema_version")
    if manifest.get("workflow") != "gene-assembly-workflow":
        raise GeneAssemblyPhaseContractError("workflow_mismatch")
    _reject_display_copy(manifest.get("phases"), path=("phases",))

    default_tools = _string_list(
        manifest.get("default_tools"), field="default_tools"
    )
    if len(default_tools) != len(set(default_tools)):
        raise GeneAssemblyPhaseContractError("duplicate_default_tools")

    raw_planner_binding = manifest.get("planner_binding")
    if not isinstance(raw_planner_binding, Mapping):
        raise GeneAssemblyPhaseContractError("planner_binding_missing")
    planner_binding = copy.deepcopy(dict(raw_planner_binding))
    if planner_binding.get("schema_version") != GENE_ASSEMBLY_PLANNER_BINDING_SCHEMA:
        raise GeneAssemblyPhaseContractError("unsupported_planner_binding_schema")
    try:
        required_planning_documents = validate_required_planning_documents(
            planner_binding.get("required_planning_documents"),
            skill_dir=_GENE_ASSEMBLY_SKILL_DIR,
            field="planner_required_planning_documents",
        )
    except SkillPlanningDocumentsError as exc:
        raise GeneAssemblyPhaseContractError(str(exc)) from exc
    runtime_owned_fields = _string_list(
        planner_binding.get("runtime_owned_fields"),
        field="planner_runtime_owned_fields",
    )
    if len(runtime_owned_fields) != len(set(runtime_owned_fields)):
        raise GeneAssemblyPhaseContractError("duplicate_planner_runtime_owned_fields")
    semantic_context = planner_binding.get("semantic_context")
    phase_selection = planner_binding.get("phase_selection")
    auxiliary_todos = planner_binding.get("auxiliary_todos", [])
    cross_workflow = planner_binding.get("cross_workflow_controller")
    route_requirements = planner_binding.get("route_requirements")
    if not isinstance(semantic_context, Mapping):
        raise GeneAssemblyPhaseContractError("invalid_planner_semantic_context")
    if not isinstance(phase_selection, Mapping):
        raise GeneAssemblyPhaseContractError("invalid_planner_phase_selection")
    if not isinstance(auxiliary_todos, list):
        raise GeneAssemblyPhaseContractError("invalid_planner_auxiliary_todos")
    if not isinstance(cross_workflow, Mapping):
        raise GeneAssemblyPhaseContractError("invalid_cross_workflow_controller")
    if not isinstance(route_requirements, list):
        raise GeneAssemblyPhaseContractError("invalid_planner_route_requirements")
    semantic_context = copy.deepcopy(dict(semantic_context))
    target_fields = _string_list(
        semantic_context.get("target_fields"),
        field="planner_target_fields",
    )
    allowed_scopes = _string_list(
        semantic_context.get("allowed_workflow_scopes"),
        field="planner_allowed_workflow_scopes",
    )
    allowed_modes = _string_list(
        semantic_context.get("allowed_assembly_modes"),
        field="planner_allowed_assembly_modes",
    )
    for field in (
        "workflow_scope_field",
        "workflow_scope_source_field",
        "assembly_mode_field",
        "assembly_mode_source_field",
        "construct_type_field",
    ):
        semantic_context[field] = _machine_key(
            semantic_context.get(field), field=f"planner_{field}"
        )
    allowed_construct_types = _string_list(
        semantic_context.get("allowed_construct_types"),
        field="planner_allowed_construct_types",
    )
    if len(allowed_construct_types) != len(set(allowed_construct_types)):
        raise GeneAssemblyPhaseContractError(
            "duplicate_planner_allowed_construct_types"
        )
    raw_dimensions = semantic_context.get("semantic_dimensions")
    if not isinstance(raw_dimensions, Mapping):
        raise GeneAssemblyPhaseContractError("invalid_planner_semantic_dimensions")
    semantic_dimensions = {
        str(dimension_id): _semantic_dimension(
            declaration,
            dimension_id=str(dimension_id),
        )
        for dimension_id, declaration in raw_dimensions.items()
    }
    expected_dimensions = {
        "workflow_scope": (
            semantic_context["workflow_scope_field"],
            allowed_scopes,
            semantic_context["workflow_scope_source_field"],
        ),
        "assembly_mode": (
            semantic_context["assembly_mode_field"],
            allowed_modes,
            semantic_context["assembly_mode_source_field"],
        ),
        "construct_type": (
            semantic_context["construct_type_field"],
            allowed_construct_types,
            None,
        ),
    }
    if set(semantic_dimensions) != set(expected_dimensions):
        raise GeneAssemblyPhaseContractError(
            "invalid_planner_semantic_dimension_ids"
        )
    for dimension_id, (context_field, values, source_field) in (
        expected_dimensions.items()
    ):
        dimension = semantic_dimensions[dimension_id]
        if (
            dimension["context_field"] != context_field
            or dimension["allowed_values"] != values
            or dimension.get("source_field") != source_field
        ):
            raise GeneAssemblyPhaseContractError(
                f"planner_semantic_dimension_mismatch:{dimension_id}"
            )
    semantic_context["target_fields"] = target_fields
    semantic_context["allowed_workflow_scopes"] = allowed_scopes
    semantic_context["allowed_assembly_modes"] = allowed_modes
    semantic_context["allowed_construct_types"] = allowed_construct_types
    semantic_context["semantic_dimensions"] = semantic_dimensions
    ordinary_keys = _string_list(
        semantic_context.get("ordinary_question_context_keys", []),
        field="planner_ordinary_question_context_keys",
        allow_empty=True,
    )
    protected_keys = {
        str(dimension.get(field) or "")
        for dimension in semantic_dimensions.values()
        for field in ("context_field", "source_field")
    }
    if len(ordinary_keys) != len(set(ordinary_keys)) or set(ordinary_keys) & protected_keys:
        raise GeneAssemblyPhaseContractError("invalid_planner_ordinary_question_context_keys")
    semantic_context["ordinary_question_context_keys"] = ordinary_keys
    if semantic_context.get("single_target_todo_inheritance") is not True:
        raise GeneAssemblyPhaseContractError(
            "invalid_planner_single_target_todo_inheritance"
        )
    if (
        semantic_context.get("multi_target_todo_policy")
        != "exactly_one_explicit_target"
    ):
        raise GeneAssemblyPhaseContractError(
            "invalid_planner_multi_target_todo_policy"
        )
    phase_selection = copy.deepcopy(dict(phase_selection))
    if phase_selection.get("policy") != "exactly_one_manifest_phase_per_todo":
        raise GeneAssemblyPhaseContractError("invalid_planner_phase_policy")
    if phase_selection.get("combine_distinct_phases") is not False:
        raise GeneAssemblyPhaseContractError("invalid_planner_phase_combination_policy")
    phase_selection["disambiguation_field"] = _machine_key(
        phase_selection.get("disambiguation_field"),
        field="planner_phase_disambiguation_field",
    )
    normalized_auxiliary_todos = [
        _auxiliary_todo_declaration(item, index=index)
        for index, item in enumerate(auxiliary_todos)
    ]
    auxiliary_todo_types = [item["todo_type"] for item in normalized_auxiliary_todos]
    if len(auxiliary_todo_types) != len(set(auxiliary_todo_types)):
        raise GeneAssemblyPhaseContractError(
            "duplicate_planner_auxiliary_todo_type"
        )
    cross_workflow = copy.deepcopy(dict(cross_workflow))
    for field in (
        "workflow",
        "entry_contract_path",
        "gene_plan_terminal_phase_id",
        "materialization_policy",
    ):
        if not isinstance(cross_workflow.get(field), str) or not str(
            cross_workflow[field]
        ).strip():
            raise GeneAssemblyPhaseContractError(
                f"invalid_cross_workflow_controller_{field}"
            )
        cross_workflow[field] = str(cross_workflow[field]).strip()
    normalized_route_requirements: list[dict[str, Any]] = []
    for index, raw_requirement in enumerate(route_requirements):
        if not isinstance(raw_requirement, Mapping):
            raise GeneAssemblyPhaseContractError(
                f"invalid_planner_route_requirement:{index}"
            )
        requirement = copy.deepcopy(dict(raw_requirement))
        requirement["when"] = _context_equals(
            requirement.get("when"),
            field=f"planner_route_requirement_when:{index}",
        )
        requirement["required_phase_ids"] = _string_list(
            requirement.get("required_phase_ids"),
            field=f"planner_route_requirement_phases:{index}",
        )
        if len(requirement["required_phase_ids"]) != len(
            set(requirement["required_phase_ids"])
        ):
            raise GeneAssemblyPhaseContractError(
                f"duplicate_planner_route_requirement_phase:{index}"
            )
        exact_ordered_phase_ids = _string_list(
            requirement.get("exact_ordered_phase_ids", []),
            field=f"planner_route_requirement_exact_order:{index}",
            allow_empty=True,
        )
        if len(exact_ordered_phase_ids) != len(set(exact_ordered_phase_ids)):
            raise GeneAssemblyPhaseContractError(
                f"duplicate_planner_route_requirement_exact_phase:{index}"
            )
        if exact_ordered_phase_ids and exact_ordered_phase_ids != requirement[
            "required_phase_ids"
        ]:
            raise GeneAssemblyPhaseContractError(
                f"planner_route_requirement_exact_mismatch:{index}"
            )
        requirement["exact_ordered_phase_ids"] = exact_ordered_phase_ids
        normalized_route_requirements.append(requirement)
    planner_binding["required_planning_documents"] = required_planning_documents
    planner_binding["runtime_owned_fields"] = runtime_owned_fields
    planner_binding["semantic_context"] = semantic_context
    planner_binding["phase_selection"] = phase_selection
    planner_binding["auxiliary_todos"] = normalized_auxiliary_todos
    planner_binding["cross_workflow_controller"] = cross_workflow
    planner_binding["route_requirements"] = normalized_route_requirements

    raw_phases = manifest.get("phases")
    if not isinstance(raw_phases, Mapping) or not raw_phases:
        raise GeneAssemblyPhaseContractError("phases_missing")

    phases: dict[str, dict[str, Any]] = {}
    for raw_phase_id, raw_phase in raw_phases.items():
        phase_id = str(raw_phase_id or "").strip()
        if _PHASE_ID_RE.fullmatch(phase_id) is None:
            raise GeneAssemblyPhaseContractError("invalid_phase_id")
        if not isinstance(raw_phase, Mapping):
            raise GeneAssemblyPhaseContractError(f"phase_not_object:{phase_id}")
        phase = copy.deepcopy(dict(raw_phase))
        for field in ("stage_skill", "todo_type", "stage"):
            value = str(phase.get(field) or "").strip()
            if _IDENTIFIER_RE.fullmatch(value) is None:
                raise GeneAssemblyPhaseContractError(
                    f"invalid_{field}:{phase_id}"
                )
            phase[field] = value
        phase["phase_id"] = phase_id

        skills = _string_list(phase.get("skills"), field=f"skills:{phase_id}")
        if phase["stage_skill"] not in skills or len(skills) != len(set(skills)):
            raise GeneAssemblyPhaseContractError(f"invalid_skills:{phase_id}")
        phase["skills"] = skills

        phase_tools = phase.get("tools", default_tools)
        tools = _string_list(phase_tools, field=f"tools:{phase_id}")
        if len(tools) != len(set(tools)):
            raise GeneAssemblyPhaseContractError(f"duplicate_tools:{phase_id}")
        phase["tools"] = tools

        expected_outputs = _string_list(
            phase.get("expected_outputs"),
            field=f"expected_outputs:{phase_id}",
        )
        if len(expected_outputs) != len(set(expected_outputs)):
            raise GeneAssemblyPhaseContractError(
                f"duplicate_expected_outputs:{phase_id}"
            )
        phase["expected_outputs"] = expected_outputs

        review_type = phase.get("review_type")
        if review_type is not None:
            review_type = str(review_type).strip()
            if _IDENTIFIER_RE.fullmatch(review_type) is None:
                raise GeneAssemblyPhaseContractError(
                    f"invalid_review_type:{phase_id}"
                )
        phase["review_type"] = review_type

        context_bindings = phase.get("context_bindings", {})
        command_contracts = phase.get("command_contracts", {})
        if not isinstance(context_bindings, Mapping):
            raise GeneAssemblyPhaseContractError(
                f"invalid_context_bindings:{phase_id}"
            )
        if not isinstance(command_contracts, Mapping):
            raise GeneAssemblyPhaseContractError(
                f"invalid_command_contracts:{phase_id}"
            )
        normalized_command_contracts: dict[str, dict[str, Any]] = {}
        for key, value in command_contracts.items():
            if _IDENTIFIER_RE.fullmatch(str(key or "")) is None or not isinstance(
                value, Mapping
            ):
                raise GeneAssemblyPhaseContractError(
                    f"invalid_command_contract:{phase_id}"
                )
            command_contract = copy.deepcopy(dict(value))
            upload_route = command_contract.get("uploaded_input_route")
            if upload_route is not None:
                # Uploaded bytes enter the existing identity-confirmation
                # protocol, not public DNA discovery. This closed declaration
                # does not select an inventory row or approve any sequence.
                expected_upload_route = {
                    "source_route": "uploaded_inventory",
                    "sequence_phase_role": "uploaded_identity",
                    "sequence_resolution_mode": "legacy",
                    "canonical_entrypoint_order": ["resolve_multisource_identity.py"],
                }
                if (
                    phase_id != "sequence-identity:multisource"
                    or upload_route != expected_upload_route
                    or "resolve_multisource_identity.py" not in command_contract.get("canonical_entrypoint_order", [])
                ):
                    raise GeneAssemblyPhaseContractError(
                        f"invalid_uploaded_input_route:{phase_id}"
                    )
            conditional_skips = command_contract.get(
                "conditional_entrypoint_skips"
            )
            if conditional_skips is not None:
                canonical_order = _string_list(
                    command_contract.get("canonical_entrypoint_order"),
                    field=f"canonical_entrypoint_order:{phase_id}",
                )
                if len(canonical_order) != len(set(canonical_order)):
                    raise GeneAssemblyPhaseContractError(
                        f"duplicate_canonical_entrypoint:{phase_id}"
                    )
                if not isinstance(conditional_skips, list) or not conditional_skips:
                    raise GeneAssemblyPhaseContractError(
                        f"invalid_conditional_entrypoint_skips:{phase_id}"
                    )
                normalized_skips: list[dict[str, Any]] = []
                skipped_entrypoints: set[str] = set()
                for index, raw_skip in enumerate(conditional_skips):
                    if not isinstance(raw_skip, Mapping) or set(raw_skip) != {
                        "entrypoint",
                        "when_context_equals",
                    }:
                        raise GeneAssemblyPhaseContractError(
                            f"invalid_conditional_entrypoint_skip:{phase_id}:{index}"
                        )
                    entrypoint = str(raw_skip.get("entrypoint") or "").strip()
                    if (
                        not entrypoint.endswith(".py")
                        or Path(entrypoint).name != entrypoint
                        or canonical_order.count(entrypoint) != 1
                        or entrypoint in skipped_entrypoints
                    ):
                        raise GeneAssemblyPhaseContractError(
                            f"invalid_conditional_entrypoint:{phase_id}:{index}"
                        )
                    condition = _context_equals(
                        raw_skip.get("when_context_equals"),
                        field=(
                            "conditional_entrypoint_skip_context:"
                            f"{phase_id}:{index}"
                        ),
                    )
                    if not condition:
                        raise GeneAssemblyPhaseContractError(
                            f"empty_conditional_entrypoint_skip:{phase_id}:{index}"
                        )
                    skipped_entrypoints.add(entrypoint)
                    normalized_skips.append(
                        {
                            "entrypoint": entrypoint,
                            "when_context_equals": condition,
                        }
                    )
                if len(skipped_entrypoints) >= len(canonical_order):
                    raise GeneAssemblyPhaseContractError(
                        f"conditional_entrypoint_skip_exhausts_route:{phase_id}"
                    )
                command_contract["canonical_entrypoint_order"] = canonical_order
                command_contract["conditional_entrypoint_skips"] = normalized_skips
            normalized_command_contracts[str(key)] = command_contract
        phase["context_bindings"] = copy.deepcopy(dict(context_bindings))
        phase["command_contracts"] = normalized_command_contracts

        legacy_todo_types = _string_list(
            phase.get("legacy_todo_types", []),
            field=f"legacy_todo_types:{phase_id}",
            allow_empty=True,
        )
        if len(legacy_todo_types) != len(set(legacy_todo_types)):
            raise GeneAssemblyPhaseContractError(
                f"duplicate_legacy_todo_types:{phase_id}"
            )
        phase["legacy_todo_types"] = legacy_todo_types

        raw_dependencies = phase.get("activation_dependencies", [])
        if not isinstance(raw_dependencies, list):
            raise GeneAssemblyPhaseContractError(
                f"invalid_activation_dependencies:{phase_id}"
            )
        dependencies = [
            _activation_dependency(value, phase_id=phase_id)
            for value in raw_dependencies
        ]
        dependency_phases = [item["phase_id"] for item in dependencies]
        if len(dependency_phases) != len(set(dependency_phases)):
            raise GeneAssemblyPhaseContractError(
                f"duplicate_activation_dependency:{phase_id}"
            )
        phase["activation_dependencies"] = dependencies

        raw_runtime_bindings = phase.get("runtime_bindings", [])
        if not isinstance(raw_runtime_bindings, list):
            raise GeneAssemblyPhaseContractError(
                f"invalid_runtime_bindings:{phase_id}"
            )
        phase["runtime_bindings"] = [
            _runtime_binding(value, phase_id=phase_id)
            for value in raw_runtime_bindings
        ]
        phase["completion_requirements"] = _completion_requirements(
            phase.get("completion_requirements"), phase_id=phase_id
        )
        phase["review_selection"] = _review_selection(
            phase.get("review_selection"), phase_id=phase_id
        )
        phase["selection_recipient"] = _selection_recipient(
            phase.get("selection_recipient"), phase_id=phase_id
        )
        phases[phase_id] = phase

    known_phase_ids = set(phases)
    for index, auxiliary in enumerate(normalized_auxiliary_todos):
        ordering = auxiliary["ordering"]
        after_phase = ordering["after_each_target_phase_id"]
        before_phase = ordering["before_phase_id"]
        if after_phase not in known_phase_ids or before_phase not in known_phase_ids:
            raise GeneAssemblyPhaseContractError(
                f"unknown_auxiliary_todo_ordering_phase:{index}"
            )
        for route_index, requirement in enumerate(normalized_route_requirements):
            ordered = requirement.get("exact_ordered_phase_ids") or []
            if after_phase in ordered and before_phase in ordered and (
                ordered.index(after_phase) >= ordered.index(before_phase)
            ):
                raise GeneAssemblyPhaseContractError(
                    "invalid_auxiliary_todo_route_order:"
                    f"{index}:{route_index}"
                )
    legacy_owners: dict[str, str] = {}
    selection_review_type_owners: dict[str, str] = {}
    for phase_id, phase in phases.items():
        for dependency in phase["activation_dependencies"]:
            if dependency["phase_id"] not in known_phase_ids:
                raise GeneAssemblyPhaseContractError(
                    f"unknown_dependency_phase:{phase_id}"
                )
            command_binding = dependency.get("command_binding")
            if isinstance(command_binding, Mapping) and command_binding[
                "contract_key"
            ] not in phase["command_contracts"]:
                raise GeneAssemblyPhaseContractError(
                    f"unknown_dependency_command_contract:{phase_id}"
                )
        for binding in phase["runtime_bindings"]:
            if binding["command_contract_key"] not in phase["command_contracts"]:
                raise GeneAssemblyPhaseContractError(
                    f"unknown_runtime_command_contract:{phase_id}"
                )
        for todo_type in phase["legacy_todo_types"]:
            previous = legacy_owners.setdefault(todo_type, phase_id)
            if previous != phase_id:
                raise GeneAssemblyPhaseContractError(
                    f"ambiguous_legacy_todo_type:{todo_type}"
                )
        selection = phase.get("review_selection")
        if isinstance(selection, Mapping):
            if phase.get("review_type") not in selection["review_type_aliases"]:
                raise GeneAssemblyPhaseContractError(
                    f"selection_missing_canonical_review_type:{phase_id}"
                )
            downstream_flag = selection["release_gate"][
                "downstream_phase_boolean_field"
            ]
            if any(
                downstream_flag in candidate
                and not isinstance(candidate[downstream_flag], bool)
                for candidate in phases.values()
            ):
                raise GeneAssemblyPhaseContractError(
                    f"selection_release_downstream_flag_not_boolean:{phase_id}"
                )
            if not any(
                candidate.get(downstream_flag) is True
                for candidate in phases.values()
            ):
                raise GeneAssemblyPhaseContractError(
                    f"selection_release_downstream_flag_unused:{phase_id}"
                )
            for review_type in selection["review_type_aliases"]:
                previous = selection_review_type_owners.setdefault(
                    review_type, phase_id
                )
                if previous != phase_id:
                    raise GeneAssemblyPhaseContractError(
                        f"ambiguous_selection_review_type:{review_type}"
                    )
        recipient = phase.get("selection_recipient")
        if isinstance(recipient, Mapping):
            source_phase_id = recipient["source_phase_id"]
            if source_phase_id not in phases:
                raise GeneAssemblyPhaseContractError(
                    f"unknown_selection_source_phase:{phase_id}"
                )
            if not isinstance(
                phases[source_phase_id].get("review_selection"), Mapping
            ):
                raise GeneAssemblyPhaseContractError(
                    f"selection_source_contract_missing:{phase_id}"
                )

    manifest["default_tools"] = default_tools
    if cross_workflow["gene_plan_terminal_phase_id"] not in phases:
        raise GeneAssemblyPhaseContractError(
            "unknown_cross_workflow_terminal_phase"
        )
    for index, requirement in enumerate(normalized_route_requirements):
        unknown = (
            set(requirement["required_phase_ids"])
            | set(requirement.get("exact_ordered_phase_ids") or [])
        ) - set(phases)
        if unknown:
            raise GeneAssemblyPhaseContractError(
                f"unknown_planner_route_requirement_phase:{index}"
            )
    manifest["planner_binding"] = planner_binding
    manifest["phases"] = phases
    return manifest


@lru_cache(maxsize=1)
def _load_gene_assembly_phase_contract_cached() -> dict[str, Any]:
    try:
        raw_bytes = GENE_ASSEMBLY_PHASE_CONTRACT_PATH.read_bytes()
        decoded = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeError, TypeError, ValueError) as exc:
        raise GeneAssemblyPhaseContractError("phase_contract_unavailable") from exc
    manifest = validate_gene_assembly_phase_contract(decoded)
    manifest["contract_sha256"] = "sha256:" + hashlib.sha256(raw_bytes).hexdigest()
    return manifest


def load_gene_assembly_phase_contract() -> dict[str, Any]:
    """Return a defensive copy of the validated installed manifest."""

    return copy.deepcopy(_load_gene_assembly_phase_contract_cached())


def gene_assembly_phase_contract(phase_id: str) -> dict[str, Any] | None:
    """Return one phase binding, or ``None`` for a non-contract phase id."""

    manifest = _load_gene_assembly_phase_contract_cached()
    phase = manifest["phases"].get(str(phase_id or "").strip())
    return copy.deepcopy(phase) if isinstance(phase, Mapping) else None


def _uploaded_identity_input_is_bound(source: Mapping[str, Any]) -> bool:
    path = source.get("input_inventory_path")
    return bool(
        isinstance(path, str) and path.startswith("/home/user/bucket/")
        and not path.startswith("/home/user/bucket/uploads/")
        and all(part not in {"", ".", ".."} for part in path.removeprefix("/home/user/bucket/").split("/"))
        and re.fullmatch(r"sha256:[0-9a-f]{64}", str(source.get("input_inventory_sha256") or ""))
        and isinstance(source.get("input_inventory_id"), str)
        and source["input_inventory_id"].strip()
    )


def gene_assembly_phase_context_bindings(
    phase_id: str, *, context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Project the installed phase defaults for a verified input source route."""

    phase = gene_assembly_phase_contract(phase_id)
    if phase is None:
        return {}
    bindings = copy.deepcopy(dict(phase.get("context_bindings") or {}))
    source = context if isinstance(context, Mapping) else {}
    for command in (phase.get("command_contracts") or {}).values():
        route = command.get("uploaded_input_route")
        if (
            isinstance(route, Mapping)
            and source.get("sequence_source_route") == route["source_route"]
            and _uploaded_identity_input_is_bound(source)
        ):
            bindings.update({
                "sequence_phase_role": route["sequence_phase_role"],
                "sequence_resolution_mode": route["sequence_resolution_mode"],
            })
    return bindings


def gene_assembly_phase_entrypoint_order(
    phase_id: str,
    *,
    context: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Return the manifest route after applying typed context conditions.

    Conditional skips are control-plane declarations, not scientific choices.
    They allow one phase to omit an inapplicable discovery producer only when
    an already-persisted typed authority route says that producer is not part
    of this execution (for example, a server-verified exact vector upload).
    """

    phase = gene_assembly_phase_contract(phase_id)
    if not isinstance(phase, Mapping):
        return ()
    declared = [
        contract
        for contract in (phase.get("command_contracts") or {}).values()
        if isinstance(contract, Mapping)
        and isinstance(contract.get("canonical_entrypoint_order"), list)
    ]
    if len(declared) != 1:
        return ()
    contract = declared[0]
    names = tuple(
        str(item or "").strip()
        for item in contract.get("canonical_entrypoint_order") or []
    )
    if (
        not names
        or any(
            not name.endswith(".py") or Path(name).name != name
            for name in names
        )
        or len(names) != len(set(names))
    ):
        raise GeneAssemblyPhaseContractError(
            f"invalid_canonical_entrypoint_order:{phase_id}"
        )

    effective_context = context if isinstance(context, Mapping) else {}
    upload_route = contract.get("uploaded_input_route")
    if (
        isinstance(upload_route, Mapping)
        and effective_context.get("sequence_source_route") == upload_route["source_route"]
        and effective_context.get("sequence_phase_role") == upload_route["sequence_phase_role"]
        and effective_context.get("sequence_resolution_mode") == upload_route["sequence_resolution_mode"]
    ):
        if not _uploaded_identity_input_is_bound(effective_context):
            raise GeneAssemblyPhaseContractError("uploaded_identity_input_binding_missing")
        return tuple(upload_route["canonical_entrypoint_order"])
    skipped = {
        str(item.get("entrypoint") or "").strip()
        for item in contract.get("conditional_entrypoint_skips") or []
        if isinstance(item, Mapping)
        and isinstance(item.get("when_context_equals"), Mapping)
        and all(
            effective_context.get(str(key)) == expected
            for key, expected in item["when_context_equals"].items()
        )
    }
    route = tuple(name for name in names if name not in skipped)
    if not route:
        raise GeneAssemblyPhaseContractError(
            f"conditional_entrypoint_skip_exhausts_route:{phase_id}"
        )
    return route


def gene_assembly_phase_contract_for_skills(
    skill_names: list[str] | tuple[str, ...] | set[str],
) -> dict[str, Any] | None:
    """Return the one phase uniquely selected by installed node Skills.

    The planner selects scientific capabilities. The runtime may translate that
    explicit selection into machine phase coordinates, but it must not guess
    when a Skill participates in more than one phase. Callers can disambiguate
    those cases with an explicit manifest-backed ``phase_id``.
    """

    selected = {
        str(item or "").strip()
        for item in skill_names
        if str(item or "").strip()
    }
    if not selected:
        return None

    matches = gene_assembly_phase_contracts_for_skills(selected)
    return copy.deepcopy(matches[0]) if len(matches) == 1 else None


def gene_assembly_phase_contracts_for_skills(
    skill_names: list[str] | tuple[str, ...] | set[str],
) -> list[dict[str, Any]]:
    """Return every manifest phase selected by at least one explicit Skill."""

    selected = {
        str(item or "").strip()
        for item in skill_names
        if str(item or "").strip()
    }
    if not selected:
        return []

    matches: list[dict[str, Any]] = []
    for phase in _load_gene_assembly_phase_contract_cached()["phases"].values():
        declared = {
            str(phase.get("stage_skill") or "").strip(),
            *(str(item or "").strip() for item in phase.get("skills") or []),
        }
        if selected & declared:
            matches.append(phase)
    return copy.deepcopy(matches)


def gene_assembly_planner_contract_context() -> dict[str, Any]:
    """Project the Skill-owned machine bindings needed by the Planner.

    Command contracts stay out of the prompt projection. The model receives only
    ownership rules and the exact phase-to-Skill coordinates needed to author one
    unambiguous Todo per selected phase.
    """

    manifest = _load_gene_assembly_phase_contract_cached()
    return {
        "schema_version": GENE_ASSEMBLY_PLANNER_BINDING_SCHEMA,
        "workflow": manifest["workflow"],
        "contract_ref": {
            "path": GENE_ASSEMBLY_PHASE_CONTRACT_PATH.relative_to(
                _REPO_ROOT
            ).as_posix(),
            "sha256": manifest["contract_sha256"],
        },
        "planner_binding": copy.deepcopy(manifest["planner_binding"]),
        "phases": [
            {
                "phase_id": phase["phase_id"],
                "stage_skill": phase["stage_skill"],
                "skills": list(phase["skills"]),
                "todo_type": phase["todo_type"],
                "stage": phase["stage"],
                "review_type": phase["review_type"],
                "expected_outputs": list(phase["expected_outputs"]),
            }
            for phase in manifest["phases"].values()
        ],
    }


def gene_assembly_phase_contract_identity() -> dict[str, str]:
    """Return the immutable manifest binding persisted on materialized Todos."""

    manifest = _load_gene_assembly_phase_contract_cached()
    return {
        "schema_version": str(manifest["schema_version"]),
        "contract_sha256": str(manifest["contract_sha256"]),
        "contract_path": "skills/gene-assembly-workflow/contracts/phases.v1.json",
    }


__all__ = [
    "GENE_ASSEMBLY_PHASE_CONTRACT_PATH",
    "GENE_ASSEMBLY_PHASE_CONTRACT_SCHEMA",
    "GENE_ASSEMBLY_PLANNER_BINDING_SCHEMA",
    "GeneAssemblyPhaseContractError",
    "gene_assembly_phase_contract",
    "gene_assembly_phase_context_bindings",
    "gene_assembly_phase_entrypoint_order",
    "gene_assembly_phase_contract_for_skills",
    "gene_assembly_phase_contracts_for_skills",
    "gene_assembly_phase_contract_identity",
    "gene_assembly_planner_contract_context",
    "load_gene_assembly_phase_contract",
    "validate_gene_assembly_phase_contract",
]
