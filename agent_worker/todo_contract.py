"""Helpers for normalizing planner todo execution contracts."""

from __future__ import annotations

import json
from typing import Any


def _clean_string(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def coerce_string_list(value: Any) -> list[str]:
    """Normalize model- or hand-authored contract fields into string lists."""

    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, dict):
        preferred = (
            value.get("role")
            or value.get("path")
            or value.get("name")
            or value.get("artifact")
        )
        if preferred:
            return [str(preferred).strip()]
        return [json.dumps(value, ensure_ascii=False, sort_keys=True)]
    if isinstance(value, (list, tuple, set)):
        items: list[str] = []
        for item in value:
            items.extend(coerce_string_list(item))
        return [item for item in items if item]
    return [str(value).strip()]


def coerce_string_mapping(value: Any) -> dict[str, str]:
    """Normalize failure policy or other small contract maps."""

    if value is None or value == "":
        return {}
    if isinstance(value, dict):
        return {
            str(key).strip(): str(val).strip()
            for key, val in value.items()
            if str(key).strip() and val is not None
        }
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except Exception:
            return {"policy": value.strip()} if value.strip() else {}
        return coerce_string_mapping(parsed)
    return {"policy": str(value).strip()}


def todo_context(todo: dict[str, Any]) -> dict[str, Any]:
    context = todo.get("context")
    return context if isinstance(context, dict) else {}


def todo_contract(todo: dict[str, Any]) -> dict[str, Any]:
    """Return top-level todo contract fields with context fallback."""

    context = todo_context(todo)
    mode = _clean_string(
        todo.get("mode")
        or context.get("mode")
        or context.get("execution_mode")
        or context.get("run_kind")
    )
    return {
        "todo_type": _clean_string(todo.get("todo_type") or context.get("todo_type")),
        "stage": _clean_string(
            todo.get("stage")
            or context.get("stage")
            or context.get("code_design_stage")
            or context.get("stage_id")
        ),
        "mode": mode,
        "required_artifacts": coerce_string_list(
            todo.get("required_artifacts") or context.get("required_artifacts")
        ),
        "allowed_artifacts": coerce_string_list(
            todo.get("allowed_artifacts")
            or context.get("allowed_artifacts")
            or context.get("input_artifacts")
        ),
        "forbidden_outputs": coerce_string_list(
            todo.get("forbidden_outputs") or context.get("forbidden_outputs")
        ),
        "failure_policy": coerce_string_mapping(
            todo.get("failure_policy") or context.get("failure_policy")
        ),
    }
