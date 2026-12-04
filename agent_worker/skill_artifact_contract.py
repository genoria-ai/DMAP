"""Load artifact identities declared by installed Skills.

The worker owns generic storage and provenance checks; it does not own a table
of scientific filenames.  Skills may publish ``contracts/artifacts.v1.json``
to declare the artifacts they produce.  Every accepted declaration is returned
with the exact contract path and SHA-256 so downstream routing can fail closed
when the installed contract changes or is malformed.
"""

from __future__ import annotations

import copy
import fnmatch
import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Mapping

from agent_worker.skill_manager import skill_manager


_REPO_ROOT = Path(__file__).resolve().parents[1]
_SKILLS_ROOT = _REPO_ROOT / "skills"
_SCHEMA_VERSION = "skill_artifacts.v1"
_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,127}$")
_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{1,127}$")
_STAGE_RE = re.compile(r"^[a-z][a-z0-9_]{1,127}$")
_IDENTITY_PROJECTIONS = {"none", "code_design_context"}


class SkillArtifactContractError(ValueError):
    """An installed Skill artifact declaration is malformed or ambiguous."""


def _identifier(value: Any, *, field: str, pattern: re.Pattern[str]) -> str:
    result = str(value or "").strip()
    if pattern.fullmatch(result) is None:
        raise SkillArtifactContractError(f"{field} must be a stable identifier")
    return result


def _name_matchers(value: Any, *, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise SkillArtifactContractError(f"{field} must be an array")
    result: list[str] = []
    for index, item in enumerate(value):
        matcher = str(item or "").strip().lower()
        if (
            not matcher
            or matcher in {".", ".."}
            or "/" in matcher
            or "\\" in matcher
            or "\x00" in matcher
        ):
            raise SkillArtifactContractError(
                f"{field}[{index}] must match a basename only"
            )
        if matcher in result:
            raise SkillArtifactContractError(
                f"{field} contains duplicate matcher {matcher}"
            )
        result.append(matcher)
    return result


def _field_path(value: Any, *, field: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise SkillArtifactContractError(f"{field} must be a non-empty array")
    result: list[str] = []
    for index, item in enumerate(value):
        segment = str(item or "").strip()
        if not segment or segment in {".", ".."} or "\x00" in segment:
            raise SkillArtifactContractError(
                f"{field}[{index}] must be a JSON object key"
            )
        result.append(segment)
    return result


def _content_match(value: Any, *, field: str) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise SkillArtifactContractError(f"{field} must be an object")
    raw_rules = value.get("all")
    if not isinstance(raw_rules, list) or not raw_rules:
        raise SkillArtifactContractError(f"{field}.all must be a non-empty array")
    rules: list[dict[str, Any]] = []
    for index, raw_rule in enumerate(raw_rules):
        if not isinstance(raw_rule, Mapping):
            raise SkillArtifactContractError(
                f"{field}.all[{index}] must be an object"
            )
        equals = raw_rule.get("equals")
        if (
            not isinstance(equals, list)
            or not equals
            or any(isinstance(item, (Mapping, list, tuple, set)) for item in equals)
        ):
            raise SkillArtifactContractError(
                f"{field}.all[{index}].equals must contain scalar values"
            )
        rules.append(
            {
                "field_path": _field_path(
                    raw_rule.get("field_path"),
                    field=f"{field}.all[{index}].field_path",
                ),
                "equals": copy.deepcopy(list(equals)),
            }
        )
    return {"all": rules}


def validate_skill_artifact_contract(
    payload: Any,
    *,
    owner_skill: str,
    contract_ref: Mapping[str, str],
) -> dict[str, Any]:
    """Validate one parsed Skill artifact contract."""

    if not isinstance(payload, Mapping):
        raise SkillArtifactContractError("Skill artifact contract must be an object")
    contract = copy.deepcopy(dict(payload))
    if contract.get("schema_version") != _SCHEMA_VERSION:
        raise SkillArtifactContractError("unsupported Skill artifact contract schema")
    if str(contract.get("skill_name") or "").strip() != owner_skill:
        raise SkillArtifactContractError(
            "Skill artifact contract owner does not match its installed Skill"
        )
    raw_artifacts = contract.get("artifacts")
    if not isinstance(raw_artifacts, list) or not raw_artifacts:
        raise SkillArtifactContractError(
            "Skill artifact contract requires a non-empty artifacts array"
        )

    artifacts: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, raw in enumerate(raw_artifacts):
        if not isinstance(raw, Mapping):
            raise SkillArtifactContractError(f"artifacts[{index}] must be an object")
        declaration_id = _identifier(
            raw.get("id"), field=f"artifacts[{index}].id", pattern=_ID_RE
        )
        if declaration_id in seen_ids:
            raise SkillArtifactContractError(
                f"artifact declaration id is duplicated: {declaration_id}"
            )
        seen_ids.add(declaration_id)
        path_match = raw.get("path_match")
        if path_match is not None and not isinstance(path_match, Mapping):
            raise SkillArtifactContractError(
                f"artifacts[{index}].path_match must be an object"
            )
        path_match = path_match or {}
        exact_names = _name_matchers(
            path_match.get("exact_names"),
            field=f"artifacts[{index}].path_match.exact_names",
        )
        name_globs = _name_matchers(
            path_match.get("name_globs"),
            field=f"artifacts[{index}].path_match.name_globs",
        )
        content_match = _content_match(
            raw.get("content_match"), field=f"artifacts[{index}].content_match"
        )
        if not exact_names and not name_globs and content_match is None:
            raise SkillArtifactContractError(
                f"artifacts[{index}] requires a path or content matcher"
            )
        identity_projection = str(raw.get("identity_projection") or "none").strip()
        if identity_projection not in _IDENTITY_PROJECTIONS:
            raise SkillArtifactContractError(
                f"artifacts[{index}].identity_projection is unsupported"
            )
        artifacts.append(
            {
                "id": declaration_id,
                "artifact_type": _identifier(
                    raw.get("artifact_type"),
                    field=f"artifacts[{index}].artifact_type",
                    pattern=_TYPE_RE,
                ),
                "stage": _identifier(
                    raw.get("stage"),
                    field=f"artifacts[{index}].stage",
                    pattern=_STAGE_RE,
                ),
                "path_match": {
                    "exact_names": exact_names,
                    "name_globs": name_globs,
                },
                "content_match": content_match,
                "identity_projection": identity_projection,
            }
        )
    contract["artifacts"] = artifacts
    contract["contract_ref"] = dict(contract_ref)
    return contract


def _relative_contract_path(skill_name: str) -> tuple[str, Path] | None:
    metadata = skill_manager.get_skill(skill_name)
    if metadata is None:
        return None
    relative_skill = Path(metadata.path or metadata.name)
    if relative_skill.is_absolute() or ".." in relative_skill.parts:
        raise SkillArtifactContractError("skill path escapes the installed Skill root")
    relative = Path("skills") / relative_skill / "contracts" / "artifacts.v1.json"
    absolute = (_REPO_ROOT / relative).resolve()
    skills_root = _SKILLS_ROOT.resolve()
    if absolute != skills_root and not absolute.is_relative_to(skills_root):
        raise SkillArtifactContractError("artifact contract path escapes Skills")
    return relative.as_posix(), absolute


@lru_cache(maxsize=256)
def load_skill_artifact_contract(skill_name: str) -> dict[str, Any] | None:
    """Load one optional hash-bound artifact contract for an installed Skill."""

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
        raise SkillArtifactContractError(
            f"invalid Skill artifact contract: {relative_path}"
        ) from exc
    metadata = skill_manager.get_skill(skill_name)
    owner_skill = metadata.name if metadata is not None else str(skill_name).strip()
    return validate_skill_artifact_contract(
        payload,
        owner_skill=owner_skill,
        contract_ref={
            "path": relative_path,
            "sha256": "sha256:" + hashlib.sha256(raw_bytes).hexdigest(),
        },
    )


@lru_cache(maxsize=1)
def installed_skill_artifact_contracts() -> tuple[dict[str, Any], ...]:
    """Return all installed artifact contracts in canonical Skill order.

    A malformed installed declaration is a control-plane error and is not
    skipped: callers fail closed instead of falling back to filename guessing.
    """

    contracts: list[dict[str, Any]] = []
    for skill_name in sorted(skill_manager.get_skill_names()):
        contract = load_skill_artifact_contract(skill_name)
        if contract is not None:
            contracts.append(contract)
    return tuple(contracts)


def _descriptor(
    declaration: Mapping[str, Any],
    contract: Mapping[str, Any],
    *,
    match_kind: str,
) -> dict[str, Any]:
    return {
        "type": str(declaration["artifact_type"]),
        "stage": str(declaration["stage"]),
        "source": "system",
        "trust": "high",
        "routing_eligible": True,
        "classification_authority": "skill_artifact_contract",
        "classification_match": match_kind,
        "producer_skill": str(contract["skill_name"]),
        "artifact_declaration_id": str(declaration["id"]),
        "identity_projection": str(declaration["identity_projection"]),
        "artifact_contract_ref": copy.deepcopy(dict(contract["contract_ref"])),
    }


def _unique_match(matches: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    candidates = list(matches)
    if not candidates:
        return None
    identities = {(item["type"], item["stage"]) for item in candidates}
    if len(identities) != 1:
        raise SkillArtifactContractError(
            "installed Skill artifact declarations classify one artifact ambiguously"
        )
    # Multiple Skills may intentionally declare the same stable identity.  Keep
    # every exact contract binding while exposing one normalized descriptor.
    first = copy.deepcopy(candidates[0])
    refs = [
        {
            "skill_name": item["producer_skill"],
            "declaration_id": item["artifact_declaration_id"],
            **item["artifact_contract_ref"],
        }
        for item in candidates
    ]
    first["artifact_contract_bindings"] = refs
    return first


def classify_declared_artifact_path(relative_path: str) -> dict[str, Any] | None:
    """Classify a system artifact basename using installed Skill contracts."""

    basename = str(relative_path or "").rsplit("/", 1)[-1].lower()
    matches: list[dict[str, Any]] = []
    for contract in installed_skill_artifact_contracts():
        for declaration in contract["artifacts"]:
            path_match = declaration["path_match"]
            if basename in path_match["exact_names"] or any(
                fnmatch.fnmatchcase(basename, pattern)
                for pattern in path_match["name_globs"]
            ):
                matches.append(
                    _descriptor(declaration, contract, match_kind="declared_path")
                )
    return _unique_match(matches)


def _read_field(payload: Any, field_path: Iterable[str]) -> tuple[bool, Any]:
    current = payload
    for segment in field_path:
        if not isinstance(current, Mapping) or segment not in current:
            return False, None
        current = current[segment]
    return True, current


def classify_declared_artifact_content(payload: Any) -> dict[str, Any] | None:
    """Classify parsed content when an installed Skill declares exact markers."""

    matches: list[dict[str, Any]] = []
    for contract in installed_skill_artifact_contracts():
        for declaration in contract["artifacts"]:
            content_match = declaration.get("content_match")
            if not isinstance(content_match, Mapping):
                continue
            matched = True
            for rule in content_match["all"]:
                present, value = _read_field(payload, rule["field_path"])
                if not present or value not in rule["equals"]:
                    matched = False
                    break
            if matched:
                matches.append(
                    _descriptor(declaration, contract, match_kind="declared_content")
                )
    return _unique_match(matches)


def clear_skill_artifact_contract_cache() -> None:
    load_skill_artifact_contract.cache_clear()
    installed_skill_artifact_contracts.cache_clear()


__all__ = [
    "SkillArtifactContractError",
    "classify_declared_artifact_content",
    "classify_declared_artifact_path",
    "clear_skill_artifact_contract_cache",
    "installed_skill_artifact_contracts",
    "load_skill_artifact_contract",
    "validate_skill_artifact_contract",
]
