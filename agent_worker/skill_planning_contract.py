"""Load hash-bound planning behavior declared by installed Skills.

The planner owns platform facts such as uploaded object keys and observed media
types.  A Skill owns the dispositions, capability handoffs, Todo bindings, and
clarification authority that can be applied to those facts.  Keeping the latter
in ``contracts/planning.v1.json`` lets a newly installed Skill extend planning
without adding its identifiers or execution recipe to Python.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from agent_worker.skill_execution_contract import load_skill_execution_contract
from agent_worker.skill_manager import skill_manager


_REPO_ROOT = Path(__file__).resolve().parents[1]
_SKILLS_ROOT = _REPO_ROOT / "skills"
_SCHEMA_VERSION = "skill_planning_contract.v1"
_STABLE_ID = re.compile(r"^[a-z][a-z0-9_.-]{1,127}$")
_SKILL_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_TOOL_ID = re.compile(r"^[a-z][a-z0-9_]{1,127}$")
_CONTEXT_SCHEMA = re.compile(r"^[a-z][a-z0-9_.-]{1,127}$")
_SOURCE_BINDINGS = {"none", "required"}
_POSITIONS = {"any", "first_active"}


class SkillPlanningContractError(ValueError):
    """An installed Skill planning declaration is malformed or ambiguous."""


def _stable_id(value: Any, *, field: str, pattern: re.Pattern[str] = _STABLE_ID) -> str:
    text = str(value or "").strip()
    if not text or pattern.fullmatch(text) is None:
        raise SkillPlanningContractError(f"{field} must be a stable identifier")
    return text


def _unique_ids(
    value: Any,
    *,
    field: str,
    pattern: re.Pattern[str] = _STABLE_ID,
) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise SkillPlanningContractError(f"{field} must be an array")
    result: list[str] = []
    for index, item in enumerate(value):
        identifier = _stable_id(item, field=f"{field}[{index}]", pattern=pattern)
        if identifier in result:
            raise SkillPlanningContractError(
                f"{field} contains duplicate identifier {identifier}"
            )
        result.append(identifier)
    return result


def _installed_skills(value: Any, *, field: str) -> list[str]:
    names = _unique_ids(value, field=field, pattern=_SKILL_ID)
    canonical: list[str] = []
    for name in names:
        metadata = skill_manager.get_skill(name)
        if metadata is None:
            raise SkillPlanningContractError(
                f"{field} references an uninstalled Skill: {name}"
            )
        if metadata.name in canonical:
            raise SkillPlanningContractError(
                f"{field} contains duplicate installed Skill {metadata.name}"
            )
        canonical.append(metadata.name)
    return canonical


def _selector(value: Any, *, field: str) -> dict[str, list[str]]:
    if value is None:
        value = {}
    if not isinstance(value, Mapping):
        raise SkillPlanningContractError(f"{field} must be an object")
    include = _unique_ids(value.get("include"), field=f"{field}.include")
    exclude = _unique_ids(value.get("exclude"), field=f"{field}.exclude")
    overlap = set(include) & set(exclude)
    if overlap:
        raise SkillPlanningContractError(
            f"{field} includes and excludes the same value: {sorted(overlap)[0]}"
        )
    return {"include": include, "exclude": exclude}


def _todo_binding(value: Any, *, field: str) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    if value is None:
        return None, []
    if not isinstance(value, Mapping):
        raise SkillPlanningContractError(f"{field} must be an object or null")

    binding = copy.deepcopy(dict(value))
    binding["todo_type"] = _stable_id(
        binding.get("todo_type"), field=f"{field}.todo_type"
    )
    binding["skill_names"] = _installed_skills(
        binding.get("skill_names"), field=f"{field}.skill_names"
    )
    if not binding["skill_names"]:
        raise SkillPlanningContractError(f"{field}.skill_names cannot be empty")
    stage_skill = _stable_id(
        binding.get("stage_skill"),
        field=f"{field}.stage_skill",
        pattern=_SKILL_ID,
    )
    stage_metadata = skill_manager.get_skill(stage_skill)
    if stage_metadata is None:
        raise SkillPlanningContractError(
            f"{field}.stage_skill references an uninstalled Skill: {stage_skill}"
        )
    binding["stage_skill"] = stage_metadata.name
    if binding["stage_skill"] not in binding["skill_names"]:
        raise SkillPlanningContractError(
            f"{field}.stage_skill must also appear in skill_names"
        )

    execution_skills = _installed_skills(
        binding.get("execution_contract_skills"),
        field=f"{field}.execution_contract_skills",
    )
    if not execution_skills or not set(execution_skills).issubset(
        set(binding["skill_names"])
    ):
        raise SkillPlanningContractError(
            f"{field}.execution_contract_skills must be a non-empty subset of skill_names"
        )
    binding["execution_contract_skills"] = execution_skills
    binding["required_tools"] = _unique_ids(
        binding.get("required_tools"),
        field=f"{field}.required_tools",
        pattern=_TOOL_ID,
    )
    if not binding["required_tools"]:
        raise SkillPlanningContractError(f"{field}.required_tools cannot be empty")

    dependency_refs: list[dict[str, str]] = []
    execution_tools: set[str] = set()
    for skill_name in execution_skills:
        execution = load_skill_execution_contract(skill_name)
        if execution is None:
            raise SkillPlanningContractError(
                f"{field} requires a missing execution contract for {skill_name}"
            )
        execution_tools.update(execution.get("required_tools") or [])
        execution_tools.update(execution.get("optional_tools") or [])
        contract_ref = execution.get("contract_ref") or {}
        dependency_refs.append(
            {
                "kind": "execution_contract",
                "skill_name": skill_name,
                "path": str(contract_ref.get("path") or ""),
                "sha256": str(contract_ref.get("sha256") or ""),
            }
        )
    unknown_tools = set(binding["required_tools"]) - execution_tools
    if unknown_tools:
        raise SkillPlanningContractError(
            f"{field}.required_tools are outside linked execution contracts: "
            + ", ".join(sorted(unknown_tools))
        )

    source_binding = str(binding.get("source_binding") or "").strip()
    position = str(binding.get("position") or "").strip()
    if source_binding not in _SOURCE_BINDINGS:
        raise SkillPlanningContractError(
            f"{field}.source_binding is unsupported"
        )
    if position not in _POSITIONS:
        raise SkillPlanningContractError(f"{field}.position is unsupported")
    binding["source_binding"] = source_binding
    binding["position"] = position
    return binding, dependency_refs


def _relative_contract_path(skill_name: str) -> tuple[str, Path] | None:
    metadata = skill_manager.get_skill(skill_name)
    if metadata is None:
        return None
    relative_skill = Path(metadata.path or metadata.name)
    if relative_skill.is_absolute() or ".." in relative_skill.parts:
        raise SkillPlanningContractError(
            "Skill path escapes the installed Skill root"
        )
    relative = Path("skills") / relative_skill / "contracts" / "planning.v1.json"
    absolute = (_REPO_ROOT / relative).resolve()
    skills_root = _SKILLS_ROOT.resolve()
    if absolute != skills_root and not absolute.is_relative_to(skills_root):
        raise SkillPlanningContractError("planning contract path escapes Skills")
    return relative.as_posix(), absolute


@lru_cache(maxsize=256)
def load_skill_planning_contract(skill_name: str) -> dict[str, Any] | None:
    """Load and validate one optional Skill-owned planning contract."""

    requested_name = str(skill_name or "").strip()
    resolved = _relative_contract_path(requested_name)
    if resolved is None:
        return None
    relative_path, path = resolved
    if not path.is_file():
        return None
    try:
        raw_bytes = path.read_bytes()
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SkillPlanningContractError(
            f"invalid Skill planning contract: {relative_path}"
        ) from exc
    if not isinstance(payload, Mapping):
        raise SkillPlanningContractError("Skill planning contract must be an object")
    contract = copy.deepcopy(dict(payload))
    if contract.get("schema_version") != _SCHEMA_VERSION:
        raise SkillPlanningContractError("unsupported Skill planning contract schema")

    metadata = skill_manager.get_skill(requested_name)
    expected_skill = metadata.name if metadata is not None else requested_name
    if str(contract.get("skill_name") or "").strip() != expected_skill:
        raise SkillPlanningContractError(
            "Skill planning contract owner does not match its installed Skill"
        )
    contract["skill_name"] = expected_skill
    contract["planner_context"] = _stable_id(
        contract.get("planner_context"), field="planner_context"
    )
    contract["context_schema_version"] = _stable_id(
        contract.get("context_schema_version"),
        field="context_schema_version",
        pattern=_CONTEXT_SCHEMA,
    )
    repair_instruction = str(contract.get("repair_instruction") or "").strip()
    if not repair_instruction:
        raise SkillPlanningContractError("repair_instruction is required")
    contract["repair_instruction"] = repair_instruction
    contract["load_skill_documents"] = _installed_skills(
        contract.get("load_skill_documents"), field="load_skill_documents"
    )
    if expected_skill not in contract["load_skill_documents"]:
        raise SkillPlanningContractError(
            "load_skill_documents must include the planning contract owner"
        )

    raw_dispositions = contract.get("dispositions")
    if not isinstance(raw_dispositions, list) or not raw_dispositions:
        raise SkillPlanningContractError("dispositions must be a non-empty array")
    dispositions: list[dict[str, Any]] = []
    disposition_ids: set[str] = set()
    dependency_refs: list[dict[str, str]] = []
    for index, raw in enumerate(raw_dispositions):
        field = f"dispositions[{index}]"
        if not isinstance(raw, Mapping):
            raise SkillPlanningContractError(f"{field} must be an object")
        disposition = copy.deepcopy(dict(raw))
        disposition_id = _stable_id(disposition.get("id"), field=f"{field}.id")
        if disposition_id in disposition_ids:
            raise SkillPlanningContractError(
                f"dispositions contains duplicate identifier {disposition_id}"
            )
        disposition_ids.add(disposition_id)
        description = str(disposition.get("description") or "").strip()
        if not description:
            raise SkillPlanningContractError(f"{field}.description is required")
        applicability = disposition.get("applicability")
        if applicability is None:
            applicability = {}
        if not isinstance(applicability, Mapping):
            raise SkillPlanningContractError(f"{field}.applicability must be an object")
        disposition["id"] = disposition_id
        disposition["description"] = description
        disposition["applicability"] = {
            "media_kinds": _selector(
                applicability.get("media_kinds"),
                field=f"{field}.applicability.media_kinds",
            ),
            "fact_availability": _selector(
                applicability.get("fact_availability"),
                field=f"{field}.applicability.fact_availability",
            ),
        }
        disposition["load_skill_documents"] = _installed_skills(
            disposition.get("load_skill_documents"),
            field=f"{field}.load_skill_documents",
        )
        todo_binding, refs = _todo_binding(
            disposition.get("todo_binding"), field=f"{field}.todo_binding"
        )
        if todo_binding is not None and not set(
            todo_binding["execution_contract_skills"]
        ).issubset(set(disposition["load_skill_documents"])):
            raise SkillPlanningContractError(
                f"{field}.load_skill_documents must include every linked execution Skill"
            )
        disposition["todo_binding"] = todo_binding
        dependency_refs.extend(refs)
        dispositions.append(disposition)
    contract["dispositions"] = dispositions

    clarification = contract.get("clarification")
    if not isinstance(clarification, Mapping):
        raise SkillPlanningContractError("clarification must be an object")
    raw_sources = clarification.get("resolution_sources")
    if not isinstance(raw_sources, list) or not raw_sources:
        raise SkillPlanningContractError(
            "clarification.resolution_sources must be a non-empty array"
        )
    sources: list[dict[str, Any]] = []
    source_ids: set[str] = set()
    for index, raw in enumerate(raw_sources):
        if not isinstance(raw, Mapping):
            raise SkillPlanningContractError(
                f"clarification.resolution_sources[{index}] must be an object"
            )
        source_id = _stable_id(
            raw.get("id"),
            field=f"clarification.resolution_sources[{index}].id",
        )
        if source_id in source_ids or not isinstance(raw.get("may_interrupt"), bool):
            raise SkillPlanningContractError(
                "clarification resolution sources require unique ids and boolean may_interrupt"
            )
        source_ids.add(source_id)
        sources.append({"id": source_id, "may_interrupt": raw["may_interrupt"]})
    contract["clarification"] = {"resolution_sources": sources}

    unique_refs: list[dict[str, str]] = []
    seen_refs: set[tuple[str, str, str]] = set()
    for ref in dependency_refs:
        key = (ref["kind"], ref["skill_name"], ref["sha256"])
        if key not in seen_refs:
            seen_refs.add(key)
            unique_refs.append(ref)
    contract["dependency_refs"] = unique_refs
    contract["contract_ref"] = {
        "path": relative_path,
        "sha256": "sha256:" + hashlib.sha256(raw_bytes).hexdigest(),
    }
    return contract


@lru_cache(maxsize=32)
def planning_contract_for_context(planner_context: str) -> dict[str, Any]:
    """Return the unique installed Skill contract for a platform context."""

    context_id = _stable_id(planner_context, field="planner_context")
    matches: list[dict[str, Any]] = []
    for metadata in skill_manager.list_skills():
        contract = load_skill_planning_contract(metadata.name)
        if contract is not None and contract["planner_context"] == context_id:
            matches.append(contract)
    if len(matches) != 1:
        raise SkillPlanningContractError(
            f"planner context {context_id} requires exactly one installed Skill contract; "
            f"found {len(matches)}"
        )
    return matches[0]


def clear_skill_planning_contract_cache() -> None:
    load_skill_planning_contract.cache_clear()
    planning_contract_for_context.cache_clear()


__all__ = [
    "SkillPlanningContractError",
    "clear_skill_planning_contract_cache",
    "load_skill_planning_contract",
    "planning_contract_for_context",
]
