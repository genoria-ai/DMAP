"""Load hash-bound interaction contracts owned by installed skills.

Scientific tools declare which interaction a result requires.  This module
validates that declaration and materializes the declared review copy and
controls without inferring a domain, input kind, or action from prose.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

from agent_worker.skill_execution_contract import (
    SkillExecutionContractError,
    skill_execution_contract_delegates_interaction,
)


_REPO_ROOT = Path(__file__).resolve().parents[1]
_BINDING_SCHEMA = "skill_interaction_binding.v1"
_CONTRACT_SCHEMA = "skill_interaction_contract.v1"
_COMPATIBILITY_SCHEMA = "skill_interaction_compatibility.v1"
_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{2,127}$")
_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_SUPPORTED_KINDS = {"input", "review", "selection"}
_SUPPORTED_FIELD_POLICIES = {"exact", "subset_of_parameter_catalog", "none"}
_SUPPORTED_PARAM_TYPES = {"number", "select", "slider", "text", "textarea"}
_SUPPORTED_PARAM_COERCIONS = {"boolean", "integer", "number", "string"}
_SUPPORTED_RESUME_KINDS = {
    "agent_retry",
    "decision",
    "typed_params",
    "verified_upload",
}
_SUPPORTED_ACTION_EFFECTS = {"approve", "revise", "cancel"}
_SUPPORTED_CONFIRMATION_MODES = {"none", "required_for_extensions"}
_PRODUCER_BOUND_OPTIONS_SCHEMA = "skill_producer_bound_review_options.v1"
_FIELD_RE = re.compile(r"^[a-z][a-z0-9_]{0,127}$")
_SELECTION_FORMATS = {
    "boolean",
    "non_empty_string",
    "positive_integer",
    "sha256_hex",
    "sha256_prefixed",
}
_SELECTION_COLUMN_KINDS = {"text", "length_bp", "short_hash", "eligibility"}


class SkillInteractionContractError(ValueError):
    """A declared skill interaction cannot be trusted or materialized."""


def _field_name(value: Any, *, field: str) -> str:
    name = str(value or "").strip()
    if _FIELD_RE.fullmatch(name) is None:
        raise SkillInteractionContractError(
            f"skill interaction contract has invalid {field}"
        )
    return name


def _field_names(value: Any, *, field: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field} list"
        )
    names = [
        _field_name(item, field=f"{field}[{index}]")
        for index, item in enumerate(value)
    ]
    if len(names) != len(set(names)):
        raise SkillInteractionContractError(
            f"skill interaction contract has duplicate {field}"
        )
    return names


def _selection_requirement(value: Any, *, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field} object"
        )
    result = copy.deepcopy(dict(value))
    result["source_fields"] = _field_names(
        result.get("source_fields"), field=f"{field}.source_fields"
    )
    value_format = str(result.get("format") or "").strip()
    if value_format not in _SELECTION_FORMATS:
        raise SkillInteractionContractError(
            f"skill interaction contract has unsupported {field}.format"
        )
    result["format"] = value_format
    return result


def _selection_control(
    value: Any,
    *,
    field: str,
    review_type: str,
) -> dict[str, Any]:
    """Validate one Skill-owned selectable-table and response declaration."""

    if not isinstance(value, Mapping):
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field} object"
        )
    result = copy.deepcopy(dict(value))
    if result.get("schema_version") != "skill_row_selection.v1":
        raise SkillInteractionContractError(
            f"skill interaction contract has unsupported {field}.schema_version"
        )
    result["collection_field"] = _field_name(
        result.get("collection_field"), field=f"{field}.collection_field"
    )
    result["row_id_field"] = _field_name(
        result.get("row_id_field"), field=f"{field}.row_id_field"
    )
    cardinality = result.get("cardinality")
    if not isinstance(cardinality, Mapping):
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field}.cardinality"
        )
    minimum = cardinality.get("min")
    maximum = cardinality.get("max")
    dynamic_maximum = maximum == "eligible_count"
    if (
        isinstance(minimum, bool)
        or not isinstance(minimum, int)
        or minimum < 1
        or (
            not dynamic_maximum
            and (
                isinstance(maximum, bool)
                or not isinstance(maximum, int)
                or maximum < minimum
                or maximum > 100
            )
        )
    ):
        raise SkillInteractionContractError(
            f"skill interaction contract has invalid {field}.cardinality"
        )
    result["cardinality"] = {"min": minimum, "max": maximum}
    if "max_from_field" in cardinality:
        result["cardinality"]["max_from_field"] = _field_name(
            cardinality["max_from_field"], field=f"{field}.cardinality.max_from_field"
        )
    group_by_field = result.get("group_by_field")
    if group_by_field not in (None, ""):
        result["group_by_field"] = _field_name(
            group_by_field,
            field=f"{field}.group_by_field",
        )
    else:
        result.pop("group_by_field", None)
    require_all_groups = result.get("require_all_groups", False)
    if not isinstance(require_all_groups, bool):
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field}.require_all_groups boolean"
        )
    if require_all_groups and "group_by_field" not in result:
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field}.group_by_field when all groups are required"
        )
    result["require_all_groups"] = require_all_groups

    eligibility = result.get("eligibility")
    if not isinstance(eligibility, Mapping):
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field}.eligibility"
        )
    normalized_eligibility = copy.deepcopy(dict(eligibility))
    normalized_eligibility["field"] = _field_name(
        normalized_eligibility.get("field"),
        field=f"{field}.eligibility.field",
    )
    if not isinstance(normalized_eligibility.get("eligible_value"), bool):
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field}.eligibility.eligible_value boolean"
        )
    normalized_eligibility["exclusion_reason_field"] = _field_name(
        normalized_eligibility.get("exclusion_reason_field"),
        field=f"{field}.eligibility.exclusion_reason_field",
    )
    for key in ("eligible_requirements", "excluded_requirements"):
        raw_requirements = normalized_eligibility.get(key)
        if not isinstance(raw_requirements, list) or not raw_requirements:
            raise SkillInteractionContractError(
                f"skill interaction contract requires {field}.eligibility.{key}"
            )
        normalized_eligibility[key] = [
            _selection_requirement(
                requirement,
                field=f"{field}.eligibility.{key}[{index}]",
            )
            for index, requirement in enumerate(raw_requirements)
        ]
    result["eligibility"] = normalized_eligibility

    response = result.get("response")
    if not isinstance(response, Mapping):
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field}.response"
        )
    normalized_response = copy.deepcopy(dict(response))
    shape = str(normalized_response.get("shape") or "").strip()
    if shape not in {"array", "scalar"}:
        raise SkillInteractionContractError(
            f"skill interaction contract has unsupported {field}.response.shape"
        )
    normalized_response["shape"] = shape
    normalized_response["selection_field"] = _field_name(
        normalized_response.get("selection_field"),
        field=f"{field}.response.selection_field",
    )
    static_fields = normalized_response.get("static_fields")
    if (
        not isinstance(static_fields, Mapping)
        or not static_fields
        or any(
            _FIELD_RE.fullmatch(str(key or "")) is None
            or isinstance(item, (Mapping, list, tuple, set))
            for key, item in static_fields.items()
        )
        or str(static_fields.get("review_type") or "") != review_type
    ):
        raise SkillInteractionContractError(
            f"skill interaction contract has invalid {field}.response.static_fields"
        )
    normalized_response["static_fields"] = copy.deepcopy(dict(static_fields))
    if normalized_response["selection_field"] in static_fields:
        raise SkillInteractionContractError(
            f"skill interaction contract selection field overlaps static response fields at {field}"
        )
    if shape == "array":
        projection = normalized_response.get("row_projection")
        if not isinstance(projection, list) or not projection:
            raise SkillInteractionContractError(
                f"skill interaction contract requires {field}.response.row_projection"
            )
        normalized_projection: list[dict[str, Any]] = []
        output_fields: set[str] = set()
        for index, item in enumerate(projection):
            if not isinstance(item, Mapping):
                raise SkillInteractionContractError(
                    f"skill interaction contract requires {field}.response.row_projection[{index}]"
                )
            output_field = _field_name(
                item.get("output_field"),
                field=f"{field}.response.row_projection[{index}].output_field",
            )
            if output_field in output_fields:
                raise SkillInteractionContractError(
                    f"skill interaction contract has duplicate response projection at {field}"
                )
            output_fields.add(output_field)
            normalized_projection.append(
                {
                    "output_field": output_field,
                    "source_fields": _field_names(
                        item.get("source_fields"),
                        field=(
                            f"{field}.response.row_projection[{index}].source_fields"
                        ),
                    ),
                }
            )
        normalized_response["row_projection"] = normalized_projection
        normalized_response.pop("source_fields", None)
    else:
        normalized_response["source_fields"] = _field_names(
            normalized_response.get("source_fields"),
            field=f"{field}.response.source_fields",
        )
        normalized_response.pop("row_projection", None)
    result["response"] = normalized_response

    display = result.get("display")
    if not isinstance(display, Mapping):
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field}.display"
        )
    normalized_display = copy.deepcopy(dict(display))
    for key in (
        "title",
        "question",
        "help",
        "submit_label",
        "selection_hint",
        "eligible_label",
        "excluded_label",
    ):
        normalized_display[key] = _required_text(
            normalized_display.get(key), field=f"{field}.display.{key}"
        )
    columns = normalized_display.get("columns")
    if not isinstance(columns, list) or not columns:
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field}.display.columns"
        )
    normalized_columns: list[dict[str, Any]] = []
    for index, column in enumerate(columns):
        if not isinstance(column, Mapping):
            raise SkillInteractionContractError(
                f"skill interaction contract requires {field}.display.columns[{index}]"
            )
        kind = str(column.get("kind") or "text").strip()
        if kind not in _SELECTION_COLUMN_KINDS:
            raise SkillInteractionContractError(
                f"skill interaction contract has unsupported {field}.display.columns[{index}].kind"
            )
        normalized_column = {
            "label": _required_text(
                column.get("label"),
                field=f"{field}.display.columns[{index}].label",
            ),
            "kind": kind,
        }
        if kind != "eligibility":
            normalized_column["source_fields"] = _field_names(
                column.get("source_fields"),
                field=f"{field}.display.columns[{index}].source_fields",
            )
        normalized_columns.append(normalized_column)
    normalized_display["columns"] = normalized_columns
    recommendation_field = str(
        normalized_display.get("recommendation_field") or ""
    ).strip()
    if recommendation_field:
        normalized_display["recommendation_field"] = _field_name(
            recommendation_field,
            field=f"{field}.display.recommendation_field",
        )
        normalized_display["recommended_label"] = _required_text(
            normalized_display.get("recommended_label"),
            field=f"{field}.display.recommended_label",
        )
    result["display"] = normalized_display
    return result


def _producer_bound_review_options(
    value: Any,
    *,
    field: str,
) -> dict[str, Any]:
    """Validate a declarative projection from producer data to review actions.

    This is intentionally narrower than a general templating language.  One
    producer-owned collection becomes one decision action per row, with exact
    IDs, labels, selection metadata, ordering, and recommendation styling.
    Runtime code never invents or repairs missing rows/options.
    """

    if not isinstance(value, Mapping):
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field} object"
        )
    if value.get("schema_version") != _PRODUCER_BOUND_OPTIONS_SCHEMA:
        raise SkillInteractionContractError(
            f"skill interaction contract has unsupported {field}.schema_version"
        )
    allowed = {
        "schema_version",
        "collection_field",
        "row_id_field",
        "row_label_field",
        "option_id_prefix",
        "option_label_prefix",
        "selection_kind",
        "selection_id_field",
        "recommendation_field",
        "cardinality",
    }
    unknown = set(value) - allowed
    if unknown:
        raise SkillInteractionContractError(
            f"skill interaction contract has unsupported {field} fields"
        )

    option_id_prefix = _required_text(
        value.get("option_id_prefix"), field=f"{field}.option_id_prefix"
    )
    if (
        len(option_id_prefix) > 96
        or re.fullmatch(r"[a-z][a-z0-9_.-]*[_-]", option_id_prefix) is None
    ):
        raise SkillInteractionContractError(
            f"skill interaction contract has invalid {field}.option_id_prefix"
        )
    option_label_prefix = _required_text(
        value.get("option_label_prefix"), field=f"{field}.option_label_prefix"
    )
    if len(option_label_prefix) > 160:
        raise SkillInteractionContractError(
            f"skill interaction contract has invalid {field}.option_label_prefix"
        )

    cardinality = value.get("cardinality")
    if not isinstance(cardinality, Mapping) or set(cardinality) != {"min", "max"}:
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field}.cardinality"
        )
    minimum = cardinality.get("min")
    maximum = cardinality.get("max")
    if (
        isinstance(minimum, bool)
        or not isinstance(minimum, int)
        or minimum < 1
        or isinstance(maximum, bool)
        or not isinstance(maximum, int)
        or maximum < minimum
        or maximum > 100
    ):
        raise SkillInteractionContractError(
            f"skill interaction contract has invalid {field}.cardinality"
        )

    return {
        "schema_version": _PRODUCER_BOUND_OPTIONS_SCHEMA,
        "collection_field": _field_name(
            value.get("collection_field"), field=f"{field}.collection_field"
        ),
        "row_id_field": _field_name(
            value.get("row_id_field"), field=f"{field}.row_id_field"
        ),
        "row_label_field": _field_name(
            value.get("row_label_field"), field=f"{field}.row_label_field"
        ),
        "option_id_prefix": option_id_prefix,
        "option_label_prefix": option_label_prefix,
        "selection_kind": _stable_id(
            value.get("selection_kind"), field=f"{field}.selection_kind"
        ),
        "selection_id_field": _field_name(
            value.get("selection_id_field"), field=f"{field}.selection_id_field"
        ),
        "recommendation_field": _field_name(
            value.get("recommendation_field"),
            field=f"{field}.recommendation_field",
        ),
        "cardinality": {"min": minimum, "max": maximum},
    }


def _required_text(value: Any, *, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field}"
        )
    return text


def _stable_id(value: Any, *, field: str) -> str:
    text = _required_text(value, field=field)
    if _ID_RE.fullmatch(text) is None:
        raise SkillInteractionContractError(
            f"skill interaction contract has invalid {field}"
        )
    return text


def _validate_param(param: Any, *, field: str) -> dict[str, Any]:
    if not isinstance(param, Mapping):
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field} object"
        )
    result = copy.deepcopy(dict(param))
    _stable_id(result.get("name"), field=f"{field}.name")
    _required_text(result.get("label"), field=f"{field}.label")
    param_type = _required_text(result.get("type"), field=f"{field}.type")
    if param_type not in _SUPPORTED_PARAM_TYPES:
        raise SkillInteractionContractError(
            f"skill interaction contract has unsupported {field}.type"
        )
    if not isinstance(result.get("required"), bool):
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field}.required boolean"
        )
    coercion = str(result.get("coerce") or "").strip()
    if coercion and coercion not in _SUPPORTED_PARAM_COERCIONS:
        raise SkillInteractionContractError(
            f"skill interaction contract has unsupported {field}.coerce"
        )
    multiple_of = result.get("multiple_of")
    if multiple_of is not None and (
        isinstance(multiple_of, bool)
        or not isinstance(multiple_of, (int, float))
        or multiple_of <= 0
    ):
        raise SkillInteractionContractError(
            f"skill interaction contract has invalid {field}.multiple_of"
        )
    if param_type == "select":
        options = result.get("options")
        if not isinstance(options, list) or not options:
            raise SkillInteractionContractError(
                f"skill interaction contract requires {field}.options"
            )
        seen: set[str] = set()
        for index, option in enumerate(options):
            if not isinstance(option, Mapping):
                raise SkillInteractionContractError(
                    f"skill interaction contract requires {field}.options[{index}]"
                )
            label = _required_text(
                option.get("label"), field=f"{field}.options[{index}].label"
            )
            value = _required_text(
                option.get("value"), field=f"{field}.options[{index}].value"
            )
            if value in seen or not label:
                raise SkillInteractionContractError(
                    f"skill interaction contract has duplicate {field}.options value"
                )
            seen.add(value)
    return result


def _validate_action(action: Any, *, field: str) -> dict[str, Any]:
    if not isinstance(action, Mapping):
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field} object"
        )
    result = copy.deepcopy(dict(action))
    action_id = _stable_id(result.get("id"), field=f"{field}.id")
    _required_text(result.get("label"), field=f"{field}.label")
    variant = str(result.get("variant") or "secondary").strip()
    if variant not in {"primary", "secondary", "danger"}:
        raise SkillInteractionContractError(
            f"skill interaction contract has invalid {field}.variant"
        )
    result["id"] = action_id
    result["value"] = action_id
    result["variant"] = variant
    resume_kind = str(result.get("resume_kind") or "decision").strip()
    if resume_kind not in _SUPPORTED_RESUME_KINDS:
        raise SkillInteractionContractError(
            f"skill interaction contract has unsupported {field}.resume_kind"
        )
    result["resume_kind"] = resume_kind
    effect = str(result.get("effect") or "").strip()
    if effect:
        if effect not in _SUPPORTED_ACTION_EFFECTS:
            raise SkillInteractionContractError(
                f"skill interaction contract has unsupported {field}.effect"
            )
        result["effect"] = effect
    input_kind = str(result.get("input_kind") or "").strip()
    if input_kind:
        result["input_kind"] = _stable_id(
            input_kind,
            field=f"{field}.input_kind",
        )
    params = result.get("params")
    parameter_source = str(result.get("parameter_source") or "").strip()
    if params is not None and parameter_source:
        raise SkillInteractionContractError(
            f"skill interaction contract cannot combine {field}.params and parameter_source"
        )
    if params is not None:
        if not isinstance(params, list):
            raise SkillInteractionContractError(
                f"skill interaction contract requires {field}.params list"
            )
        result["params"] = [
            _validate_param(param, field=f"{field}.params[{index}]")
            for index, param in enumerate(params)
        ]
    if parameter_source and parameter_source != "declared_required_fields":
        raise SkillInteractionContractError(
            f"skill interaction contract has unsupported {field}.parameter_source"
        )
    if resume_kind == "typed_params" and not (
        result.get("params") or parameter_source
    ):
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field}.params for typed_params"
        )
    if resume_kind in {"typed_params", "verified_upload"} and not input_kind:
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field}.input_kind"
        )
    upload_policy = result.get("upload_policy")
    receipt_canonicalizer = str(
        result.get("receipt_canonicalizer") or ""
    ).strip()
    if resume_kind == "verified_upload":
        if receipt_canonicalizer:
            result["receipt_canonicalizer"] = _stable_id(
                receipt_canonicalizer,
                field=f"{field}.receipt_canonicalizer",
            )
        if not isinstance(upload_policy, Mapping):
            raise SkillInteractionContractError(
                f"skill interaction contract requires {field}.upload_policy"
            )
        accept = upload_policy.get("accept")
        multiple = upload_policy.get("multiple")
        max_files = upload_policy.get("max_files")
        confirmation_policy = upload_policy.get("confirmation_policy")
        confirmation_mode = str(
            (confirmation_policy or {}).get("mode") or ""
        ).strip()
        confirmation_extensions = (
            (confirmation_policy or {}).get("required_for_extensions")
            if isinstance(confirmation_policy, Mapping)
            else None
        )
        if (
            not isinstance(accept, list)
            or not accept
            or any(
                not isinstance(value, str)
                or not value.startswith(".")
                or value != value.lower()
                for value in accept
            )
            or len(set(accept)) != len(accept)
            or not isinstance(multiple, bool)
            or isinstance(max_files, bool)
            or not isinstance(max_files, int)
            or max_files < 1
            or (multiple is False and max_files != 1)
            or not isinstance(confirmation_policy, Mapping)
            or set(confirmation_policy)
            != {"mode", "required_for_extensions"}
            or confirmation_mode not in _SUPPORTED_CONFIRMATION_MODES
            or not isinstance(confirmation_extensions, list)
            or any(
                value not in accept
                for value in confirmation_extensions
            )
            or len(set(confirmation_extensions))
            != len(confirmation_extensions)
            or (
                confirmation_mode == "none"
                and confirmation_extensions
            )
            or (
                confirmation_mode == "required_for_extensions"
                and not confirmation_extensions
            )
        ):
            raise SkillInteractionContractError(
                f"skill interaction contract has invalid {field}.upload_policy"
            )
        result["upload_policy"] = {
            "accept": list(accept),
            "multiple": multiple,
            "max_files": max_files,
            "confirmation_policy": {
                "mode": confirmation_mode,
                "required_for_extensions": list(confirmation_extensions),
            },
        }
        upload_confirmation = result.get("upload_confirmation")
        requires_confirmation = (
            confirmation_mode == "required_for_extensions"
        )
        if requires_confirmation:
            if not isinstance(upload_confirmation, Mapping):
                raise SkillInteractionContractError(
                    f"skill interaction contract requires {field}.upload_confirmation"
                )
            confirmation = copy.deepcopy(dict(upload_confirmation))
            for copy_field in (
                "title",
                "message_template",
                "confirm_label",
                "cancel_label",
            ):
                _required_text(
                    confirmation.get(copy_field),
                    field=f"{field}.upload_confirmation.{copy_field}",
                )
            if "{file_name}" not in str(confirmation["message_template"]):
                raise SkillInteractionContractError(
                    f"skill interaction contract requires {field}.upload_confirmation.message_template file_name token"
                )
            metadata_payload = confirmation.get("metadata_payload")
            if (
                not isinstance(metadata_payload, Mapping)
                or not metadata_payload
                or any(
                    _ID_RE.fullmatch(str(key or "")) is None
                    or isinstance(value, (Mapping, list, tuple, set))
                    for key, value in metadata_payload.items()
                )
            ):
                raise SkillInteractionContractError(
                    f"skill interaction contract has invalid {field}.upload_confirmation.metadata_payload"
                )
            confirmation["metadata_payload"] = copy.deepcopy(
                dict(metadata_payload)
            )
            result["upload_confirmation"] = confirmation
        elif upload_confirmation is not None:
            raise SkillInteractionContractError(
                f"skill interaction contract permits {field}.upload_confirmation only when topology confirmation is required"
            )
    elif upload_policy is not None or receipt_canonicalizer:
        raise SkillInteractionContractError(
            f"skill interaction contract permits upload policy/canonicalizer only for verified_upload at {field}"
        )
    conditional = result.get("conditional_requirements") or []
    if not isinstance(conditional, list):
        raise SkillInteractionContractError(
            f"skill interaction contract requires {field}.conditional_requirements list"
        )
    validated_conditional: list[dict[str, Any]] = []
    for index, rule in enumerate(conditional):
        if not isinstance(rule, Mapping):
            raise SkillInteractionContractError(
                f"skill interaction contract requires {field}.conditional_requirements[{index}]"
            )
        when = rule.get("when")
        required = rule.get("required")
        if (
            not isinstance(when, Mapping)
            or not isinstance(required, list)
            or not required
        ):
            raise SkillInteractionContractError(
                f"skill interaction contract has malformed {field}.conditional_requirements[{index}]"
            )
        when_field = _stable_id(
            when.get("field"),
            field=f"{field}.conditional_requirements[{index}].when.field",
        )
        when_value = _required_text(
            when.get("equals"),
            field=f"{field}.conditional_requirements[{index}].when.equals",
        )
        required_fields = [
            _stable_id(
                value,
                field=f"{field}.conditional_requirements[{index}].required",
            )
            for value in required
        ]
        validated_conditional.append(
            {
                "when": {"field": when_field, "equals": when_value},
                "required": required_fields,
            }
        )
    result["conditional_requirements"] = validated_conditional
    return result


def _validate_manifest(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, Mapping) or payload.get("schema_version") != (
        _CONTRACT_SCHEMA
    ):
        raise SkillInteractionContractError(
            "skill interaction contract schema is unsupported"
        )
    result = copy.deepcopy(dict(payload))
    _stable_id(result.get("contract_id"), field="contract_id")
    _stable_id(result.get("owner_skill"), field="owner_skill")
    interactions = result.get("interactions")
    if not isinstance(interactions, Mapping) or not interactions:
        raise SkillInteractionContractError(
            "skill interaction contract requires interactions"
        )
    parameter_catalog = result.get("parameter_catalog") or {}
    if not isinstance(parameter_catalog, Mapping):
        raise SkillInteractionContractError(
            "skill interaction contract requires parameter_catalog object"
        )
    validated_catalog: dict[str, dict[str, Any]] = {}
    for name, spec in parameter_catalog.items():
        stable_name = _stable_id(name, field="parameter_catalog field")
        merged = dict(spec) if isinstance(spec, Mapping) else {}
        merged["name"] = stable_name
        merged.setdefault("required", True)
        validated_catalog[stable_name] = _validate_param(
            merged, field=f"parameter_catalog.{stable_name}"
        )
    result["parameter_catalog"] = validated_catalog

    validated_interactions: dict[str, dict[str, Any]] = {}
    for interaction_id, raw in interactions.items():
        stable_interaction_id = _stable_id(
            interaction_id, field="interactions id"
        )
        if not isinstance(raw, Mapping):
            raise SkillInteractionContractError(
                f"skill interaction contract requires interactions.{stable_interaction_id}"
            )
        interaction = copy.deepcopy(dict(raw))
        kind = _required_text(
            interaction.get("kind"),
            field=f"interactions.{stable_interaction_id}.kind",
        )
        if kind not in _SUPPORTED_KINDS:
            raise SkillInteractionContractError(
                f"skill interaction contract has unsupported interactions.{stable_interaction_id}.kind"
            )
        _stable_id(
            interaction.get("review_type"),
            field=f"interactions.{stable_interaction_id}.review_type",
        )
        _required_text(
            interaction.get("summary"),
            field=f"interactions.{stable_interaction_id}.summary",
        )
        _required_text(
            interaction.get("reasoning"),
            field=f"interactions.{stable_interaction_id}.reasoning",
        )
        policy = str(interaction.get("required_field_policy") or "none").strip()
        if policy not in _SUPPORTED_FIELD_POLICIES:
            raise SkillInteractionContractError(
                f"skill interaction contract has unsupported interactions.{stable_interaction_id}.required_field_policy"
            )
        raw_fields = interaction.get("required_fields") or []
        if not isinstance(raw_fields, list):
            raise SkillInteractionContractError(
                f"skill interaction contract requires interactions.{stable_interaction_id}.required_fields list"
            )
        required_fields = [
            _stable_id(value, field=f"interactions.{stable_interaction_id}.required_fields")
            for value in raw_fields
        ]
        if len(set(required_fields)) != len(required_fields):
            raise SkillInteractionContractError(
                f"skill interaction contract has duplicate interactions.{stable_interaction_id}.required_fields"
            )
        if policy == "exact" and not required_fields:
            raise SkillInteractionContractError(
                f"skill interaction contract exact field policy requires fields"
            )
        producer_options_raw = interaction.get("producer_bound_options")
        producer_options = None
        if producer_options_raw is not None:
            if kind != "review":
                raise SkillInteractionContractError(
                    f"skill interaction contract permits producer-bound options only for review interactions at interactions.{stable_interaction_id}"
                )
            producer_options = _producer_bound_review_options(
                producer_options_raw,
                field=f"interactions.{stable_interaction_id}.producer_bound_options",
            )
            interaction["producer_bound_options"] = producer_options

        actions = interaction.get("actions", [])
        if not isinstance(actions, list) or (
            kind != "selection" and not actions and producer_options is None
        ):
            raise SkillInteractionContractError(
                f"skill interaction contract requires interactions.{stable_interaction_id}.actions"
            )
        if producer_options is not None and actions:
            raise SkillInteractionContractError(
                f"skill interaction contract cannot combine static actions and producer-bound options at interactions.{stable_interaction_id}"
            )
        if kind == "selection" and actions:
            raise SkillInteractionContractError(
                f"skill interaction contract selection controls cannot declare option actions at interactions.{stable_interaction_id}"
            )
        validated_actions = [
            _validate_action(
                action,
                field=f"interactions.{stable_interaction_id}.actions[{index}]",
            )
            for index, action in enumerate(actions)
        ]
        action_ids = [action["id"] for action in validated_actions]
        if len(set(action_ids)) != len(action_ids):
            raise SkillInteractionContractError(
                f"skill interaction contract has duplicate interactions.{stable_interaction_id}.actions"
            )
        effects = [
            str(action.get("effect") or "")
            for action in validated_actions
        ]
        if kind == "input" and any(effects):
            raise SkillInteractionContractError(
                f"skill interaction contract input actions cannot approve or cancel a review"
            )
        if kind == "review" and producer_options is None and (
            any(not effect for effect in effects) or "approve" not in effects
        ):
            raise SkillInteractionContractError(
                f"skill interaction contract review actions require explicit effects"
            )
        if kind == "selection":
            interaction["selection"] = _selection_control(
                interaction.get("selection"),
                field=f"interactions.{stable_interaction_id}.selection",
                review_type=str(interaction["review_type"]),
            )
        elif interaction.get("selection") is not None:
            raise SkillInteractionContractError(
                f"skill interaction contract permits selection only for selection interactions at interactions.{stable_interaction_id}"
            )
        if any(
            action.get("parameter_source") == "declared_required_fields"
            for action in validated_actions
        ) and not validated_catalog:
            raise SkillInteractionContractError(
                f"skill interaction contract requires a parameter_catalog for interactions.{stable_interaction_id}"
            )
        interaction["required_field_policy"] = policy
        interaction["required_fields"] = required_fields
        interaction["actions"] = validated_actions
        validated_interactions[stable_interaction_id] = interaction
    result["interactions"] = validated_interactions
    return result


def load_skill_interaction(
    binding: Any,
    *,
    allowed_skills: set[str] | None = None,
    expected_kind: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, str]]:
    """Load one exact interaction and return its manifest, entry, and ref."""

    if not isinstance(binding, Mapping) or binding.get("schema_version") != (
        _BINDING_SCHEMA
    ):
        raise SkillInteractionContractError(
            "tool result requires a typed skill interaction binding"
        )
    contract_id = _stable_id(binding.get("contract_id"), field="binding.contract_id")
    interaction_id = _stable_id(
        binding.get("interaction_id"), field="binding.interaction_id"
    )
    owner_skill = _stable_id(
        binding.get("owner_skill"), field="binding.owner_skill"
    )
    path_text = _required_text(binding.get("path"), field="binding.path")
    digest = str(binding.get("sha256") or "").strip().lower()
    if _SHA256_RE.fullmatch(digest) is None:
        raise SkillInteractionContractError(
            "skill interaction binding requires sha256:<64 lowercase hex>"
        )
    path = PurePosixPath(path_text)
    if (
        path.is_absolute()
        or ".." in path.parts
        or len(path.parts) < 4
        or path.parts[0] != "skills"
        or path.parts[1] != owner_skill
        or path.suffix != ".json"
    ):
        raise SkillInteractionContractError(
            "skill interaction binding path is outside its owner skill"
        )
    if allowed_skills is not None and owner_skill not in allowed_skills:
        try:
            delegated = skill_execution_contract_delegates_interaction(
                allowed_skills,
                {
                    "owner_skill": owner_skill,
                    "contract_id": contract_id,
                    "interaction_id": interaction_id,
                    "path": path_text,
                    "sha256": digest,
                },
            )
        except SkillExecutionContractError as exc:
            raise SkillInteractionContractError(
                "assigned Skill interaction delegation is invalid"
            ) from exc
        if not delegated:
            raise SkillInteractionContractError(
                "skill interaction owner is not assigned to the active Todo"
            )
    resolved = (_REPO_ROOT / path_text).resolve()
    owner_root = (_REPO_ROOT / "skills" / owner_skill).resolve()
    if not resolved.is_relative_to(owner_root):
        raise SkillInteractionContractError(
            "skill interaction binding path escaped its owner skill"
        )
    try:
        content = resolved.read_bytes()
    except OSError as exc:
        raise SkillInteractionContractError(
            "skill interaction contract artifact is unavailable"
        ) from exc
    actual_digest = "sha256:" + hashlib.sha256(content).hexdigest()
    if actual_digest != digest:
        raise SkillInteractionContractError(
            "skill interaction contract changed after the tool result was emitted"
        )
    try:
        manifest = _validate_manifest(json.loads(content.decode("utf-8")))
    except (TypeError, ValueError, UnicodeDecodeError) as exc:
        if isinstance(exc, SkillInteractionContractError):
            raise
        raise SkillInteractionContractError(
            "skill interaction contract artifact is invalid JSON"
        ) from exc
    if (
        manifest["contract_id"] != contract_id
        or manifest["owner_skill"] != owner_skill
    ):
        raise SkillInteractionContractError(
            "skill interaction binding identity does not match its artifact"
        )
    interaction = manifest["interactions"].get(interaction_id)
    if not isinstance(interaction, dict):
        raise SkillInteractionContractError(
            "skill interaction binding names an unavailable interaction"
        )
    if expected_kind and interaction.get("kind") != expected_kind:
        raise SkillInteractionContractError(
            "skill interaction kind does not match the runtime boundary"
        )
    return (
        manifest,
        copy.deepcopy(interaction),
        {
            "schema_version": _BINDING_SCHEMA,
            "contract_id": contract_id,
            "interaction_id": interaction_id,
            "owner_skill": owner_skill,
            "path": path_text,
            "sha256": actual_digest,
        },
    )


def materialize_skill_interaction(
    binding: Any,
    *,
    required_fields: list[str] | None = None,
    allowed_skills: set[str] | None = None,
    expected_kind: str | None = None,
) -> dict[str, Any]:
    """Materialize trusted display copy and controls for one declaration."""

    manifest, interaction, reference = load_skill_interaction(
        binding,
        allowed_skills=allowed_skills,
        expected_kind=expected_kind,
    )
    fields = [str(value or "").strip() for value in (required_fields or [])]
    if any(not value or _ID_RE.fullmatch(value) is None for value in fields):
        raise SkillInteractionContractError(
            "skill interaction result contains invalid required field codes"
        )
    fields = list(dict.fromkeys(fields))
    policy = interaction["required_field_policy"]
    declared = interaction["required_fields"]
    if policy == "exact" and fields != declared:
        raise SkillInteractionContractError(
            "tool result required fields do not match the declared interaction"
        )
    catalog = manifest["parameter_catalog"]
    if policy == "subset_of_parameter_catalog" and (
        not fields or any(field not in catalog for field in fields)
    ):
        raise SkillInteractionContractError(
            "tool result required fields are outside the skill parameter catalog"
        )
    if policy == "none" and fields:
        raise SkillInteractionContractError(
            "review interaction does not accept missing input fields"
        )

    actions: list[dict[str, Any]] = []
    for raw_action in interaction["actions"]:
        action = copy.deepcopy(raw_action)
        if action.pop("parameter_source", None) == "declared_required_fields":
            action["params"] = [copy.deepcopy(catalog[field]) for field in fields]
        actions.append(action)
    materialized = {
        "interaction_kind": interaction["kind"],
        "review_type": interaction["review_type"],
        "summary": interaction["summary"],
        "reasoning": interaction["reasoning"],
        "options": actions,
        "contract_metadata": copy.deepcopy(interaction.get("metadata") or {}),
        "interaction_contract": reference,
    }
    if interaction.get("selection") is not None:
        materialized["selection_control"] = copy.deepcopy(
            interaction["selection"]
        )
    return materialized


def _validated_producer_bound_review_options(
    declaration: Mapping[str, Any],
    data: Any,
    options: Any,
) -> list[dict[str, Any]]:
    """Bind every producer-authored action to exactly one declared data row."""

    if not isinstance(data, Mapping):
        raise SkillInteractionContractError(
            "producer-bound review options require an object data payload"
        )
    collection = data.get(declaration["collection_field"])
    if not isinstance(collection, list):
        raise SkillInteractionContractError(
            "producer-bound review option collection is missing"
        )
    minimum = int(declaration["cardinality"]["min"])
    maximum = int(declaration["cardinality"]["max"])
    if not minimum <= len(collection) <= maximum:
        raise SkillInteractionContractError(
            "producer-bound review option collection has invalid cardinality"
        )
    if not isinstance(options, list) or len(options) != len(collection):
        raise SkillInteractionContractError(
            "producer-bound review options do not match their source rows"
        )

    row_ids: list[str] = []
    row_labels: list[str] = []
    for index, row in enumerate(collection):
        if not isinstance(row, Mapping):
            raise SkillInteractionContractError(
                f"producer-bound review option row {index} is not an object"
            )
        row_ids.append(
            _stable_id(
                row.get(declaration["row_id_field"]),
                field=f"producer row {index} id",
            )
        )
        row_labels.append(
            _required_text(
                row.get(declaration["row_label_field"]),
                field=f"producer row {index} label",
            )
        )
    if len(set(row_ids)) != len(row_ids):
        raise SkillInteractionContractError(
            "producer-bound review option rows contain duplicate ids"
        )

    recommendation_value = data.get(declaration["recommendation_field"])
    if recommendation_value in (None, ""):
        recommended_row_id = None
    else:
        recommended_row_id = _stable_id(
            recommendation_value,
            field="producer recommendation id",
        )
        if recommended_row_id not in row_ids:
            raise SkillInteractionContractError(
                "producer recommendation is not present in review option rows"
            )

    normalized: list[dict[str, Any]] = []
    expected_keys = {
        "id",
        "value",
        "label",
        "variant",
        "resume_kind",
        "effect",
        "selection",
    }
    for index, (row_id, row_label, raw_option) in enumerate(
        zip(row_ids, row_labels, options, strict=True)
    ):
        if not isinstance(raw_option, Mapping) or set(raw_option) != expected_keys:
            raise SkillInteractionContractError(
                f"producer-bound review option {index} has an invalid shape"
            )
        expected_id = declaration["option_id_prefix"] + row_id
        expected_label = declaration["option_label_prefix"] + " " + row_label
        expected_variant = (
            "primary" if row_id == recommended_row_id else "secondary"
        )
        selection = raw_option.get("selection")
        expected_selection = {
            "kind": declaration["selection_kind"],
            declaration["selection_id_field"]: row_id,
        }
        if (
            raw_option.get("id") != expected_id
            or raw_option.get("value") != expected_id
            or raw_option.get("label") != expected_label
            or raw_option.get("variant") != expected_variant
            or raw_option.get("resume_kind") != "decision"
            or raw_option.get("effect") != "approve"
            or selection != expected_selection
        ):
            raise SkillInteractionContractError(
                f"producer-bound review option {index} conflicts with its source row"
            )
        normalized.append(copy.deepcopy(dict(raw_option)))
    return normalized


def materialize_skill_review_interaction(
    binding: Any,
    *,
    data: Any,
    options: Any,
    allowed_skills: set[str] | None = None,
) -> dict[str, Any]:
    """Materialize a review and retain only contract-validated dynamic actions."""

    _manifest, interaction, _reference = load_skill_interaction(
        binding,
        allowed_skills=allowed_skills,
        expected_kind="review",
    )
    materialized = materialize_skill_interaction(
        binding,
        required_fields=[],
        allowed_skills=allowed_skills,
        expected_kind="review",
    )
    declaration = interaction.get("producer_bound_options")
    if declaration is None:
        return materialized
    if not isinstance(declaration, Mapping):
        # The manifest validator should make this unreachable, but keeping the
        # boundary explicit prevents permissive behavior after future changes.
        raise SkillInteractionContractError(
            "producer-bound review option declaration is invalid"
        )
    materialized["options"] = _validated_producer_bound_review_options(
        declaration,
        data,
        options,
    )
    return materialized


def _selection_row_value(
    row: Mapping[str, Any],
    source_fields: list[str],
) -> Any:
    for source_field in source_fields:
        value = row.get(source_field)
        if value not in (None, ""):
            return value
    return None


def _selection_value_matches(value: Any, value_format: str) -> bool:
    if value_format == "boolean":
        return isinstance(value, bool)
    if value_format == "non_empty_string":
        return isinstance(value, str) and bool(value.strip())
    if value_format == "positive_integer":
        return (
            isinstance(value, int)
            and not isinstance(value, bool)
            and value > 0
        )
    if value_format == "sha256_hex":
        return bool(
            isinstance(value, str)
            and re.fullmatch(r"[0-9a-fA-F]{64}", value.strip())
        )
    if value_format == "sha256_prefixed":
        return bool(
            isinstance(value, str)
            and re.fullmatch(r"sha256:[0-9a-fA-F]{64}", value.strip())
        )
    return False


def validate_skill_selection_card(
    binding: Any,
    data: Any,
    *,
    allowed_skills: set[str] | None = None,
) -> dict[str, Any]:
    """Validate candidate rows against one exact Skill selection declaration."""

    materialized = materialize_skill_interaction(
        binding,
        allowed_skills=allowed_skills,
        expected_kind="selection",
    )
    if not isinstance(data, Mapping):
        raise SkillInteractionContractError(
            "skill selection card data must be an object"
        )
    control = materialized.get("selection_control")
    if not isinstance(control, Mapping):
        raise SkillInteractionContractError(
            "skill selection interaction has no selection control"
        )
    if str(materialized.get("review_type") or "") != str(
        data.get("review_type") or materialized.get("review_type") or ""
    ):
        raise SkillInteractionContractError(
            "skill selection review type does not match card data"
        )
    collection_field = str(control["collection_field"])
    rows = data.get(collection_field)
    if not isinstance(rows, list) or not rows:
        raise SkillInteractionContractError(
            "skill selection card has no declared candidate collection"
        )
    row_id_field = str(control["row_id_field"])
    eligibility = control["eligibility"]
    eligibility_field = str(eligibility["field"])
    eligible_value = eligibility["eligible_value"]
    exclusion_field = str(eligibility["exclusion_reason_field"])
    seen_ids: set[str] = set()
    eligible_rows: list[dict[str, Any]] = []
    normalized_rows: list[dict[str, Any]] = []
    for index, raw_row in enumerate(rows):
        if not isinstance(raw_row, Mapping):
            raise SkillInteractionContractError(
                f"skill selection candidate row {index} is not an object"
            )
        row = copy.deepcopy(dict(raw_row))
        row_id = row.get(row_id_field)
        if not isinstance(row_id, str) or not row_id.strip():
            raise SkillInteractionContractError(
                f"skill selection candidate row {index} has no stable row id"
            )
        row_id = row_id.strip()
        if row_id in seen_ids:
            raise SkillInteractionContractError(
                "skill selection candidate row ids are not unique"
            )
        seen_ids.add(row_id)
        row[row_id_field] = row_id
        row_eligible = row.get(eligibility_field)
        if not isinstance(row_eligible, bool):
            raise SkillInteractionContractError(
                f"skill selection candidate row {index} has no boolean eligibility"
            )
        requirements = (
            eligibility["eligible_requirements"]
            if row_eligible == eligible_value
            else eligibility["excluded_requirements"]
        )
        if row_eligible == eligible_value and row.get(exclusion_field) not in (
            None,
            "",
        ):
            raise SkillInteractionContractError(
                f"eligible skill selection row {index} has an exclusion reason"
            )
        for requirement in requirements:
            requirement_value = _selection_row_value(
                row, list(requirement["source_fields"])
            )
            if not _selection_value_matches(
                requirement_value, str(requirement["format"])
            ):
                raise SkillInteractionContractError(
                    f"skill selection candidate row {index} violates its declared row contract"
                )
        normalized_rows.append(row)
        if row_eligible == eligible_value:
            eligible_rows.append(row)
    if len(eligible_rows) < int(control["cardinality"]["min"]):
        raise SkillInteractionContractError(
            "skill selection card has too few eligible candidates"
        )
    effective_control = copy.deepcopy(dict(control))
    if effective_control["cardinality"]["max"] == "eligible_count":
        effective_control["cardinality"]["max"] = len(eligible_rows)
    maximum_field = effective_control["cardinality"].pop("max_from_field", None)
    if maximum_field is not None and maximum_field in data:
        maximum_value = data[maximum_field]
        if (
            isinstance(maximum_value, bool)
            or not isinstance(maximum_value, int)
            or not int(control["cardinality"]["min"]) <= maximum_value <= 100
        ):
            raise SkillInteractionContractError("skill selection card has invalid maximum selection bound")
        # Producer-bound context may narrow a Skill's selection surface, never
        # enlarge it. Legacy/unbounded cards retain the installed maximum.
        effective_control["cardinality"]["max"] = min(
            effective_control["cardinality"]["max"], maximum_value
        )
    group_by_field = effective_control.get("group_by_field")
    candidate_groups: list[dict[str, Any]] = []
    if group_by_field:
        grouped_rows: dict[str, list[dict[str, Any]]] = {}
        for index, row in enumerate(normalized_rows):
            group_id = row.get(group_by_field)
            if not isinstance(group_id, str) or not group_id.strip():
                raise SkillInteractionContractError(
                    f"skill selection candidate row {index} has no stable group id"
                )
            normalized_group_id = group_id.strip()
            row[group_by_field] = normalized_group_id
            grouped_rows.setdefault(normalized_group_id, []).append(row)
        candidate_groups = [
            {"group_id": group_id, "rows": copy.deepcopy(group_rows)}
            for group_id, group_rows in grouped_rows.items()
        ]
        if effective_control.get("require_all_groups") is True:
            eligible_group_ids = {
                str(row.get(group_by_field) or "").strip()
                for row in eligible_rows
            }
            missing_eligible_groups = [
                group_id
                for group_id in grouped_rows
                if group_id not in eligible_group_ids
            ]
            if missing_eligible_groups:
                raise SkillInteractionContractError(
                    "skill selection card has a required group with no eligible candidates"
                )
    materialized["selection_control"] = effective_control
    materialized["candidate_rows"] = normalized_rows
    materialized["eligible_rows"] = eligible_rows
    if candidate_groups:
        materialized["candidate_groups"] = candidate_groups
    return materialized


def _parse_selection_response(value: Any) -> dict[str, Any] | None:
    if isinstance(value, Mapping):
        return copy.deepcopy(dict(value))
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return None
    return copy.deepcopy(parsed) if isinstance(parsed, dict) else None


def validate_skill_selection_response(
    binding: Any,
    data: Any,
    response: Any,
    *,
    allowed_skills: set[str] | None = None,
) -> dict[str, Any]:
    """Bind an exact structured response to eligible rows on the reviewed card."""

    validated = validate_skill_selection_card(
        binding,
        data,
        allowed_skills=allowed_skills,
    )
    control = validated["selection_control"]
    response_contract = control["response"]
    payload = _parse_selection_response(response)
    if payload is None:
        raise SkillInteractionContractError(
            "skill selection response must be a structured object"
        )
    selection_field = str(response_contract["selection_field"])
    static_fields = dict(response_contract["static_fields"])
    if set(payload) != {*static_fields, selection_field} or any(
        payload.get(key) != expected for key, expected in static_fields.items()
    ):
        raise SkillInteractionContractError(
            "skill selection response does not match its declared response shape"
        )

    eligible_rows = validated["eligible_rows"]
    selected_rows: list[dict[str, Any]] = []
    if response_contract["shape"] == "array":
        selections = payload.get(selection_field)
        if not isinstance(selections, list):
            raise SkillInteractionContractError(
                "skill selection response requires an array selection"
            )
        projection = list(response_contract["row_projection"])
        expected_fields = {str(item["output_field"]) for item in projection}
        for selected in selections:
            if not isinstance(selected, Mapping) or set(selected) != expected_fields:
                raise SkillInteractionContractError(
                    "skill selection response row has an invalid projection"
                )
            matches = []
            for row in eligible_rows:
                projected = {
                    str(item["output_field"]): _selection_row_value(
                        row, list(item["source_fields"])
                    )
                    for item in projection
                }
                if projected == dict(selected):
                    matches.append(row)
            if len(matches) != 1:
                raise SkillInteractionContractError(
                    "skill selection response does not identify one reviewed row"
                )
            selected_rows.append(copy.deepcopy(matches[0]))
    else:
        selected_value = payload.get(selection_field)
        matches = [
            row
            for row in eligible_rows
            if _selection_row_value(
                row, list(response_contract["source_fields"])
            )
            == selected_value
        ]
        if len(matches) != 1:
            raise SkillInteractionContractError(
                "skill selection response does not identify one reviewed row"
            )
        selected_rows.append(copy.deepcopy(matches[0]))

    minimum = int(control["cardinality"]["min"])
    maximum = int(control["cardinality"]["max"])
    row_id_field = str(control["row_id_field"])
    selected_ids = [str(row[row_id_field]) for row in selected_rows]
    if (
        len(selected_rows) < minimum
        or len(selected_rows) > maximum
        or len(selected_ids) != len(set(selected_ids))
    ):
        raise SkillInteractionContractError(
            "skill selection response violates declared cardinality"
        )
    result = {
        "payload": payload,
        "selected_rows": selected_rows,
        "interaction_contract": validated["interaction_contract"],
        "selection_control": copy.deepcopy(control),
    }
    group_by_field = control.get("group_by_field")
    if group_by_field:
        selected_groups: dict[str, list[dict[str, Any]]] = {}
        for row in selected_rows:
            group_id = str(row.get(group_by_field) or "").strip()
            if not group_id:
                raise SkillInteractionContractError(
                    "skill selection response row has no stable group id"
                )
            selected_groups.setdefault(group_id, []).append(copy.deepcopy(row))
        result["selected_groups"] = [
            {"group_id": group_id, "selected_rows": rows}
            for group_id, rows in selected_groups.items()
        ]
        if control.get("require_all_groups") is True:
            eligible_group_ids = {
                str(row.get(group_by_field) or "").strip()
                for row in eligible_rows
            }
            if set(selected_groups) != eligible_group_ids:
                raise SkillInteractionContractError(
                    "skill selection response must select at least one eligible row from every group"
                )
    return result


def installed_skill_interaction_action_ids(
    *,
    owner_skills: set[str] | None = None,
    review_type: str | None = None,
) -> set[str]:
    """Discover action IDs from valid installed skill contracts.

    This inventory is used only to keep UI control tokens out of scientific
    tool arguments. Review rendering still requires an exact producer-supplied
    path and SHA-256 binding.
    """

    action_ids: set[str] = set()
    skills_root = _REPO_ROOT / "skills"
    for path in skills_root.glob("*/contracts/*.json"):
        owner = path.parent.parent.name
        if owner_skills is not None and owner not in owner_skills:
            continue
        try:
            manifest = _validate_manifest(json.loads(path.read_text("utf-8")))
        except (OSError, TypeError, ValueError, UnicodeDecodeError):
            continue
        if manifest.get("owner_skill") != owner:
            continue
        for interaction in manifest["interactions"].values():
            if review_type and interaction.get("review_type") != review_type:
                continue
            action_ids.update(action["id"] for action in interaction["actions"])
    return action_ids


def installed_skill_interaction_compatibility_actions(
    *,
    owner_skills: set[str] | None = None,
    review_type: str | None = None,
) -> dict[str, str | None]:
    """Load versioned legacy action aliases from installed Skill resources.

    A ``null`` canonical action marks a historical control token that must be
    rejected as scientific input but cannot be translated into a current
    action. Conflicting declarations fail closed by omitting that alias.
    """

    compatibility: dict[str, str | None] = {}
    conflicted: set[str] = set()
    skills_root = _REPO_ROOT / "skills"
    for path in skills_root.glob("*/contracts/*.json"):
        owner = path.parent.parent.name
        if owner_skills is not None and owner not in owner_skills:
            continue
        try:
            payload = json.loads(path.read_text("utf-8"))
        except (OSError, TypeError, ValueError, UnicodeDecodeError):
            continue
        if (
            not isinstance(payload, Mapping)
            or payload.get("schema_version") != _COMPATIBILITY_SCHEMA
            or str(payload.get("owner_skill") or "").strip() != owner
        ):
            continue
        declared_review_type = str(payload.get("review_type") or "").strip()
        if _ID_RE.fullmatch(declared_review_type) is None:
            continue
        if review_type and declared_review_type != review_type:
            continue
        raw_actions = payload.get("legacy_actions")
        if not isinstance(raw_actions, Mapping) or not raw_actions:
            continue
        current_ids = installed_skill_interaction_action_ids(
            owner_skills={owner},
            review_type=declared_review_type,
        )
        for legacy_value, canonical_value in raw_actions.items():
            legacy_id = str(legacy_value or "").strip()
            canonical_id = (
                str(canonical_value).strip()
                if canonical_value is not None
                else None
            )
            if (
                _ID_RE.fullmatch(legacy_id) is None
                or legacy_id in current_ids
                or (
                    canonical_id is not None
                    and (
                        _ID_RE.fullmatch(canonical_id) is None
                        or canonical_id not in current_ids
                    )
                )
            ):
                continue
            if legacy_id in conflicted:
                continue
            if legacy_id in compatibility and compatibility[legacy_id] != canonical_id:
                compatibility.pop(legacy_id, None)
                conflicted.add(legacy_id)
                continue
            compatibility[legacy_id] = canonical_id
    return compatibility


__all__ = [
    "SkillInteractionContractError",
    "load_skill_interaction",
    "materialize_skill_interaction",
    "materialize_skill_review_interaction",
    "installed_skill_interaction_action_ids",
    "installed_skill_interaction_compatibility_actions",
    "validate_skill_selection_card",
    "validate_skill_selection_response",
]
