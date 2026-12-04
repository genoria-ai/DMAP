"""Load Skill-owned structured tool-outcome transitions.

Runtime code may classify transport success or failure, but it must not decide
that one provider implies a particular scientific fallback.  A Skill can
publish ``contracts/outcomes.v1.json`` to bind an exact structured tool result
to generic lifecycle effects and an executor instruction.  Matching is based
only on typed JSON fields; free text is never interpreted as evidence.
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


_REPO_ROOT = Path(__file__).resolve().parents[1]
_SKILLS_ROOT = _REPO_ROOT / "skills"
_SCHEMA_VERSION = "skill_outcome_contract.v1"
_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,127}$")
_SKILL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_TOOL_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,127}$")
_FAILURE_DISPOSITIONS = {"continue", "recover", "fail"}
_DBTL_STATUSES = {"pass", "warn", "requires_input", "requires_review", "fail", "error"}
_DBTL_OPERATION_KINDS = {
    "control",
    "preparation",
    "generation",
    "validation",
    "checkpoint",
    "unknown",
}


class SkillOutcomeContractError(ValueError):
    """An installed Skill outcome contract is malformed or ambiguous."""


def _identifier(value: Any, *, field: str, pattern: re.Pattern[str]) -> str:
    result = str(value or "").strip()
    if pattern.fullmatch(result) is None:
        raise SkillOutcomeContractError(f"{field} must be a stable identifier")
    return result


def _identifier_list(
    value: Any,
    *,
    field: str,
    pattern: re.Pattern[str],
    allow_empty: bool = True,
) -> list[str]:
    if value is None and allow_empty:
        return []
    if not isinstance(value, list) or (not allow_empty and not value):
        raise SkillOutcomeContractError(f"{field} must be an array")
    result: list[str] = []
    for index, item in enumerate(value):
        identifier = _identifier(item, field=f"{field}[{index}]", pattern=pattern)
        if identifier in result:
            raise SkillOutcomeContractError(
                f"{field} contains duplicate {identifier}"
            )
        result.append(identifier)
    return result


def _scalar_match_object(value: Any, *, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not value:
        raise SkillOutcomeContractError(f"{field} must be a non-empty object")
    result: dict[str, Any] = {}
    for raw_key, expected in value.items():
        key = _identifier(raw_key, field=f"{field} key", pattern=_IDENTIFIER_RE)
        if isinstance(expected, (Mapping, list)) or not isinstance(
            expected, (str, int, float, bool, type(None))
        ):
            raise SkillOutcomeContractError(
                f"{field}.{key} must be a JSON scalar"
            )
        result[key] = expected
    return result


def _normalize_transition(
    value: Any,
    *,
    owner_skill: str,
    index: int,
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise SkillOutcomeContractError(
            f"transitions[{index}] must be an object"
        )
    transition = copy.deepcopy(dict(value))
    transition["id"] = _identifier(
        transition.get("id"),
        field=f"transitions[{index}].id",
        pattern=_IDENTIFIER_RE,
    )
    transition["tool_name"] = _identifier(
        transition.get("tool_name"),
        field=f"transitions[{index}].tool_name",
        pattern=_TOOL_ID_RE,
    )
    transition["payload_match"] = _scalar_match_object(
        transition.get("payload_match"),
        field=f"transitions[{index}].payload_match",
    )

    envelope_raw = transition.get("envelope") or {}
    if not isinstance(envelope_raw, Mapping):
        raise SkillOutcomeContractError(
            f"transitions[{index}].envelope must be an object"
        )
    envelope = copy.deepcopy(dict(envelope_raw))
    require_wrapper = envelope.get("require_wrapper", False)
    if not isinstance(require_wrapper, bool):
        raise SkillOutcomeContractError(
            f"transitions[{index}].envelope.require_wrapper must be boolean"
        )
    raw_exit_codes = envelope.get("allowed_exit_codes", [])
    if not isinstance(raw_exit_codes, list) or any(
        isinstance(item, bool) or not isinstance(item, int)
        for item in raw_exit_codes
    ):
        raise SkillOutcomeContractError(
            f"transitions[{index}].envelope.allowed_exit_codes must be integers"
        )
    allowed_exit_codes = list(dict.fromkeys(raw_exit_codes))
    for flag in ("require_stderr_empty", "require_error_empty"):
        if not isinstance(envelope.get(flag, False), bool):
            raise SkillOutcomeContractError(
                f"transitions[{index}].envelope.{flag} must be boolean"
            )
    transition["envelope"] = {
        "require_wrapper": require_wrapper,
        "allowed_exit_codes": allowed_exit_codes,
        "require_stderr_empty": envelope.get("require_stderr_empty", False),
        "require_error_empty": envelope.get("require_error_empty", False),
    }

    effects_raw = transition.get("effects")
    if not isinstance(effects_raw, Mapping):
        raise SkillOutcomeContractError(
            f"transitions[{index}].effects must be an object"
        )
    effects = copy.deepcopy(dict(effects_raw))
    disposition = str(effects.get("failure_disposition") or "").strip()
    if disposition not in _FAILURE_DISPOSITIONS:
        raise SkillOutcomeContractError(
            f"transitions[{index}].effects.failure_disposition is unsupported"
        )
    dbtl_status = str(effects.get("dbtl_status") or "").strip()
    if dbtl_status not in _DBTL_STATUSES:
        raise SkillOutcomeContractError(
            f"transitions[{index}].effects.dbtl_status is unsupported"
        )
    operation_kind = str(effects.get("dbtl_operation_kind") or "").strip()
    if operation_kind not in _DBTL_OPERATION_KINDS:
        raise SkillOutcomeContractError(
            f"transitions[{index}].effects.dbtl_operation_kind is unsupported"
        )
    review_types = _identifier_list(
        effects.get("defer_review_types"),
        field=f"transitions[{index}].effects.defer_review_types",
        pattern=_IDENTIFIER_RE,
    )
    effects = {
        "failure_disposition": disposition,
        "dbtl_status": dbtl_status,
        "dbtl_operation_kind": operation_kind,
        "defer_review_types": review_types,
    }
    transition["effects"] = effects

    recovery_skills = _identifier_list(
        transition.get("recovery_skills"),
        field=f"transitions[{index}].recovery_skills",
        pattern=_SKILL_ID_RE,
    )
    for skill_name in recovery_skills:
        if skill_manager.get_skill(skill_name) is None:
            raise SkillOutcomeContractError(
                f"transitions[{index}] references uninstalled recovery Skill "
                f"{skill_name}"
            )
    transition["recovery_skills"] = recovery_skills

    instruction = str(transition.get("executor_instruction") or "").strip()
    if disposition == "recover" and not instruction:
        raise SkillOutcomeContractError(
            f"transitions[{index}] recover disposition requires executor_instruction"
        )
    transition["executor_instruction"] = instruction
    summary = str(transition.get("summary") or "").strip()
    if not summary:
        raise SkillOutcomeContractError(
            f"transitions[{index}].summary must be non-empty"
        )
    transition["summary"] = summary
    transition["owner_skill"] = owner_skill
    return transition


def _relative_contract_path(skill_name: str) -> tuple[str, Path] | None:
    metadata = skill_manager.get_skill(skill_name)
    if metadata is None:
        return None
    relative_skill = Path(metadata.path or metadata.name)
    if relative_skill.is_absolute() or ".." in relative_skill.parts:
        raise SkillOutcomeContractError("Skill path escapes the installed Skill root")
    relative = Path("skills") / relative_skill / "contracts" / "outcomes.v1.json"
    absolute = (_REPO_ROOT / relative).resolve()
    skills_root = _SKILLS_ROOT.resolve()
    if absolute != skills_root and not absolute.is_relative_to(skills_root):
        raise SkillOutcomeContractError("outcome contract path escapes Skills")
    return relative.as_posix(), absolute


@lru_cache(maxsize=256)
def load_skill_outcome_contract(skill_name: str) -> dict[str, Any] | None:
    """Load one optional Skill-owned outcome transition manifest."""

    canonical = str(skill_name or "").strip()
    resolved = _relative_contract_path(canonical)
    if resolved is None:
        return None
    relative_path, path = resolved
    if not path.is_file():
        return None
    try:
        raw_bytes = path.read_bytes()
        decoded = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SkillOutcomeContractError(
            f"invalid Skill outcome contract: {relative_path}"
        ) from exc
    if not isinstance(decoded, Mapping):
        raise SkillOutcomeContractError("Skill outcome contract must be an object")
    contract = copy.deepcopy(dict(decoded))
    if contract.get("schema_version") != _SCHEMA_VERSION:
        raise SkillOutcomeContractError("unsupported Skill outcome contract schema")
    metadata = skill_manager.get_skill(canonical)
    expected_skill = metadata.name if metadata is not None else canonical
    if str(contract.get("skill_name") or "").strip() != expected_skill:
        raise SkillOutcomeContractError(
            "Skill outcome contract owner does not match its installed Skill"
        )
    raw_transitions = contract.get("transitions")
    if not isinstance(raw_transitions, list) or not raw_transitions:
        raise SkillOutcomeContractError("transitions must be a non-empty array")
    transitions = [
        _normalize_transition(item, owner_skill=expected_skill, index=index)
        for index, item in enumerate(raw_transitions)
    ]
    ids = [item["id"] for item in transitions]
    if len(ids) != len(set(ids)):
        raise SkillOutcomeContractError("transition ids must be unique")
    contract["transitions"] = transitions
    contract["contract_ref"] = {
        "path": relative_path,
        "sha256": "sha256:" + hashlib.sha256(raw_bytes).hexdigest(),
    }
    return contract


def _parse_json(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not stripped or stripped[0] not in "[{":
        return value
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return value


def _observation_parts(value: Any) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    root = _parse_json(value)
    wrapper = root if isinstance(root, dict) and "stdout" in root else None
    payloads: list[dict[str, Any]] = []
    if isinstance(root, dict):
        payloads.append(root)
        stdout = _parse_json(root.get("stdout"))
        if isinstance(stdout, dict):
            payloads.append(stdout)
    return wrapper, payloads


def _matches_transition(
    transition: Mapping[str, Any],
    *,
    tool_name: str,
    output: Any,
) -> bool:
    if str(transition.get("tool_name") or "") != tool_name:
        return False
    wrapper, payloads = _observation_parts(output)
    envelope = transition.get("envelope") or {}
    if envelope.get("require_wrapper") is True and wrapper is None:
        return False
    if wrapper is not None:
        allowed_codes = envelope.get("allowed_exit_codes") or []
        if allowed_codes:
            raw_exit = wrapper.get("exit_code")
            if isinstance(raw_exit, bool):
                return False
            try:
                exit_code = int(raw_exit)
            except (TypeError, ValueError):
                return False
            if exit_code not in allowed_codes:
                return False
        if envelope.get("require_stderr_empty") is True and str(
            wrapper.get("stderr") or ""
        ).strip():
            return False
        if envelope.get("require_error_empty") is True and wrapper.get("error") not in (
            None,
            "",
        ):
            return False

    expected = transition.get("payload_match") or {}
    matches = [
        payload
        for payload in payloads
        if all(payload.get(key) == value for key, value in expected.items())
    ]
    return len(matches) == 1


def match_skill_outcome_transition(
    skill_names: Iterable[str],
    run_item: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Return the unique transition matching one exact structured tool result."""

    tool_name = str(run_item.get("name") or "").strip()
    output = run_item.get("output")
    matches: list[dict[str, Any]] = []
    for skill_name in skill_manager.canonicalize_skill_names(list(skill_names)):
        contract = load_skill_outcome_contract(skill_name)
        if contract is None:
            continue
        for transition in contract["transitions"]:
            if _matches_transition(transition, tool_name=tool_name, output=output):
                matches.append(
                    {
                        **copy.deepcopy(transition),
                        "contract_ref": copy.deepcopy(contract["contract_ref"]),
                    }
                )
    if len(matches) > 1:
        owners = ", ".join(
            f"{item['owner_skill']}:{item['id']}" for item in matches
        )
        raise SkillOutcomeContractError(
            f"ambiguous Skill outcome transitions: {owners}"
        )
    return matches[0] if matches else None


def clear_skill_outcome_contract_cache() -> None:
    load_skill_outcome_contract.cache_clear()


__all__ = [
    "SkillOutcomeContractError",
    "clear_skill_outcome_contract_cache",
    "load_skill_outcome_contract",
    "match_skill_outcome_transition",
]
