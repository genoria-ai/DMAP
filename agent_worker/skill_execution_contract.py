"""Load executor boundaries declared by installed Skills.

The controller knows the platform tool vocabulary, but it must not keep a
skill-name table that decides how a particular capability executes.  Each Skill
may therefore publish ``contracts/execution.v1.json``.  This module validates
that versioned declaration, including any exact provider-owned interactions an
orchestration Skill may surface, and returns path-plus-SHA bindings suitable for
planner and executor provenance.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Mapping

from agent_worker.skill_manager import skill_manager
from agent_worker.skill_outcome_contract import load_skill_outcome_contract


_REPO_ROOT = Path(__file__).resolve().parents[1]
_SKILLS_ROOT = _REPO_ROOT / "skills"
_SCHEMA_VERSION = "skill_execution_contract.v1"
_BOUNDARIES = {"extend_declared", "exact"}
_TOOL_ID = re.compile(r"^[a-z][a-z0-9_]{1,127}$")
_SKILL_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_CLI_OPTION = re.compile(r"^--[a-z0-9][a-z0-9-]{0,127}$")
_ROLE_ID = re.compile(r"^[a-z][a-z0-9_]{0,127}$")
_INTERACTION_ID = re.compile(r"^[a-z][a-z0-9_.-]{2,127}$")
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_SHELL_POLICIES = {"strict", "literal_quotes"}
_COMMAND_ACTIVATIONS = {
    "assigned",
    "stage_skill",
    "standalone_sequence_search",
}
_ENTRYPOINT_SCOPES = {"exclusive", "shared"}
_INTERACTION_CONTRACT_SCHEMA = "skill_interaction_contract.v1"
_STANDALONE_POSITIVE_EVIDENCE = {
    "sequence_bearing",
    "structured_search_result",
}
_STANDALONE_ZERO_RESULTS = {
    "continue",
    "complete_no_match",
}


class SkillExecutionContractError(ValueError):
    """An installed Skill execution declaration is malformed or inconsistent."""


def _standalone_completion_policy(
    value: Any,
    *,
    field: str,
) -> dict[str, str] | None:
    """Validate one entrypoint's declared standalone completion evidence."""

    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) != {
        "positive_evidence",
        "zero_result",
    }:
        raise SkillExecutionContractError(
            f"{field} must contain exactly positive_evidence and zero_result"
        )
    positive_evidence = str(value.get("positive_evidence") or "").strip()
    zero_result = str(value.get("zero_result") or "").strip()
    if positive_evidence not in _STANDALONE_POSITIVE_EVIDENCE:
        raise SkillExecutionContractError(
            f"{field}.positive_evidence is unsupported"
        )
    if zero_result not in _STANDALONE_ZERO_RESULTS:
        raise SkillExecutionContractError(f"{field}.zero_result is unsupported")
    return {
        "positive_evidence": positive_evidence,
        "zero_result": zero_result,
    }


def standalone_sequence_search_mode_is_declared(
    todo: Mapping[str, Any],
) -> bool:
    """Recognize a Todo that claims the standalone search runtime mode."""

    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    todo_type = str(
        todo.get("todo_type") or context.get("todo_type") or ""
    ).strip()
    if todo_type != "sequence_search":
        return False
    if not all(
        context.get(field) is True
        for field in (
            "read_only",
            "search_only",
            "no_expert_review",
            "skip_plan_review",
            "stop_after_search",
        )
    ):
        return False
    return not any(
        str(todo.get(field) or context.get(field) or "").strip()
        for field in (
            "workflow",
            "workflow_instance_id",
            "phase_id",
            "phase_name",
            "stage",
            "stage_skill",
            "review_type",
        )
    )


def _standalone_requested_sequence_accessions(
    todo: Mapping[str, Any],
) -> list[str]:
    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    values: list[str] = []
    for source in (todo, context):
        scalar = source.get("requested_sequence_accession")
        if isinstance(scalar, str) and scalar.strip():
            value = scalar.strip()
            if value not in values:
                values.append(value)
        plural = source.get("requested_sequence_accessions")
        if isinstance(plural, (list, tuple, set)):
            for raw in plural:
                value = str(raw or "").strip()
                if value and value not in values:
                    values.append(value)
    return values


def _standalone_todo_scalar(
    todo: Mapping[str, Any],
    field: str,
) -> str | None:
    """Return one unambiguous immutable Todo scalar for contract matching."""

    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    values = [
        str(value).strip()
        for value in (todo.get(field), context.get(field))
        if isinstance(value, str)
        and value.strip()
        and not any(character in value for character in "\r\n\x00")
    ]
    unique = list(dict.fromkeys(values))
    return unique[0] if len(unique) == 1 else None


def standalone_sequence_search_entrypoints_for_todo(
    command_contract: Mapping[str, Any],
    *,
    todo: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Return completion entrypoints that bind every immutable search input.

    The target and an optional exact accession must be copied by the same
    canonical entrypoint.  Splitting those bindings across provider scripts
    would let a generic name search masquerade as an exact CDS lookup.
    """

    activation = str(command_contract.get("activation") or "assigned").strip()
    if activation != "standalone_sequence_search":
        return []
    if not standalone_sequence_search_mode_is_declared(todo):
        return []

    requested_target = _standalone_todo_scalar(todo, "requested_target")
    if requested_target is None:
        return []
    accessions = _standalone_requested_sequence_accessions(todo)
    if len(accessions) > 1:
        return []
    requested_accession = (
        _standalone_todo_scalar(todo, "requested_sequence_accession")
        if accessions
        else None
    )
    if accessions and requested_accession != accessions[0]:
        return []

    compatible: list[dict[str, Any]] = []
    for entrypoint in command_contract.get("entrypoints") or []:
        if not isinstance(entrypoint, Mapping) or not isinstance(
            entrypoint.get("standalone_completion"), Mapping
        ):
            continue
        bindings = [
            binding
            for binding in entrypoint.get("exact_cli_bindings") or []
            if isinstance(binding, Mapping)
        ]
        target_bindings = [
            binding
            for binding in bindings
            if str(binding.get("input_field") or "").strip()
            == "requested_target"
        ]
        if len(target_bindings) != 1:
            continue
        accession_bindings = [
            binding
            for binding in bindings
            if str(binding.get("input_field") or "").strip()
            == "requested_sequence_accession"
        ]
        if accessions and len(accession_bindings) != 1:
            continue
        if not accessions and any(
            binding.get("required", True) is not False
            for binding in accession_bindings
        ):
            continue

        missing_required = False
        for binding in bindings:
            field = str(binding.get("input_field") or "").strip()
            if not field or binding.get("required", True) is False:
                continue
            if _standalone_todo_scalar(todo, field) is None:
                missing_required = True
                break
        if missing_required:
            continue
        compatible.append(dict(entrypoint))
    return compatible


def standalone_sequence_search_contract_supports_todo(
    command_contract: Mapping[str, Any],
    *,
    todo: Mapping[str, Any],
) -> bool:
    """Require the active contract to bind every immutable search constraint.

    A protein/name lookup contract must not claim an explicit nucleotide/CDS
    accession merely because both requests use the same ``sequence_search``
    flags. Exact accessions are supported only when one declared canonical
    entrypoint binds ``requested_sequence_accession`` verbatim.
    """

    activation = str(command_contract.get("activation") or "assigned").strip()
    if activation != "standalone_sequence_search":
        return False
    if not standalone_sequence_search_mode_is_declared(todo):
        return False
    return bool(
        standalone_sequence_search_entrypoints_for_todo(
            command_contract,
            todo=todo,
        )
    )


def standalone_sequence_search_contract_is_active(
    command_contract: Mapping[str, Any],
    *,
    todo: Mapping[str, Any],
) -> bool:
    """Compatibility predicate for an active and fully bound search surface."""

    return standalone_sequence_search_contract_supports_todo(
        command_contract,
        todo=todo,
    )


def standalone_sequence_search_owner_for_todo(
    skill_names: Iterable[str],
    *,
    todo: Mapping[str, Any],
) -> str | None:
    """Select one contract owner for a fully bound standalone search.

    The selector is deliberately evidence-based and fail-closed.  Unsupported
    Skills are removed before ownership is considered, so a generic provider
    cannot win an exact-accession request merely because it advertises a
    sequence-search tool.  When no explicit provider constraint exists, one
    aggregate owner may take precedence only if its validated execution
    contract delegates a compatible entrypoint through its own declared
    zero-sequence recovery route.  This keeps generic targets and exact
    accessions on the same deterministic primary-plus-recovery path. Any
    remaining ambiguity returns ``None`` for the caller to handle without
    stochastic owner regeneration.
    """

    compatible: list[
        tuple[str, dict[str, Any], list[dict[str, Any]]]
    ] = []
    for contract in skill_execution_contracts(skill_names):
        command_contract = contract.get("run_command")
        if not isinstance(command_contract, Mapping):
            continue
        entrypoints = standalone_sequence_search_entrypoints_for_todo(
            command_contract,
            todo=todo,
        )
        if entrypoints:
            compatible.append(
                (
                    str(contract.get("skill_name") or "").strip(),
                    contract,
                    entrypoints,
                )
            )

    if len(compatible) == 1:
        return compatible[0][0]
    if not compatible:
        return None

    requested_accessions = _standalone_requested_sequence_accessions(todo)
    explicit_provider = any(
        _standalone_todo_scalar(todo, field) is not None
        for field in (
            "requested_provider",
            "sequence_provider",
            "provider",
        )
    )
    if len(requested_accessions) > 1 or explicit_provider:
        return None

    aggregate_owners: list[tuple[str, bool]] = []
    for owner, contract, entrypoints in compatible:
        command_contract = contract.get("run_command")
        if not isinstance(command_contract, Mapping):
            continue
        if (
            not requested_accessions
            and command_contract.get("entrypoint_scope") != "shared"
        ):
            # An exclusive provider contract may own a bounded fallback without
            # becoming the aggregate owner when several providers were assigned.
            # Generic aggregate precedence is reserved for an explicitly shared
            # surface. Exact-accession requests are ranked below by whether the
            # owner itself declares one fully bound primary accession entrypoint.
            continue
        recovery = contract.get("standalone_zero_sequence_recovery")
        if not isinstance(recovery, Mapping):
            continue
        recovery_path = str(recovery.get("sandbox_path") or "").strip()
        recovery_skill = str(recovery.get("skill_name") or "").strip()
        if not recovery_path or not recovery_skill or recovery_skill == owner:
            continue
        matching_recovery_entrypoints = [
            entrypoint
            for entrypoint in entrypoints
            if str(entrypoint.get("sandbox_path") or "").strip()
            == recovery_path
            and str(entrypoint.get("skill_name") or owner).strip()
            == recovery_skill
        ]
        if len(matching_recovery_entrypoints) == 1:
            owner_native_exact = bool(
                requested_accessions
                and any(
                    str(entrypoint.get("sandbox_path") or "").strip()
                    != recovery_path
                    and str(entrypoint.get("skill_name") or owner).strip()
                    == owner
                    and any(
                        str(binding.get("input_field") or "").strip()
                        == "requested_sequence_accession"
                        for binding in entrypoint.get("exact_cli_bindings") or []
                        if isinstance(binding, Mapping)
                    )
                    for entrypoint in entrypoints
                )
            )
            aggregate_owners.append((owner, owner_native_exact))

    if requested_accessions:
        native_exact_owners = list(
            dict.fromkeys(
                owner for owner, owner_native_exact in aggregate_owners
                if owner_native_exact
            )
        )
        if len(native_exact_owners) == 1:
            return native_exact_owners[0]

    unique_aggregate_owners = list(
        dict.fromkeys(owner for owner, _owner_native_exact in aggregate_owners)
    )
    return (
        unique_aggregate_owners[0]
        if len(unique_aggregate_owners) == 1
        else None
    )


def _string_list(value: Any, *, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise SkillExecutionContractError(f"{field} must be an array")
    result: list[str] = []
    for index, item in enumerate(value):
        name = str(item or "").strip()
        if not name or _TOOL_ID.fullmatch(name) is None:
            raise SkillExecutionContractError(
                f"{field}[{index}] must be a stable tool identifier"
            )
        if name in result:
            raise SkillExecutionContractError(f"{field} contains duplicate {name}")
        result.append(name)
    return result


def _identifier_list(
    value: Any,
    *,
    field: str,
    pattern: re.Pattern[str],
) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise SkillExecutionContractError(f"{field} must be an array")
    result: list[str] = []
    for index, item in enumerate(value):
        identifier = str(item or "").strip()
        if not identifier or pattern.fullmatch(identifier) is None:
            raise SkillExecutionContractError(
                f"{field}[{index}] must be a stable identifier"
            )
        if identifier in result:
            raise SkillExecutionContractError(
                f"{field} contains duplicate {identifier}"
            )
        result.append(identifier)
    return result


def _required_skill_reads(value: Any, *, owner_skill: str) -> list[str]:
    """Validate additional SKILL.md reads declared by an orchestration Skill.

    The list is deliberately limited to installed Skill identities.  It does
    not authorize arbitrary supporting-file paths, so runtime recovery can bind
    an omitted ``skill_name`` without guessing which owner contains a file.
    """

    skill_names = _identifier_list(
        value,
        field="required_skill_reads",
        pattern=_SKILL_ID,
    )
    result: list[str] = []
    for index, skill_name in enumerate(skill_names):
        metadata = skill_manager.get_skill(skill_name)
        if metadata is None:
            raise SkillExecutionContractError(
                "required_skill_reads references an uninstalled Skill: "
                + skill_name
            )
        canonical = metadata.name
        if canonical == owner_skill:
            raise SkillExecutionContractError(
                f"required_skill_reads[{index}] duplicates the owner Skill"
            )
        if canonical in result:
            raise SkillExecutionContractError(
                f"required_skill_reads contains duplicate {canonical}"
            )
        result.append(canonical)
    return result


def _relative_skill_resource(value: Any, *, field: str) -> str:
    raw = str(value or "").strip()
    path = Path(raw)
    if (
        not raw
        or "\x00" in raw
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise SkillExecutionContractError(
            f"{field} must be a Skill-relative resource path"
        )
    return path.as_posix()


def _field_path(value: Any, *, field: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise SkillExecutionContractError(f"{field} must be a non-empty array")
    result: list[str] = []
    for index, item in enumerate(value):
        segment = str(item or "").strip()
        if not segment or segment in {".", ".."}:
            raise SkillExecutionContractError(
                f"{field}[{index}] must be a JSON object key"
            )
        result.append(segment)
    return result


def _upstream_result_binding(
    value: Any,
    *,
    field: str,
    target_entrypoint: Mapping[str, Any],
    entrypoints: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Validate an immutable CLI handoff from a prior canonical producer.

    This declaration describes transport, not a scientific choice: the target
    entrypoint copies exact scalar fields from the latest successful result of
    another entrypoint in the same Skill execution contract.
    """

    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise SkillExecutionContractError(f"{field} must be an object")
    raw = copy.deepcopy(dict(value))
    required_fields = {
        "source_entrypoint",
        "required_status",
        "artifact_role",
        "artifact_schema_version",
        "payload_path",
        "cli_bindings",
    }
    allowed_fields = required_fields | {"bypass_options", "bypass_context"}
    if not required_fields.issubset(raw) or set(raw) - allowed_fields:
        raise SkillExecutionContractError(
            f"{field} must contain only the declared upstream-result fields"
        )

    source_name = str(raw.get("source_entrypoint") or "").strip()
    if (
        not source_name
        or Path(source_name).name != source_name
        or not source_name.endswith(".py")
    ):
        raise SkillExecutionContractError(
            f"{field}.source_entrypoint must be one declared script filename"
        )
    source_matches = [
        entrypoint
        for entrypoint in entrypoints
        if Path(entrypoint["sandbox_path"]).name == source_name
    ]
    if len(source_matches) != 1:
        raise SkillExecutionContractError(
            f"{field}.source_entrypoint must identify exactly one declared entrypoint"
        )
    source_path = source_matches[0]["sandbox_path"]
    if source_path == target_entrypoint.get("sandbox_path"):
        raise SkillExecutionContractError(
            f"{field}.source_entrypoint cannot reference the target entrypoint"
        )

    required_status = str(raw.get("required_status") or "").strip()
    artifact_role = str(raw.get("artifact_role") or "").strip()
    artifact_schema_version = str(
        raw.get("artifact_schema_version") or ""
    ).strip()
    if _ROLE_ID.fullmatch(required_status) is None:
        raise SkillExecutionContractError(
            f"{field}.required_status must be a stable status identifier"
        )
    if _ROLE_ID.fullmatch(artifact_role) is None:
        raise SkillExecutionContractError(
            f"{field}.artifact_role must be a stable artifact role"
        )
    if _INTERACTION_ID.fullmatch(artifact_schema_version) is None:
        raise SkillExecutionContractError(
            f"{field}.artifact_schema_version must be a stable schema identifier"
        )

    payload_path = _field_path(
        raw.get("payload_path"),
        field=f"{field}.payload_path",
    )
    bypass_options = _identifier_list(
        raw.get("bypass_options"),
        field=f"{field}.bypass_options",
        pattern=_CLI_OPTION,
    )
    bypass_context_raw = raw.get("bypass_context")
    bypass_context: dict[str, str] | None = None
    if bypass_context_raw is not None:
        if not isinstance(bypass_context_raw, Mapping) or set(
            bypass_context_raw
        ) != {"field", "equals"}:
            raise SkillExecutionContractError(
                f"{field}.bypass_context must contain exactly field and equals"
            )
        context_field = str(bypass_context_raw.get("field") or "").strip()
        context_value = str(bypass_context_raw.get("equals") or "").strip()
        if _ROLE_ID.fullmatch(context_field) is None:
            raise SkillExecutionContractError(
                f"{field}.bypass_context.field must be a stable context key"
            )
        if (
            not context_value
            or len(context_value) > 128
            or any(character in context_value for character in "\r\n\x00")
        ):
            raise SkillExecutionContractError(
                f"{field}.bypass_context.equals must be a stable scalar"
            )
        bypass_context = {
            "field": context_field,
            "equals": context_value,
        }
    bindings_raw = raw.get("cli_bindings")
    if not isinstance(bindings_raw, list) or not bindings_raw:
        raise SkillExecutionContractError(
            f"{field}.cli_bindings must be a non-empty array"
        )
    bindings: list[dict[str, str]] = []
    seen_options: set[str] = set()
    seen_fields: set[str] = set()
    for index, binding in enumerate(bindings_raw):
        binding_field = f"{field}.cli_bindings[{index}]"
        if not isinstance(binding, Mapping) or set(binding) != {
            "option",
            "field",
        }:
            raise SkillExecutionContractError(
                f"{binding_field} must contain exactly option and field"
            )
        option = str(binding.get("option") or "").strip()
        result_field = str(binding.get("field") or "").strip()
        if _CLI_OPTION.fullmatch(option) is None:
            raise SkillExecutionContractError(
                f"{binding_field}.option is invalid"
            )
        if _ROLE_ID.fullmatch(result_field) is None:
            raise SkillExecutionContractError(
                f"{binding_field}.field is invalid"
            )
        if option in seen_options or result_field in seen_fields:
            raise SkillExecutionContractError(
                f"{field}.cli_bindings contains a duplicate option or field"
            )
        if option in bypass_options:
            raise SkillExecutionContractError(
                f"{field} cannot both bind and bypass the same option"
            )
        seen_options.add(option)
        seen_fields.add(result_field)
        bindings.append({"option": option, "field": result_field})

    allowed_options = set(target_entrypoint.get("allowed_options") or [])
    if allowed_options and not (seen_options | set(bypass_options)).issubset(
        allowed_options
    ):
        raise SkillExecutionContractError(
            f"{field} uses an option outside the target allowed_options"
        )
    template = list(target_entrypoint.get("argv_template") or [])
    for binding in bindings:
        option = binding["option"]
        expected_placeholder = "{" + binding["field"] + "}"
        positions = [
            position for position, token in enumerate(template) if token == option
        ]
        if (
            len(positions) != 1
            or positions[0] + 1 >= len(template)
            or template[positions[0] + 1] != expected_placeholder
        ):
            raise SkillExecutionContractError(
                f"{field} must bind {option} to {expected_placeholder} in argv_template"
            )

    normalized_binding = {
        "source_entrypoint": source_path,
        "required_status": required_status,
        "artifact_role": artifact_role,
        "artifact_schema_version": artifact_schema_version,
        "payload_path": payload_path,
        "bypass_options": bypass_options,
        "cli_bindings": bindings,
    }
    if bypass_context is not None:
        normalized_binding["bypass_context"] = bypass_context
    return normalized_binding


def _produced_path_bindings(
    value: Any,
    *,
    field: str,
    target_entrypoint: Mapping[str, Any],
    entrypoints: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Validate dynamic workspace paths copied from canonical producers.

    These bindings describe control-plane transport only. A target command may
    consume one of several alternate producer routes, so its fixed
    ``argv_template`` deliberately omits the dynamic option/value pairs. At
    runtime the exact output path from every matching successful producer call
    is injected, while model-authored values for those options are discarded.
    """

    if value is None:
        return []
    if not isinstance(value, list) or not value:
        raise SkillExecutionContractError(f"{field} must be a non-empty array")

    target_allowed = set(target_entrypoint.get("allowed_options") or [])
    target_required = set(target_entrypoint.get("required_options") or [])
    target_template = list(target_entrypoint.get("argv_template") or [])
    bindings: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for index, binding in enumerate(value):
        binding_field = f"{field}[{index}]"
        if not isinstance(binding, Mapping):
            raise SkillExecutionContractError(f"{binding_field} must be an object")
        raw = copy.deepcopy(dict(binding))
        required_fields = {
            "source_entrypoint",
            "source_option",
            "target_option",
        }
        allowed_fields = required_fields | {"source_conditions"}
        if not required_fields.issubset(raw) or set(raw) - allowed_fields:
            raise SkillExecutionContractError(
                f"{binding_field} must contain only the declared produced-path fields"
            )

        source_name = str(raw.get("source_entrypoint") or "").strip()
        if (
            not source_name
            or Path(source_name).name != source_name
            or not source_name.endswith(".py")
        ):
            raise SkillExecutionContractError(
                f"{binding_field}.source_entrypoint must be one declared script filename"
            )
        source_matches = [
            entrypoint
            for entrypoint in entrypoints
            if Path(entrypoint["sandbox_path"]).name == source_name
        ]
        if len(source_matches) != 1:
            raise SkillExecutionContractError(
                f"{binding_field}.source_entrypoint must identify exactly one declared entrypoint"
            )
        source_entrypoint = source_matches[0]
        source_path = source_entrypoint["sandbox_path"]
        if source_path == target_entrypoint.get("sandbox_path"):
            raise SkillExecutionContractError(
                f"{binding_field}.source_entrypoint cannot reference the target entrypoint"
            )

        source_option = str(raw.get("source_option") or "").strip()
        target_option = str(raw.get("target_option") or "").strip()
        if _CLI_OPTION.fullmatch(source_option) is None:
            raise SkillExecutionContractError(
                f"{binding_field}.source_option is invalid"
            )
        if _CLI_OPTION.fullmatch(target_option) is None:
            raise SkillExecutionContractError(
                f"{binding_field}.target_option is invalid"
            )
        if source_option not in set(source_entrypoint.get("allowed_options") or []):
            raise SkillExecutionContractError(
                f"{binding_field}.source_option is outside the source allowed_options"
            )
        if target_option not in target_allowed:
            raise SkillExecutionContractError(
                f"{binding_field}.target_option is outside the target allowed_options"
            )
        if target_option in target_required or target_option in target_template:
            raise SkillExecutionContractError(
                f"{binding_field}.target_option must be dynamic, not required or templated"
            )

        conditions_raw = raw.get("source_conditions") or []
        if not isinstance(conditions_raw, list):
            raise SkillExecutionContractError(
                f"{binding_field}.source_conditions must be an array"
            )
        conditions: list[dict[str, Any]] = []
        seen_condition_options: set[str] = set()
        for condition_index, condition in enumerate(conditions_raw):
            condition_field = (
                f"{binding_field}.source_conditions[{condition_index}]"
            )
            if not isinstance(condition, Mapping) or set(condition) != {
                "option",
                "present",
            }:
                raise SkillExecutionContractError(
                    f"{condition_field} must contain exactly option and present"
                )
            option = str(condition.get("option") or "").strip()
            present = condition.get("present")
            if (
                _CLI_OPTION.fullmatch(option) is None
                or option not in set(source_entrypoint.get("allowed_options") or [])
                or option == source_option
            ):
                raise SkillExecutionContractError(
                    f"{condition_field}.option is invalid for the source entrypoint"
                )
            if not isinstance(present, bool):
                raise SkillExecutionContractError(
                    f"{condition_field}.present must be boolean"
                )
            if option in seen_condition_options:
                raise SkillExecutionContractError(
                    f"{binding_field}.source_conditions contains duplicate {option}"
                )
            seen_condition_options.add(option)
            conditions.append({"option": option, "present": present})

        identity = (
            source_path,
            source_option,
            target_option,
            tuple((item["option"], item["present"]) for item in conditions),
        )
        if identity in seen:
            raise SkillExecutionContractError(
                f"{field} contains a duplicate produced-path binding"
            )
        seen.add(identity)
        bindings.append(
            {
                "source_entrypoint": source_path,
                "source_option": source_option,
                "target_option": target_option,
                "source_conditions": conditions,
            }
        )
    return bindings


def _run_command_contract(
    value: Any,
    *,
    owner_skill: str,
) -> dict[str, Any] | None:
    """Validate one optional Skill-owned canonical-command boundary."""

    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise SkillExecutionContractError("run_command must be an object")
    raw = copy.deepcopy(dict(value))
    raw_entrypoints = raw.get("entrypoints")
    if not isinstance(raw_entrypoints, list) or not raw_entrypoints:
        raise SkillExecutionContractError(
            "run_command.entrypoints must be a non-empty array"
        )
    entrypoints: list[dict[str, Any]] = []
    sandbox_paths: set[str] = set()
    raw_upstream_result_bindings: dict[str, Any] = {}
    raw_produced_path_bindings: dict[str, Any] = {}
    for index, item in enumerate(raw_entrypoints):
        if not isinstance(item, Mapping):
            raise SkillExecutionContractError(
                f"run_command.entrypoints[{index}] must be an object"
            )
        referenced_skill = str(item.get("skill_name") or owner_skill).strip()
        if _SKILL_ID.fullmatch(referenced_skill) is None:
            raise SkillExecutionContractError(
                f"run_command.entrypoints[{index}].skill_name is invalid"
            )
        metadata = skill_manager.get_skill(referenced_skill)
        if metadata is None:
            raise SkillExecutionContractError(
                "run_command entrypoint references an uninstalled Skill: "
                + referenced_skill
            )
        relative_path = _relative_skill_resource(
            item.get("path"),
            field=f"run_command.entrypoints[{index}].path",
        )
        skill_path = _relative_skill_resource(
            metadata.path or metadata.name,
            field=f"run_command.entrypoints[{index}].skill_name",
        )
        sandbox_path = f"/home/user/skills/{skill_path}/{relative_path}"
        if sandbox_path in sandbox_paths:
            raise SkillExecutionContractError(
                "run_command.entrypoints contains a duplicate canonical path"
            )
        sandbox_paths.add(sandbox_path)
        raw_upstream_result_bindings[sandbox_path] = copy.deepcopy(
            item.get("upstream_result_binding")
        )
        raw_produced_path_bindings[sandbox_path] = copy.deepcopy(
            item.get("produced_path_bindings")
        )
        exact_bindings_raw = item.get("exact_cli_bindings") or []
        if not isinstance(exact_bindings_raw, list):
            raise SkillExecutionContractError(
                f"run_command.entrypoints[{index}].exact_cli_bindings must be an array"
            )
        exact_cli_bindings: list[dict[str, Any]] = []
        seen_binding_options: set[str] = set()
        seen_binding_fields: set[str] = set()
        for binding_index, binding in enumerate(exact_bindings_raw):
            binding_field = (
                f"run_command.entrypoints[{index}].exact_cli_bindings"
                f"[{binding_index}]"
            )
            if (
                not isinstance(binding, Mapping)
                or not {"option", "input_field"}.issubset(binding)
                or set(binding) - {"option", "input_field", "required"}
            ):
                raise SkillExecutionContractError(
                    f"{binding_field} must contain option, input_field, and "
                    "optional required"
                )
            option = str(binding.get("option") or "").strip()
            input_field = str(binding.get("input_field") or "").strip()
            required = binding.get("required", True)
            if _CLI_OPTION.fullmatch(option) is None:
                raise SkillExecutionContractError(
                    f"{binding_field}.option is invalid"
                )
            if _ROLE_ID.fullmatch(input_field) is None:
                raise SkillExecutionContractError(
                    f"{binding_field}.input_field is invalid"
                )
            if not isinstance(required, bool):
                raise SkillExecutionContractError(
                    f"{binding_field}.required must be boolean"
                )
            if option in seen_binding_options:
                raise SkillExecutionContractError(
                    f"{binding_field}.option is duplicated"
                )
            seen_binding_options.add(option)
            if input_field in seen_binding_fields:
                raise SkillExecutionContractError(
                    f"{binding_field}.input_field is duplicated"
                )
            seen_binding_fields.add(input_field)
            normalized_binding: dict[str, Any] = {
                "option": option,
                "input_field": input_field,
            }
            if required is False:
                normalized_binding["required"] = False
            exact_cli_bindings.append(normalized_binding)

        standalone_completion = _standalone_completion_policy(
            item.get("standalone_completion"),
            field=f"run_command.entrypoints[{index}].standalone_completion",
        )

        produced_bypass = item.get("produced_path_bypass_context")
        if produced_bypass is not None:
            if (
                not isinstance(produced_bypass, Mapping)
                or set(produced_bypass) != {"field", "equals"}
                or not isinstance(produced_bypass.get("field"), str)
                or _ROLE_ID.fullmatch(produced_bypass["field"]) is None
                or not isinstance(produced_bypass.get("equals"), str)
                or _SKILL_ID.fullmatch(produced_bypass["equals"]) is None
                or not item.get("produced_path_bindings")
            ):
                raise SkillExecutionContractError(
                    f"run_command.entrypoints[{index}].produced_path_bypass_context is invalid"
                )
            produced_bypass = dict(produced_bypass)

        template_bindings_raw = item.get("template_bindings") or []
        if not isinstance(template_bindings_raw, list):
            raise SkillExecutionContractError(
                f"run_command.entrypoints[{index}].template_bindings must be an array"
            )
        template_bindings: list[dict[str, Any]] = []
        seen_template_placeholders: set[str] = set()
        for binding_index, binding in enumerate(template_bindings_raw):
            binding_field = (
                f"run_command.entrypoints[{index}].template_bindings"
                f"[{binding_index}]"
            )
            if (
                not isinstance(binding, Mapping)
                or not {"placeholder", "context_path"}.issubset(binding)
                or set(binding) - {"placeholder", "context_path", "value_type"}
            ):
                raise SkillExecutionContractError(
                    f"{binding_field} must contain placeholder, context_path and optional value_type"
                )
            value_type = binding.get("value_type", "workspace_path")
            if not isinstance(value_type, str) or value_type not in {
                "workspace_path", "sha256", "artifact_key"
            }:
                raise SkillExecutionContractError(
                    f"{binding_field}.value_type is invalid"
                )
            placeholder = str(binding.get("placeholder") or "").strip()
            if _ROLE_ID.fullmatch(placeholder) is None:
                raise SkillExecutionContractError(
                    f"{binding_field}.placeholder is invalid"
                )
            if placeholder in seen_template_placeholders:
                raise SkillExecutionContractError(
                    f"{binding_field}.placeholder is duplicated"
                )
            seen_template_placeholders.add(placeholder)
            template_bindings.append(
                {
                    "placeholder": placeholder,
                    "context_path": _field_path(
                        binding.get("context_path"),
                        field=f"{binding_field}.context_path",
                    ),
                    **({"value_type": value_type} if "value_type" in binding else {}),
                }
            )

        conditional_options_raw = item.get("conditional_options") or []
        if not isinstance(conditional_options_raw, list):
            raise SkillExecutionContractError(
                f"run_command.entrypoints[{index}].conditional_options must be an array"
            )
        conditional_options: list[dict[str, Any]] = []
        seen_conditional_options: set[str] = set()
        for condition_index, condition in enumerate(conditional_options_raw):
            condition_field = (
                f"run_command.entrypoints[{index}].conditional_options"
                f"[{condition_index}]"
            )
            keys = set(condition) if isinstance(condition, Mapping) else set()
            value_mode = "equals" in keys
            presence_mode = "present" in keys
            if (
                not isinstance(condition, Mapping)
                or not {"option", "input_field"}.issubset(condition)
                or value_mode == presence_mode
                or keys
                - {
                    "option",
                    "input_field",
                    "equals",
                    "present",
                    "when_missing",
                }
                or (presence_mode and "when_missing" in keys)
            ):
                raise SkillExecutionContractError(
                    f"{condition_field} must contain option, input_field, and "
                    "exactly one of equals or present; equals may use optional "
                    "when_missing"
                )
            option = str(condition.get("option") or "").strip()
            input_field = str(condition.get("input_field") or "").strip()
            equals = str(condition.get("equals") or "").strip()
            present = condition.get("present")
            when_missing = str(
                condition.get("when_missing") or "include"
            ).strip()
            if _CLI_OPTION.fullmatch(option) is None:
                raise SkillExecutionContractError(
                    f"{condition_field}.option is invalid"
                )
            if _ROLE_ID.fullmatch(input_field) is None:
                raise SkillExecutionContractError(
                    f"{condition_field}.input_field is invalid"
                )
            if value_mode and (
                not equals
                or len(equals) > 512
                or any(character in equals for character in "\r\n\x00")
            ):
                raise SkillExecutionContractError(
                    f"{condition_field}.equals is invalid"
                )
            if presence_mode and not isinstance(present, bool):
                raise SkillExecutionContractError(
                    f"{condition_field}.present must be boolean"
                )
            if option in seen_conditional_options:
                raise SkillExecutionContractError(
                    f"{condition_field}.option is duplicated"
                )
            seen_conditional_options.add(option)
            if when_missing not in {"include", "exclude"}:
                raise SkillExecutionContractError(
                    f"{condition_field}.when_missing is invalid"
                )
            normalized_condition: dict[str, Any] = {
                "option": option,
                "input_field": input_field,
            }
            if value_mode:
                normalized_condition["equals"] = equals
                if "when_missing" in condition:
                    normalized_condition["when_missing"] = when_missing
            else:
                normalized_condition["present"] = present
            conditional_options.append(normalized_condition)

        allowed_options = _identifier_list(
            item.get("allowed_options"),
            field=f"run_command.entrypoints[{index}].allowed_options",
            pattern=_CLI_OPTION,
        )
        required_options = _identifier_list(
            item.get("required_options"),
            field=f"run_command.entrypoints[{index}].required_options",
            pattern=_CLI_OPTION,
        )
        if set(required_options) - set(allowed_options):
            raise SkillExecutionContractError(
                f"run_command.entrypoints[{index}].required_options must be "
                "a subset of allowed_options"
            )
        argv_template_raw = item.get("argv_template") or []
        if not isinstance(argv_template_raw, list):
            raise SkillExecutionContractError(
                f"run_command.entrypoints[{index}].argv_template must be an array"
            )
        argv_template: list[str] = []
        for token_index, token in enumerate(argv_template_raw):
            normalized_token = str(token or "").strip()
            if (
                not normalized_token
                or len(normalized_token) > 512
                or any(character in normalized_token for character in "\r\n\x00")
            ):
                raise SkillExecutionContractError(
                    f"run_command.entrypoints[{index}].argv_template"
                    f"[{token_index}] is invalid"
                )
            argv_template.append(normalized_token)
        template_options = [
            token.split("=", 1)[0]
            for token in argv_template
            if token.startswith("--")
        ]
        if argv_template and not allowed_options:
            raise SkillExecutionContractError(
                f"run_command.entrypoints[{index}].argv_template requires "
                "allowed_options"
            )
        if allowed_options and not argv_template:
            raise SkillExecutionContractError(
                f"run_command.entrypoints[{index}].allowed_options requires "
                "a non-empty argv_template"
            )
        if set(template_options) - set(allowed_options):
            raise SkillExecutionContractError(
                f"run_command.entrypoints[{index}].argv_template uses an "
                "undeclared option"
            )
        if set(required_options) - set(template_options):
            raise SkillExecutionContractError(
                f"run_command.entrypoints[{index}].argv_template omits a "
                "required option"
            )
        duplicated_required = [
            option
            for option in required_options
            if template_options.count(option) != 1
        ]
        if duplicated_required:
            raise SkillExecutionContractError(
                f"run_command.entrypoints[{index}].argv_template must contain "
                "every required option exactly once"
            )
        for binding in exact_cli_bindings:
            option = binding["option"]
            expected_placeholder = "{" + binding["input_field"] + "}"
            positions = [
                position
                for position, token in enumerate(argv_template)
                if token == option
            ]
            if not positions and binding.get("required", True) is False:
                continue
            if argv_template and (
                len(positions) != 1
                or positions[0] + 1 >= len(argv_template)
                or argv_template[positions[0] + 1] != expected_placeholder
            ):
                raise SkillExecutionContractError(
                    f"run_command.entrypoints[{index}].argv_template must bind "
                    f"{option} to {expected_placeholder}"
                )
        for binding in template_bindings:
            placeholder = "{" + binding["placeholder"] + "}"
            if not any(placeholder in token for token in argv_template):
                raise SkillExecutionContractError(
                    f"run_command.entrypoints[{index}].argv_template must use "
                    f"{placeholder}"
                )
        for condition in conditional_options:
            option = condition["option"]
            positions = [
                position
                for position, token in enumerate(argv_template)
                if token == option
            ]
            if option not in allowed_options:
                raise SkillExecutionContractError(
                    f"run_command.entrypoints[{index}].conditional_options uses "
                    "an option outside allowed_options"
                )
            if option in required_options:
                raise SkillExecutionContractError(
                    f"run_command.entrypoints[{index}].conditional option cannot "
                    "also be globally required"
                )
            if (
                len(positions) != 1
                or positions[0] + 1 >= len(argv_template)
                or argv_template[positions[0] + 1].startswith("--")
            ):
                raise SkillExecutionContractError(
                    f"run_command.entrypoints[{index}].conditional option must "
                    "occur exactly once with one value token in argv_template"
                )

        # Optional declaration that this entrypoint's argv recipe and exact CLI
        # bindings describe one workflow phase's authenticated handoff (for
        # example the gene-assembly codon phase that must consume the approved
        # identity JSON and the confirmed host).  When present, the runtime
        # enforces those phase-shaped bindings only while a Todo is actually in
        # that workflow/phase.  A standalone Todo running the same Skill from a
        # user-provided FASTA is governed by the always-on invariants
        # (canonical entrypoint, option surface, produced paths, strict-stage
        # security) instead.  Absent this declaration, bindings stay always-on,
        # so search Skills whose templates resolve standalone are unchanged.
        binding_scope_raw = item.get("binding_scope")
        binding_scope: dict[str, str] | None = None
        if binding_scope_raw is not None:
            if not isinstance(binding_scope_raw, Mapping):
                raise SkillExecutionContractError(
                    f"run_command.entrypoints[{index}].binding_scope must be an "
                    "object"
                )
            scope_workflow = str(binding_scope_raw.get("workflow") or "").strip()
            scope_phase = str(binding_scope_raw.get("phase_id") or "").strip()
            if not scope_workflow or not scope_phase:
                raise SkillExecutionContractError(
                    f"run_command.entrypoints[{index}].binding_scope requires "
                    "non-empty workflow and phase_id"
                )
            binding_scope = {"workflow": scope_workflow, "phase_id": scope_phase}

        # Optional alternate first-call recipe used by Agent-owned recovery
        # routes (for example public vector discovery after a catalog miss).
        # It shares the same option allow-list and is never selected by the
        # model; the runtime chooses it only from an immutable Todo route.
        discovery_template_raw = item.get("discovery_argv_template") or []
        if not isinstance(discovery_template_raw, list):
            raise SkillExecutionContractError(
                f"run_command.entrypoints[{index}].discovery_argv_template "
                "must be an array"
            )
        discovery_template: list[str] = []
        for token_index, token in enumerate(discovery_template_raw):
            normalized_token = str(token or "").strip()
            if (
                not normalized_token
                or len(normalized_token) > 512
                or any(character in normalized_token for character in "\r\n\x00")
            ):
                raise SkillExecutionContractError(
                    f"run_command.entrypoints[{index}].discovery_argv_template"
                    f"[{token_index}] is invalid"
                )
            discovery_template.append(normalized_token)
        discovery_options = [
            token.split("=", 1)[0]
            for token in discovery_template
            if token.startswith("--")
        ]
        if set(discovery_options) - set(allowed_options):
            raise SkillExecutionContractError(
                f"run_command.entrypoints[{index}].discovery_argv_template uses "
                "an undeclared option"
            )
        entrypoints.append(
            {
                "skill_name": metadata.name,
                "path": relative_path,
                "sandbox_path": sandbox_path,
                "exact_cli_bindings": exact_cli_bindings,
                "standalone_completion": standalone_completion,
                "allowed_options": allowed_options,
                "required_options": required_options,
                "argv_template": argv_template,
                "discovery_argv_template": discovery_template,
                "template_bindings": template_bindings,
                "conditional_options": conditional_options,
                "produced_path_bypass_context": produced_bypass,
                "binding_scope": binding_scope,
            }
        )

    for index, entrypoint in enumerate(entrypoints):
        entrypoint["upstream_result_binding"] = _upstream_result_binding(
            raw_upstream_result_bindings.get(entrypoint["sandbox_path"]),
            field=f"run_command.entrypoints[{index}].upstream_result_binding",
            target_entrypoint=entrypoint,
            entrypoints=entrypoints,
        )
        entrypoint["produced_path_bindings"] = _produced_path_bindings(
            raw_produced_path_bindings.get(entrypoint["sandbox_path"]),
            field=f"run_command.entrypoints[{index}].produced_path_bindings",
            target_entrypoint=entrypoint,
            entrypoints=entrypoints,
        )

    shell_policy = str(raw.get("shell_policy") or "strict").strip()
    if shell_policy not in _SHELL_POLICIES:
        raise SkillExecutionContractError(
            "run_command.shell_policy is unsupported"
        )
    activation = str(raw.get("activation") or "assigned").strip()
    if activation not in _COMMAND_ACTIVATIONS:
        raise SkillExecutionContractError(
            "run_command.activation is unsupported"
        )
    if activation == "standalone_sequence_search" and not any(
        isinstance(entrypoint.get("standalone_completion"), Mapping)
        for entrypoint in entrypoints
    ):
        raise SkillExecutionContractError(
            "standalone_sequence_search run_command requires at least one "
            "entrypoint standalone_completion policy"
        )
    if activation != "standalone_sequence_search" and any(
        isinstance(entrypoint.get("standalone_completion"), Mapping)
        for entrypoint in entrypoints
    ):
        raise SkillExecutionContractError(
            "entrypoint standalone_completion requires "
            "run_command.activation=standalone_sequence_search"
        )
    for index, entrypoint in enumerate(entrypoints):
        if not isinstance(entrypoint.get("standalone_completion"), Mapping):
            continue
        target_bindings = [
            binding
            for binding in entrypoint.get("exact_cli_bindings") or []
            if isinstance(binding, Mapping)
            and str(binding.get("input_field") or "").strip()
            == "requested_target"
            and binding.get("required", True) is not False
        ]
        if len(target_bindings) != 1:
            raise SkillExecutionContractError(
                f"run_command.entrypoints[{index}].standalone_completion "
                "requires exactly one required requested_target binding"
            )
    entrypoint_scope = str(raw.get("entrypoint_scope") or "exclusive").strip()
    if entrypoint_scope not in _ENTRYPOINT_SCOPES:
        raise SkillExecutionContractError(
            "run_command.entrypoint_scope is unsupported"
        )

    raw_canonical_order = raw.get("canonical_entrypoint_order")
    canonical_entrypoint_order: list[str] = []
    if raw_canonical_order is not None:
        if (
            not isinstance(raw_canonical_order, list)
            or not raw_canonical_order
            or not all(
                isinstance(item, str)
                and bool(item.strip())
                and item.strip().endswith(".py")
                and Path(item.strip()).name == item.strip()
                for item in raw_canonical_order
            )
        ):
            raise SkillExecutionContractError(
                "run_command.canonical_entrypoint_order is malformed"
            )
        canonical_entrypoint_order = [
            item.strip() for item in raw_canonical_order
        ]
        if len(canonical_entrypoint_order) != len(
            set(canonical_entrypoint_order)
        ):
            raise SkillExecutionContractError(
                "run_command.canonical_entrypoint_order contains duplicates"
            )
        installed_entrypoint_names = {
            Path(entrypoint["sandbox_path"]).name for entrypoint in entrypoints
        }
        if set(canonical_entrypoint_order) - installed_entrypoint_names:
            raise SkillExecutionContractError(
                "run_command.canonical_entrypoint_order references an "
                "undeclared entrypoint"
            )

    trusted_raw = raw.get("trusted_inputs")
    trusted_inputs: dict[str, Any] | None = None
    if trusted_raw is not None:
        if not isinstance(trusted_raw, Mapping):
            raise SkillExecutionContractError(
                "run_command.trusted_inputs must be an object"
            )
        trusted_inputs = copy.deepcopy(dict(trusted_raw))
        requires_context = trusted_inputs.get("requires_context", True)
        if not isinstance(requires_context, bool):
            raise SkillExecutionContractError(
                "run_command.trusted_inputs.requires_context must be boolean"
            )
        stage = str(trusted_inputs.get("stage") or "").strip()
        if requires_context and not stage:
            raise SkillExecutionContractError(
                "context-bound run_command.trusted_inputs requires stage"
            )
        bindings_raw = trusted_inputs.get("bindings") or []
        if not isinstance(bindings_raw, list):
            raise SkillExecutionContractError(
                "run_command.trusted_inputs.bindings must be an array"
            )
        bindings: list[dict[str, str]] = []
        seen_options: set[str] = set()
        seen_roles: set[str] = set()
        for index, binding in enumerate(bindings_raw):
            if not isinstance(binding, Mapping):
                raise SkillExecutionContractError(
                    "run_command.trusted_inputs.bindings"
                    f"[{index}] must be an object"
                )
            option = str(binding.get("option") or "").strip()
            role = str(binding.get("role") or "").strip()
            if _CLI_OPTION.fullmatch(option) is None:
                raise SkillExecutionContractError(
                    "run_command.trusted_inputs.bindings"
                    f"[{index}].option is invalid"
                )
            if _ROLE_ID.fullmatch(role) is None:
                raise SkillExecutionContractError(
                    "run_command.trusted_inputs.bindings"
                    f"[{index}].role is invalid"
                )
            if option in seen_options or role in seen_roles:
                raise SkillExecutionContractError(
                    "run_command.trusted_inputs.bindings contains a duplicate "
                    "option or role"
                )
            seen_options.add(option)
            seen_roles.add(role)
            bindings.append({"option": option, "role": role})

        options = _identifier_list(
            trusted_inputs.get("options"),
            field="run_command.trusted_inputs.options",
            pattern=_CLI_OPTION,
        )
        forbidden_options = _identifier_list(
            trusted_inputs.get("forbidden_options"),
            field="run_command.trusted_inputs.forbidden_options",
            pattern=_CLI_OPTION,
        )
        if set(forbidden_options) - set(options):
            raise SkillExecutionContractError(
                "run_command forbidden_options must also appear in options"
            )
        implicit_roles = _identifier_list(
            trusted_inputs.get("implicit_roles"),
            field="run_command.trusted_inputs.implicit_roles",
            pattern=_ROLE_ID,
        )
        if set(implicit_roles) & seen_roles:
            raise SkillExecutionContractError(
                "run_command trusted input roles overlap"
            )

        relation_checks_raw = trusted_inputs.get("relation_checks") or []
        if not isinstance(relation_checks_raw, list):
            raise SkillExecutionContractError(
                "run_command.trusted_inputs.relation_checks must be an array"
            )
        relation_checks: list[dict[str, Any]] = []
        known_roles = seen_roles | set(implicit_roles)
        for index, relation in enumerate(relation_checks_raw):
            if not isinstance(relation, Mapping):
                raise SkillExecutionContractError(
                    "run_command.trusted_inputs.relation_checks"
                    f"[{index}] must be an object"
                )
            kind = str(relation.get("kind") or "").strip()
            if kind != "json_workspace_refs":
                raise SkillExecutionContractError(
                    "run_command trusted input relation kind is unsupported"
                )
            document_role = str(relation.get("document_role") or "").strip()
            refs_raw = relation.get("references")
            if document_role not in known_roles or not isinstance(refs_raw, list):
                raise SkillExecutionContractError(
                    "run_command relation requires a bound document_role and "
                    "references array"
                )
            refs: list[dict[str, Any]] = []
            for ref_index, ref in enumerate(refs_raw):
                if not isinstance(ref, Mapping):
                    raise SkillExecutionContractError(
                        "run_command relation reference must be an object"
                    )
                target_role = str(ref.get("target_role") or "").strip()
                if target_role not in known_roles:
                    raise SkillExecutionContractError(
                        "run_command relation target_role is not bound"
                    )
                normalized_ref: dict[str, Any] = {
                    "target_role": target_role,
                    "path_field": _field_path(
                        ref.get("path_field"),
                        field=(
                            "run_command.trusted_inputs.relation_checks"
                            f"[{index}].references[{ref_index}].path_field"
                        ),
                    ),
                    "sha256_field": _field_path(
                        ref.get("sha256_field"),
                        field=(
                            "run_command.trusted_inputs.relation_checks"
                            f"[{index}].references[{ref_index}].sha256_field"
                        ),
                    ),
                }
                if ref.get("default_path") is not None:
                    normalized_ref["default_path"] = _relative_skill_resource(
                        ref.get("default_path"),
                        field="run_command relation default_path",
                    )
                refs.append(normalized_ref)
            relation_checks.append(
                {
                    "kind": kind,
                    "document_role": document_role,
                    "references": refs,
                }
            )

        trusted_inputs = {
            "stage": stage,
            "bindings": bindings,
            "implicit_roles": implicit_roles,
            "options": options,
            "requires_context": requires_context,
            "forbidden_options": forbidden_options,
            "relation_checks": relation_checks,
        }

    lineage_checks_raw = raw.get("lineage_checks") or []
    if not isinstance(lineage_checks_raw, list):
        raise SkillExecutionContractError(
            "run_command.lineage_checks must be an array"
        )
    lineage_checks: list[dict[str, Any]] = []
    entrypoint_names = {
        Path(entrypoint["sandbox_path"]).name for entrypoint in entrypoints
    }
    for index, check in enumerate(lineage_checks_raw):
        if not isinstance(check, Mapping):
            raise SkillExecutionContractError(
                f"run_command.lineage_checks[{index}] must be an object"
            )
        kind = str(check.get("kind") or "").strip()
        if kind != "approved_sequence_identity":
            raise SkillExecutionContractError(
                "run_command lineage check kind is unsupported"
            )
        normalized_check = {
            "kind": kind,
            "workflow": str(check.get("workflow") or "").strip(),
            "phase_id": str(check.get("phase_id") or "").strip(),
            "optimizer_entrypoint": str(
                check.get("optimizer_entrypoint") or ""
            ).strip(),
            "validator_entrypoint": str(
                check.get("validator_entrypoint") or ""
            ).strip(),
            "input_option": str(check.get("input_option") or "").strip(),
            "organism_option": str(
                check.get("organism_option") or ""
            ).strip(),
            "output_option": str(check.get("output_option") or "").strip(),
            "output_suffixes": [
                str(item).strip().lower()
                for item in (check.get("output_suffixes") or [])
                if str(item).strip()
            ],
        }
        if (
            not normalized_check["workflow"]
            or not normalized_check["phase_id"]
            or normalized_check["optimizer_entrypoint"] not in entrypoint_names
            or normalized_check["validator_entrypoint"] not in entrypoint_names
            or _CLI_OPTION.fullmatch(normalized_check["input_option"]) is None
            or _CLI_OPTION.fullmatch(normalized_check["organism_option"]) is None
            or _CLI_OPTION.fullmatch(normalized_check["output_option"]) is None
            or not normalized_check["output_suffixes"]
            or any(
                not suffix.startswith(".")
                or "/" in suffix
                or "\\" in suffix
                for suffix in normalized_check["output_suffixes"]
            )
        ):
            raise SkillExecutionContractError(
                f"run_command.lineage_checks[{index}] is malformed"
            )
        lineage_checks.append(normalized_check)

    return {
        "entrypoints": entrypoints,
        "shell_policy": shell_policy,
        "activation": activation,
        "entrypoint_scope": entrypoint_scope,
        "canonical_entrypoint_order": canonical_entrypoint_order,
        "trusted_inputs": trusted_inputs,
        "lineage_checks": lineage_checks,
    }


def _standalone_zero_sequence_recovery(
    value: Any,
    *,
    owner_skill: str,
    command_contract: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Validate one Skill-owned fallback for bounded standalone recovery.

    In addition to a successful empty search, a provider may publish an exact
    structured recoverable outcome in its Skill-owned outcomes contract (for
    example, a deployment-disabled source).  The recovery is accepted only
    when this execution contract names the transition id and that transition
    independently authorizes the same recovery Skill.  A free-text error or an
    unbound ``fallback_allowed`` flag never creates recovery authority.
    """

    if value is None:
        return None
    required_fields = {
        "trigger",
        "skill_name",
        "entrypoint",
        "completion_evidence",
    }
    allowed_fields = required_fields | {"outcome_transition_ids"}
    if (
        not isinstance(value, Mapping)
        or not required_fields.issubset(value)
        or set(value) - allowed_fields
    ):
        raise SkillExecutionContractError(
            "standalone_zero_sequence_recovery must contain the declared "
            "recovery fields and optional outcome_transition_ids"
        )
    if not isinstance(command_contract, Mapping) or command_contract.get(
        "activation"
    ) != "standalone_sequence_search":
        raise SkillExecutionContractError(
            "standalone_zero_sequence_recovery requires a "
            "standalone_sequence_search run_command"
        )
    trigger = str(value.get("trigger") or "").strip()
    completion_evidence = str(value.get("completion_evidence") or "").strip()
    if trigger != "zero_sequence" or completion_evidence != "sequence_bearing":
        raise SkillExecutionContractError(
            "standalone_zero_sequence_recovery has an unsupported trigger or "
            "completion_evidence"
        )
    recovery_skill = str(value.get("skill_name") or "").strip()
    if _SKILL_ID.fullmatch(recovery_skill) is None:
        raise SkillExecutionContractError(
            "standalone_zero_sequence_recovery.skill_name is invalid"
        )
    metadata = skill_manager.get_skill(recovery_skill)
    if metadata is None:
        raise SkillExecutionContractError(
            "standalone_zero_sequence_recovery references an uninstalled Skill"
        )
    relative_entrypoint = _relative_skill_resource(
        value.get("entrypoint"),
        field="standalone_zero_sequence_recovery.entrypoint",
    )
    skill_path = _relative_skill_resource(
        metadata.path or metadata.name,
        field="standalone_zero_sequence_recovery.skill_name",
    )
    sandbox_path = f"/home/user/skills/{skill_path}/{relative_entrypoint}"
    matching = [
        entrypoint
        for entrypoint in command_contract.get("entrypoints") or []
        if isinstance(entrypoint, Mapping)
        and str(entrypoint.get("sandbox_path") or "").strip() == sandbox_path
        and str(entrypoint.get("skill_name") or "").strip() == metadata.name
    ]
    if len(matching) != 1:
        raise SkillExecutionContractError(
            "standalone_zero_sequence_recovery entrypoint must be declared "
            "exactly once by run_command.entrypoints"
        )
    completion = matching[0].get("standalone_completion")
    if (
        not isinstance(completion, Mapping)
        or completion.get("positive_evidence") != completion_evidence
        or completion.get("zero_result") != "complete_no_match"
    ):
        raise SkillExecutionContractError(
            "standalone_zero_sequence_recovery entrypoint must declare matching "
            "positive evidence and complete_no_match zero-result handling"
        )

    outcome_transition_ids = _identifier_list(
        value.get("outcome_transition_ids"),
        field="standalone_zero_sequence_recovery.outcome_transition_ids",
        pattern=_ROLE_ID,
    )
    if outcome_transition_ids:
        outcome_contract = load_skill_outcome_contract(owner_skill)
        if not isinstance(outcome_contract, Mapping):
            raise SkillExecutionContractError(
                "standalone_zero_sequence_recovery outcome transitions require "
                "an installed owner outcomes contract"
            )
        transitions = {
            str(item.get("id") or "").strip(): item
            for item in outcome_contract.get("transitions") or []
            if isinstance(item, Mapping)
        }
        for transition_id in outcome_transition_ids:
            transition = transitions.get(transition_id)
            effects = (
                transition.get("effects")
                if isinstance(transition, Mapping)
                else None
            )
            payload_match = (
                transition.get("payload_match")
                if isinstance(transition, Mapping)
                else None
            )
            declared_recovery_skills = {
                str(item or "").strip()
                for item in (
                    transition.get("recovery_skills") or []
                    if isinstance(transition, Mapping)
                    else []
                )
                if str(item or "").strip()
            }
            if (
                not isinstance(transition, Mapping)
                or transition.get("tool_name") != "run_command"
                or not isinstance(effects, Mapping)
                or effects.get("failure_disposition") != "recover"
                or not isinstance(payload_match, Mapping)
                or payload_match.get("fallback_allowed") is not True
                or recovery_skill not in declared_recovery_skills
            ):
                raise SkillExecutionContractError(
                    "standalone_zero_sequence_recovery outcome transition is "
                    "missing exact recover authority for the declared Skill: "
                    + transition_id
                )

    normalized: dict[str, Any] = {
        "trigger": trigger,
        "skill_name": metadata.name,
        "entrypoint": relative_entrypoint,
        "sandbox_path": sandbox_path,
        "completion_evidence": completion_evidence,
    }
    if outcome_transition_ids:
        normalized["outcome_transition_ids"] = outcome_transition_ids
    return normalized


def _delegated_interactions(
    value: Any,
    *,
    owner_skill: str,
) -> list[dict[str, Any]]:
    """Validate exact provider interactions delegated by an assigned Skill.

    Delegation is intentionally one hop and binding-specific.  Naming a provider
    Skill does not authorize every interaction it owns: the provider owner,
    contract id, interaction id, path, and content hash must all match the
    installed resource.
    """

    if value is None:
        return []
    if not isinstance(value, list):
        raise SkillExecutionContractError(
            "delegated_interactions must be an array"
        )

    result: list[dict[str, Any]] = []
    seen_interactions: set[tuple[str, str, str]] = set()
    for index, item in enumerate(value):
        field = f"delegated_interactions[{index}]"
        if not isinstance(item, Mapping):
            raise SkillExecutionContractError(f"{field} must be an object")
        expected_fields = {
            "owner_skill",
            "contract_id",
            "interaction_id",
            "path",
            "sha256",
        }
        if set(item) != expected_fields:
            raise SkillExecutionContractError(
                f"{field} must contain exactly the delegated interaction fields"
            )

        delegated_owner = str(item.get("owner_skill") or "").strip()
        if (
            _SKILL_ID.fullmatch(delegated_owner) is None
            or delegated_owner == owner_skill
        ):
            raise SkillExecutionContractError(
                f"{field}.owner_skill must name a different installed Skill"
            )
        metadata = skill_manager.get_skill(delegated_owner)
        if metadata is None:
            raise SkillExecutionContractError(
                f"{field}.owner_skill references an uninstalled Skill: "
                + delegated_owner
            )
        delegated_owner = metadata.name

        contract_id = str(item.get("contract_id") or "").strip()
        if _INTERACTION_ID.fullmatch(contract_id) is None:
            raise SkillExecutionContractError(
                f"{field}.contract_id must be a stable identifier"
            )
        interaction_id = str(item.get("interaction_id") or "").strip()
        if _INTERACTION_ID.fullmatch(interaction_id) is None:
            raise SkillExecutionContractError(
                f"{field}.interaction_id must be a stable identifier"
            )

        raw_path = str(item.get("path") or "").strip()
        relative_path = Path(raw_path)
        if (
            not raw_path
            or "\x00" in raw_path
            or relative_path.is_absolute()
            or ".." in relative_path.parts
            or len(relative_path.parts) < 4
            or relative_path.parts[0] != "skills"
            or relative_path.parts[1] != delegated_owner
            or relative_path.suffix != ".json"
        ):
            raise SkillExecutionContractError(
                f"{field}.path must stay inside its delegated owner Skill"
            )
        normalized_path = relative_path.as_posix()
        resolved_path = (_REPO_ROOT / relative_path).resolve()
        delegated_root = (_SKILLS_ROOT / delegated_owner).resolve()
        if not resolved_path.is_relative_to(delegated_root):
            raise SkillExecutionContractError(
                f"{field}.path escapes its delegated owner Skill"
            )

        digest = str(item.get("sha256") or "").strip().lower()
        if _SHA256.fullmatch(digest) is None:
            raise SkillExecutionContractError(
                f"{field}.sha256 must be sha256:<64 lowercase hex>"
            )
        try:
            raw_bytes = resolved_path.read_bytes()
            manifest = json.loads(raw_bytes.decode("utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise SkillExecutionContractError(
                f"{field} references an unavailable interaction contract"
            ) from exc
        actual_digest = "sha256:" + hashlib.sha256(raw_bytes).hexdigest()
        if digest != actual_digest:
            raise SkillExecutionContractError(
                f"{field} interaction contract hash does not match"
            )
        if (
            not isinstance(manifest, Mapping)
            or manifest.get("schema_version") != _INTERACTION_CONTRACT_SCHEMA
            or str(manifest.get("owner_skill") or "").strip()
            != delegated_owner
            or str(manifest.get("contract_id") or "").strip() != contract_id
            or not isinstance(manifest.get("interactions"), Mapping)
            or interaction_id not in manifest["interactions"]
        ):
            raise SkillExecutionContractError(
                f"{field} does not match its interaction contract artifact"
            )

        identity = (delegated_owner, contract_id, interaction_id)
        if identity in seen_interactions:
            raise SkillExecutionContractError(
                "delegated_interactions contains a duplicate interaction"
            )
        seen_interactions.add(identity)
        result.append(
            {
                "owner_skill": delegated_owner,
                "contract_id": contract_id,
                "interaction_id": interaction_id,
                "path": normalized_path,
                "sha256": actual_digest,
            }
        )
    return result


def _relative_contract_path(skill_name: str) -> tuple[str, Path] | None:
    metadata = skill_manager.get_skill(skill_name)
    if metadata is None:
        return None
    relative_skill = Path(metadata.path or metadata.name)
    if relative_skill.is_absolute() or ".." in relative_skill.parts:
        raise SkillExecutionContractError("skill path escapes the installed Skill root")
    relative = Path("skills") / relative_skill / "contracts" / "execution.v1.json"
    absolute = (_REPO_ROOT / relative).resolve()
    skills_root = _SKILLS_ROOT.resolve()
    if absolute != skills_root and not absolute.is_relative_to(skills_root):
        raise SkillExecutionContractError("execution contract path escapes Skills")
    return relative.as_posix(), absolute


@lru_cache(maxsize=256)
def load_skill_execution_contract(skill_name: str) -> dict[str, Any] | None:
    """Load one optional Skill-owned execution contract.

    ``None`` means the Skill has no additional runtime tool policy.  It does not
    authorize the controller to infer one from the Skill name or prose.
    """

    resolved = _relative_contract_path(str(skill_name or "").strip())
    if resolved is None:
        return None
    relative_path, path = resolved
    if not path.is_file():
        return None
    try:
        raw_bytes = path.read_bytes()
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SkillExecutionContractError(
            f"invalid Skill execution contract: {relative_path}"
        ) from exc
    if not isinstance(payload, Mapping):
        raise SkillExecutionContractError("Skill execution contract must be an object")
    contract = copy.deepcopy(dict(payload))
    if contract.get("schema_version") != _SCHEMA_VERSION:
        raise SkillExecutionContractError("unsupported Skill execution contract schema")

    metadata = skill_manager.get_skill(skill_name)
    expected_skill = metadata.name if metadata is not None else str(skill_name).strip()
    if str(contract.get("skill_name") or "").strip() != expected_skill:
        raise SkillExecutionContractError(
            "Skill execution contract owner does not match its installed Skill"
        )
    boundary = str(contract.get("tool_boundary") or "").strip()
    if boundary not in _BOUNDARIES:
        raise SkillExecutionContractError(
            "Skill execution contract has an unsupported tool_boundary"
        )

    required = _string_list(contract.get("required_tools"), field="required_tools")
    optional = _string_list(contract.get("optional_tools"), field="optional_tools")
    forbidden = _string_list(contract.get("forbidden_tools"), field="forbidden_tools")
    required_skill_reads = _required_skill_reads(
        contract.get("required_skill_reads"),
        owner_skill=expected_skill,
    )
    overlaps = (
        (set(required) & set(optional))
        | (set(required) & set(forbidden))
        | (set(optional) & set(forbidden))
    )
    if overlaps:
        raise SkillExecutionContractError(
            "Skill execution contract tool sets overlap: "
            + ", ".join(sorted(overlaps))
        )
    if boundary == "exact" and not required and not optional:
        raise SkillExecutionContractError("exact tool boundary cannot be empty")
    if required_skill_reads and "read_skill_file" not in set(required) | set(optional):
        raise SkillExecutionContractError(
            "required_skill_reads requires read_skill_file in the tool boundary"
        )

    contract["required_tools"] = required
    contract["optional_tools"] = optional
    contract["forbidden_tools"] = forbidden
    contract["required_skill_reads"] = required_skill_reads
    contract["run_command"] = _run_command_contract(
        contract.get("run_command"),
        owner_skill=expected_skill,
    )
    contract["standalone_zero_sequence_recovery"] = (
        _standalone_zero_sequence_recovery(
            contract.get("standalone_zero_sequence_recovery"),
            owner_skill=expected_skill,
            command_contract=contract.get("run_command"),
        )
    )
    contract["delegated_interactions"] = _delegated_interactions(
        contract.get("delegated_interactions"),
        owner_skill=expected_skill,
    )
    contract["contract_ref"] = {
        "path": relative_path,
        "sha256": "sha256:" + hashlib.sha256(raw_bytes).hexdigest(),
    }
    return contract


def skill_execution_contracts(skill_names: Iterable[str]) -> list[dict[str, Any]]:
    """Return unique contracts for canonical installed Skill identities."""

    result: list[dict[str, Any]] = []
    for name in skill_manager.canonicalize_skill_names(list(skill_names)):
        contract = load_skill_execution_contract(name)
        if contract is not None:
            result.append(contract)
    return result


def standalone_zero_sequence_recovery_for_skill(
    skill_name: str,
) -> dict[str, Any] | None:
    """Return the validated empty-result fallback declared by one Skill."""

    contract = load_skill_execution_contract(skill_name)
    recovery = (
        contract.get("standalone_zero_sequence_recovery")
        if isinstance(contract, Mapping)
        else None
    )
    return dict(recovery) if isinstance(recovery, Mapping) else None


def skill_execution_contract_delegates_interaction(
    skill_names: Iterable[str],
    binding: Mapping[str, Any],
) -> bool:
    """Return whether one directly assigned Skill delegates an exact binding.

    Only the execution contracts belonging to ``skill_names`` are considered.
    Delegated owners are never traversed, so a provider cannot extend the
    active Todo's authority through a second delegation hop.
    """

    owner_skill = str(binding.get("owner_skill") or "").strip()
    contract_id = str(binding.get("contract_id") or "").strip()
    interaction_id = str(binding.get("interaction_id") or "").strip()
    path = str(binding.get("path") or "").strip()
    digest = str(binding.get("sha256") or "").strip().lower()
    if not all((owner_skill, contract_id, interaction_id, path, digest)):
        return False

    for contract in skill_execution_contracts(skill_names):
        for delegated in contract.get("delegated_interactions") or []:
            if (
                delegated.get("owner_skill") == owner_skill
                and delegated.get("contract_id") == contract_id
                and delegated.get("interaction_id") == interaction_id
                and delegated.get("path") == path
                and delegated.get("sha256") == digest
            ):
                return True
    return False


def clear_skill_execution_contract_cache() -> None:
    load_skill_execution_contract.cache_clear()


__all__ = [
    "SkillExecutionContractError",
    "clear_skill_execution_contract_cache",
    "load_skill_execution_contract",
    "skill_execution_contract_delegates_interaction",
    "skill_execution_contracts",
    "standalone_sequence_search_entrypoints_for_todo",
    "standalone_sequence_search_contract_is_active",
    "standalone_sequence_search_contract_supports_todo",
    "standalone_sequence_search_mode_is_declared",
    "standalone_sequence_search_owner_for_todo",
    "standalone_zero_sequence_recovery_for_skill",
]
