"""Load ordered planning documents declared by installed Skill contracts."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any, Mapping


class SkillPlanningDocumentsError(ValueError):
    """An installed Skill planning-document declaration is malformed."""


def validate_required_planning_documents(
    value: Any,
    *,
    skill_dir: Path,
    field: str = "required_planning_documents",
) -> list[str]:
    """Validate ordered, existing document paths relative to one Skill root."""

    if not isinstance(value, list) or not value:
        raise SkillPlanningDocumentsError(f"invalid_{field}")

    root = skill_dir.resolve()
    documents: list[str] = []
    for index, raw_document in enumerate(value):
        if not isinstance(raw_document, str):
            raise SkillPlanningDocumentsError(f"invalid_{field}:{index}")
        document = raw_document.strip()
        relative = PurePosixPath(document)
        if (
            not document
            or "\x00" in document
            or "\\" in document
            or relative.is_absolute()
            or any(part in {"", ".", ".."} for part in relative.parts)
            or relative.as_posix() != document
        ):
            raise SkillPlanningDocumentsError(f"invalid_{field}:{index}")
        target = (root / Path(*relative.parts)).resolve()
        if (
            (target != root and not target.is_relative_to(root))
            or not target.is_file()
        ):
            raise SkillPlanningDocumentsError(f"invalid_{field}:{index}")
        documents.append(document)

    if len(documents) != len(set(documents)):
        raise SkillPlanningDocumentsError(f"duplicate_{field}")
    if documents[0] != "SKILL.md":
        raise SkillPlanningDocumentsError(f"{field}_skill_first")
    return documents


@lru_cache(maxsize=256)
def required_planning_documents_for_skill(skill_name: str) -> list[str]:
    """Return one Skill's contract-declared planning documents in read order.

    Workflow contracts may declare ``planner_binding.required_planning_documents``
    in any direct ``contracts/*.json`` resource. Skills without such a declaration
    retain the ordinary ``SKILL.md`` grounding boundary. The loader interprets no
    user text, workflow name, or scientific method.
    """

    from agent_worker.skill_manager import skill_manager

    metadata = skill_manager.get_skill(skill_name)
    if metadata is None:
        return []
    project_root = Path(__file__).resolve().parents[1]
    skills_root = (project_root / "skills").resolve()
    relative_skill = Path(metadata.path or metadata.name)
    if relative_skill.is_absolute() or ".." in relative_skill.parts:
        raise SkillPlanningDocumentsError(
            f"invalid_skill_path:{metadata.name}"
        )
    skill_dir = (skills_root / relative_skill).resolve()
    if skill_dir != skills_root and not skill_dir.is_relative_to(skills_root):
        raise SkillPlanningDocumentsError(
            f"invalid_skill_path:{metadata.name}"
        )
    contracts_dir = skill_dir / "contracts"
    declarations: list[tuple[Path, Any]] = []
    if contracts_dir.is_dir():
        for contract_path in sorted(contracts_dir.glob("*.json")):
            try:
                payload = json.loads(contract_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            if not isinstance(payload, Mapping):
                continue
            planner_binding = payload.get("planner_binding")
            if not isinstance(planner_binding, Mapping):
                continue
            if "required_planning_documents" in planner_binding:
                declarations.append(
                    (
                        contract_path,
                        planner_binding.get("required_planning_documents"),
                    )
                )

    if not declarations:
        return ["SKILL.md"]
    if len(declarations) != 1:
        sources = ",".join(path.name for path, _value in declarations)
        raise SkillPlanningDocumentsError(
            f"ambiguous_required_planning_documents:{metadata.name}:{sources}"
        )
    source_path, declaration = declarations[0]
    return validate_required_planning_documents(
        declaration,
        skill_dir=skill_dir,
        field=f"required_planning_documents:{source_path.name}",
    )


def clear_skill_planning_documents_cache() -> None:
    required_planning_documents_for_skill.cache_clear()


__all__ = [
    "SkillPlanningDocumentsError",
    "clear_skill_planning_documents_cache",
    "required_planning_documents_for_skill",
    "validate_required_planning_documents",
]
