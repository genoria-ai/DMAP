"""Shared normalization for the planner ``read_skill_file`` contract.

Planner decisions are produced by several providers and can be replayed from
checkpoints.  Keep the compatibility aliases in one place so the decision
boundary and the stateful executor agree about which relative skill path was
requested.  The canonical public field remains ``file_name``; ``file`` and
``file_path`` are accepted only as lossless legacy spellings.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a non-empty string")
    value = value.strip()
    if not value:
        raise ValueError(f"{field} must be a non-empty string")
    # Skill paths are portable POSIX-relative paths.  Reject alternate path
    # separators instead of guessing how a provider intended them to resolve.
    if any(ord(char) < 32 for char in value) or "\\" in value:
        raise ValueError(f"{field} must be a relative POSIX path")
    path = PurePosixPath(value)
    # PurePosixPath normalizes away repeated separators and dot components.
    # Validate the original segments before converting, so a malformed path
    # cannot be silently reinterpreted as a different request.
    if path.is_absolute() or any(part in {"", ".", ".."} for part in value.split("/")):
        raise ValueError(f"{field} must be a relative POSIX path")
    return path.as_posix()


def _merge_alias(
    normalized: dict[str, Any], canonical: str, alias: str
) -> None:
    canonical_present = canonical in normalized
    alias_present = alias in normalized
    canonical_value = (
        _text(normalized.get(canonical), canonical) if canonical_present else None
    )
    alias_value = _text(normalized.get(alias), alias) if alias_present else None
    if (
        canonical_value is not None
        and alias_value is not None
        and canonical_value != alias_value
    ):
        raise ValueError(f"conflicting {canonical}/{alias} values")
    if canonical_value is not None:
        normalized[canonical] = canonical_value
    elif alias_value is not None:
        normalized[canonical] = alias_value
    normalized.pop(alias, None)


def canonicalize_read_skill_input(tool_input: Any) -> dict[str, Any]:
    """Return canonical ``skill_name``/``file_name`` arguments.

    ``file_path`` was emitted by an older planner prompt as a path while
    ``file_name`` was emitted as its basename.  Treat that pair as equivalent
    only when the basename agrees exactly (``foo.md`` + ``references/foo.md``);
    all other disagreements fail closed instead of silently selecting one.
    """

    if not isinstance(tool_input, dict):
        raise ValueError("tool_input must be an object")
    normalized = dict(tool_input)
    unknown = set(normalized) - {"skill_name", "skill", "file_name", "file", "file_path"}
    if unknown:
        raise ValueError("unknown read_skill_file fields: " + ", ".join(sorted(map(str, unknown))))
    _merge_alias(normalized, "skill_name", "skill")
    _merge_alias(normalized, "file_name", "file")

    skill_name = normalized.get("skill_name")
    if not isinstance(skill_name, str) or not skill_name.strip():
        raise ValueError("skill_name is required")
    normalized["skill_name"] = skill_name.strip()

    file_path_present = "file_path" in normalized
    file_path = (
        _text(normalized.get("file_path"), "file_path")
        if file_path_present
        else None
    )
    file_name_present = "file_name" in normalized
    file_name = (
        _text(normalized.get("file_name"), "file_name")
        if file_name_present
        else None
    )

    if file_path is not None:
        if file_name is None:
            file_name = file_path
        elif file_name != file_path:
            # The historical malformed call used basename + its containing
            # path.  It is unambiguous only when both name components agree.
            if (
                "/" not in file_name
                and PurePosixPath(file_path).name == file_name
            ):
                file_name = file_path
            else:
                raise ValueError("conflicting file_name/file_path values")
    normalized.pop("file_path", None)
    normalized["file_name"] = file_name or "SKILL.md"
    return normalized
