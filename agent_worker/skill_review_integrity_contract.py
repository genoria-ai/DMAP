"""Load artifact-review evidence rules published by installed Skills.

The worker owns generic integrity mechanics (exact command parsing, digest
validation, revision ordering and review-card binding).  It must not decide
which scientific script is a producer or validator, which artifact roles form
one reviewable revision, or which upstream approval is required.  Those facts
belong to the Skill and are declared in ``contracts/review_integrity.v1.json``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from agent_worker.skill_manager import skill_manager


_REPO_ROOT = Path(__file__).resolve().parents[1]
_SKILLS_ROOT = _REPO_ROOT / "skills"
_SCHEMA_VERSION = "skill_review_integrity.v1"
_REVISION_POLICIES = {
    "all_successful",
    "latest_successful_producer_per_role",
    "latest_canonical_producer_attempt",
}
_IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,127}$")


class SkillReviewIntegrityContractError(ValueError):
    """A Skill-owned review-integrity declaration is malformed."""


def _nonempty_string(value: Any, *, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise SkillReviewIntegrityContractError(f"{field} must be a non-empty string")
    return text


def _string_list(value: Any, *, field: str, allow_empty: bool = True) -> list[str]:
    if value is None:
        result: list[str] = []
    elif not isinstance(value, list):
        raise SkillReviewIntegrityContractError(f"{field} must be an array")
    else:
        result = []
        for index, item in enumerate(value):
            text = _nonempty_string(item, field=f"{field}[{index}]")
            if text in result:
                raise SkillReviewIntegrityContractError(
                    f"{field} contains duplicate {text}"
                )
            result.append(text)
    if not allow_empty and not result:
        raise SkillReviewIntegrityContractError(f"{field} cannot be empty")
    return result


def _selector(value: Any, *, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise SkillReviewIntegrityContractError(f"{field} must be an object")
    allowed = {
        "tool_name",
        "operation_kind",
        "command_script",
        "output_status_path",
        "exclude_sources",
    }
    unknown = set(value) - allowed
    if unknown:
        raise SkillReviewIntegrityContractError(
            f"{field} contains unsupported fields: {', '.join(sorted(unknown))}"
        )
    selector = {
        key: str(value.get(key) or "").strip()
        for key in (
            "tool_name",
            "operation_kind",
            "command_script",
            "output_status_path",
        )
        if str(value.get(key) or "").strip()
    }
    selector["exclude_sources"] = _string_list(
        value.get("exclude_sources"), field=f"{field}.exclude_sources"
    )
    if len(selector) == 1 and "exclude_sources" in selector:
        raise SkillReviewIntegrityContractError(
            f"{field} must declare at least one positive match field"
        )
    return selector


def _validator(value: Any, *, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise SkillReviewIntegrityContractError(f"{field} must be an object")
    selectors_raw = value.get("selectors")
    if not isinstance(selectors_raw, list) or not selectors_raw:
        raise SkillReviewIntegrityContractError(f"{field}.selectors cannot be empty")
    selectors = [
        _selector(item, field=f"{field}.selectors[{index}]")
        for index, item in enumerate(selectors_raw)
    ]
    accepted = _string_list(
        value.get("accepted_statuses"),
        field=f"{field}.accepted_statuses",
        allow_empty=False,
    )
    result: dict[str, Any] = {
        "selectors": selectors,
        "accepted_statuses": [item.lower() for item in accepted],
    }
    input_argument = str(value.get("input_argument") or "").strip()
    binds_to_role = str(value.get("binds_to_role") or "").strip()
    if bool(input_argument) != bool(binds_to_role):
        raise SkillReviewIntegrityContractError(
            f"{field}.input_argument and binds_to_role must be declared together"
        )
    if input_argument:
        result["input_argument"] = input_argument
        result["binds_to_role"] = binds_to_role
    return result


def _artifact_role(value: Any, *, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise SkillReviewIntegrityContractError(f"{field} must be an object")
    role = _nonempty_string(value.get("role"), field=f"{field}.role")
    count = value.get("required_count", 0)
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise SkillReviewIntegrityContractError(
            f"{field}.required_count must be a non-negative integer"
        )
    schema_version = str(value.get("schema_version") or "").strip()
    match_fields = _string_list(
        value.get("match_fields"), field=f"{field}.match_fields"
    )
    required_fields = _string_list(
        value.get("required_fields"), field=f"{field}.required_fields"
    )
    return {
        "role": role,
        "required_count": count,
        "schema_version": schema_version,
        "match_fields": match_fields,
        "required_fields": required_fields,
    }


def _producer(value: Any, *, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise SkillReviewIntegrityContractError(f"{field} must be an object")
    selector = _selector(value.get("selector"), field=f"{field}.selector")
    statuses = _string_list(
        value.get("accepted_output_statuses"),
        field=f"{field}.accepted_output_statuses",
    )
    required_artifacts_raw = value.get("required_artifacts") or []
    if not isinstance(required_artifacts_raw, list):
        raise SkillReviewIntegrityContractError(
            f"{field}.required_artifacts must be an array"
        )
    required_artifacts = [
        _artifact_role(item, field=f"{field}.required_artifacts[{index}]")
        for index, item in enumerate(required_artifacts_raw)
    ]
    return {
        "selector": selector,
        "accepted_output_statuses": [item.lower() for item in statuses],
        "embedded_review_type": str(
            value.get("embedded_review_type") or ""
        ).strip(),
        "required_artifacts": required_artifacts,
        "reset_all_roles": value.get("reset_all_roles") is True,
    }


def _authority_binding(value: Any, *, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise SkillReviewIntegrityContractError(f"{field} must be an object")
    provider = _nonempty_string(value.get("provider"), field=f"{field}.provider")
    binding_path = _nonempty_string(
        value.get("binding_path"), field=f"{field}.binding_path"
    )
    binding_schema = _nonempty_string(
        value.get("binding_schema_version"),
        field=f"{field}.binding_schema_version",
    )
    comparisons_raw = value.get("comparisons")
    if not isinstance(comparisons_raw, list) or not comparisons_raw:
        raise SkillReviewIntegrityContractError(f"{field}.comparisons cannot be empty")
    comparisons: list[dict[str, str]] = []
    for index, item in enumerate(comparisons_raw):
        item_field = f"{field}.comparisons[{index}]"
        if not isinstance(item, Mapping):
            raise SkillReviewIntegrityContractError(f"{item_field} must be an object")
        comparison = {
            key: _nonempty_string(item.get(key), field=f"{item_field}.{key}")
            for key in ("binding_field", "authority_field", "snapshot_key")
        }
        comparisons.append(comparison)
    required_authority = _string_list(
        value.get("required_authority_fields"),
        field=f"{field}.required_authority_fields",
        allow_empty=False,
    )
    aliases_raw = value.get("snapshot_aliases") or {}
    if not isinstance(aliases_raw, Mapping):
        raise SkillReviewIntegrityContractError(
            f"{field}.snapshot_aliases must be an object"
        )
    snapshot_aliases = {
        _nonempty_string(
            source, field=f"{field}.snapshot_aliases source"
        ): _nonempty_string(target, field=f"{field}.snapshot_aliases.{source}")
        for source, target in aliases_raw.items()
    }
    return {
        "provider": provider,
        "binding_path": binding_path,
        "binding_schema_version": binding_schema,
        "comparisons": comparisons,
        "required_authority_fields": required_authority,
        "snapshot_aliases": snapshot_aliases,
        "missing_receipt_code": _nonempty_string(
            value.get("missing_receipt_code"),
            field=f"{field}.missing_receipt_code",
        ),
        "missing_binding_code": _nonempty_string(
            value.get("missing_binding_code"),
            field=f"{field}.missing_binding_code",
        ),
    }


def _profile(value: Any, *, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise SkillReviewIntegrityContractError(f"{field} must be an object")
    review_type = _nonempty_string(value.get("review_type"), field=f"{field}.review_type")
    if _IDENTIFIER.fullmatch(review_type) is None:
        raise SkillReviewIntegrityContractError(
            f"{field}.review_type must be a stable identifier"
        )
    policy = str(value.get("revision_policy") or "all_successful").strip()
    if policy not in _REVISION_POLICIES:
        raise SkillReviewIntegrityContractError(
            f"{field}.revision_policy is unsupported"
        )
    roles_raw = value.get("evidence_roles") or []
    if not isinstance(roles_raw, list):
        raise SkillReviewIntegrityContractError(f"{field}.evidence_roles must be an array")
    roles = [
        _artifact_role(item, field=f"{field}.evidence_roles[{index}]")
        for index, item in enumerate(roles_raw)
    ]
    role_names = [item["role"] for item in roles]
    if len(role_names) != len(set(role_names)):
        raise SkillReviewIntegrityContractError(f"{field}.evidence_roles contains duplicates")
    scope_raw = value.get("todo_scope") or {}
    if not isinstance(scope_raw, Mapping):
        raise SkillReviewIntegrityContractError(f"{field}.todo_scope must be an object")
    todo_scope: dict[str, Any] = {}
    for key, expected in scope_raw.items():
        path = _nonempty_string(key, field=f"{field}.todo_scope key")
        if isinstance(expected, list):
            todo_scope[path] = _string_list(
                expected, field=f"{field}.todo_scope.{path}", allow_empty=False
            )
        else:
            todo_scope[path] = _nonempty_string(
                expected, field=f"{field}.todo_scope.{path}"
            )
    result: dict[str, Any] = {
        "review_type": review_type,
        "revision_policy": policy,
        "active_todo_only": value.get("active_todo_only") is True,
        "evidence_roles": roles,
        "todo_scope": todo_scope,
        "snapshot_namespace": str(value.get("snapshot_namespace") or "").strip(),
        "snapshot_revision_policy": str(
            value.get("snapshot_revision_policy") or policy
        ).strip(),
        "revision_missing_code": str(value.get("revision_missing_code") or "").strip(),
        "validation_missing_code": str(value.get("validation_missing_code") or "").strip(),
    }
    if value.get("producer") is not None:
        result["producer"] = _producer(value["producer"], field=f"{field}.producer")
    if value.get("validator") is not None:
        result["validator"] = _validator(value["validator"], field=f"{field}.validator")
    if value.get("authority_binding") is not None:
        result["authority_binding"] = _authority_binding(
            value["authority_binding"], field=f"{field}.authority_binding"
        )
    return result


def _relative_contract_path(skill_name: str) -> tuple[str, Path] | None:
    metadata = skill_manager.get_skill(skill_name)
    if metadata is None:
        return None
    relative_skill = Path(metadata.path or metadata.name)
    if relative_skill.is_absolute() or ".." in relative_skill.parts:
        raise SkillReviewIntegrityContractError("skill path escapes installed Skills")
    relative = Path("skills") / relative_skill / "contracts" / "review_integrity.v1.json"
    absolute = (_REPO_ROOT / relative).resolve()
    skills_root = _SKILLS_ROOT.resolve()
    if absolute != skills_root and not absolute.is_relative_to(skills_root):
        raise SkillReviewIntegrityContractError("review contract path escapes Skills")
    return relative.as_posix(), absolute


@lru_cache(maxsize=256)
def load_skill_review_integrity_contract(skill_name: str) -> dict[str, Any] | None:
    """Load one optional Skill-owned artifact-review declaration."""

    canonical = str(skill_name or "").strip()
    resolved = _relative_contract_path(canonical)
    if resolved is None:
        return None
    relative_path, path = resolved
    if not path.is_file():
        return None
    try:
        raw_bytes = path.read_bytes()
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SkillReviewIntegrityContractError(
            f"invalid Skill review-integrity contract: {relative_path}"
        ) from exc
    if not isinstance(raw, Mapping):
        raise SkillReviewIntegrityContractError("review-integrity contract must be an object")
    if raw.get("schema_version") != _SCHEMA_VERSION:
        raise SkillReviewIntegrityContractError("unsupported review-integrity schema")
    metadata = skill_manager.get_skill(canonical)
    expected_skill = metadata.name if metadata is not None else canonical
    if str(raw.get("skill_name") or "").strip() != expected_skill:
        raise SkillReviewIntegrityContractError(
            "review-integrity owner does not match its installed Skill"
        )
    profiles_raw = raw.get("profiles") or []
    if not isinstance(profiles_raw, list):
        raise SkillReviewIntegrityContractError("profiles must be an array")
    profiles = [
        _profile(item, field=f"profiles[{index}]")
        for index, item in enumerate(profiles_raw)
    ]
    review_types = [item["review_type"] for item in profiles]
    if len(review_types) != len(set(review_types)):
        raise SkillReviewIntegrityContractError("profiles contain duplicate review_type")
    contract: dict[str, Any] = {
        "schema_version": _SCHEMA_VERSION,
        "skill_name": expected_skill,
        "artifact_boundary": raw.get("artifact_boundary") is True,
        "requires_validator": raw.get("requires_validator") is True,
        "profiles": profiles,
        "contract_ref": {
            "path": relative_path,
            "sha256": "sha256:" + hashlib.sha256(raw_bytes).hexdigest(),
        },
    }
    if raw.get("validator") is not None:
        contract["validator"] = _validator(raw["validator"], field="validator")
    if contract["requires_validator"] and "validator" not in contract and not any(
        "validator" in profile for profile in profiles
    ):
        raise SkillReviewIntegrityContractError(
            "requires_validator needs a contract-level or profile validator"
        )
    return contract


def review_profile(
    contract: Mapping[str, Any] | None, review_type: str
) -> dict[str, Any] | None:
    if not isinstance(contract, Mapping):
        return None
    exact = str(review_type or "").strip()
    matches = [
        item
        for item in contract.get("profiles") or []
        if isinstance(item, Mapping) and item.get("review_type") == exact
    ]
    return copy.deepcopy(dict(matches[0])) if len(matches) == 1 else None


def profile_applies(profile: Mapping[str, Any] | None, todo: Mapping[str, Any]) -> bool:
    """Match a profile's declarative Todo scope without interpreting its values."""

    if not isinstance(profile, Mapping):
        return False
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    for path, expected in (profile.get("todo_scope") or {}).items():
        actual = todo.get(path)
        if actual in (None, ""):
            actual = context.get(path)
        if isinstance(expected, list):
            if str(actual or "").strip() not in expected:
                return False
        elif str(actual or "").strip() != str(expected or "").strip():
            return False
    return True


def unique_profile_for_revision_policy(policy: str) -> dict[str, Any] | None:
    """Return a uniquely declared installed profile for compatibility callers."""

    matches: list[dict[str, Any]] = []
    for metadata in skill_manager.list_skills():
        contract = load_skill_review_integrity_contract(metadata.name)
        if not isinstance(contract, Mapping):
            continue
        for profile in contract.get("profiles") or []:
            if (
                isinstance(profile, Mapping)
                and profile.get("revision_policy") == policy
            ):
                matches.append(copy.deepcopy(dict(profile)))
    return matches[0] if len(matches) == 1 else None


def clear_skill_review_integrity_contract_cache() -> None:
    load_skill_review_integrity_contract.cache_clear()


__all__ = [
    "SkillReviewIntegrityContractError",
    "clear_skill_review_integrity_contract_cache",
    "load_skill_review_integrity_contract",
    "profile_applies",
    "review_profile",
    "unique_profile_for_revision_policy",
]
