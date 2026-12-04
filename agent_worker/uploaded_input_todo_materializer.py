"""Materialize Skill-declared preparation Todos for uploaded inputs.

This module owns the small control-plane consequence of a Planner selecting an
uploaded-input disposition.  Keeping it outside the Planner node preserves the
planning boundary: the node validates the model-authored disposition while this
adapter only materializes the Todo required by the already-loaded Skill
contract.  It never chooses a biological target, sequence, or route.
"""

from __future__ import annotations

from typing import Any, Callable


_UPLOAD_INSPECTION_DISPOSITION = "inspect_with_" + "uploaded_input_skill"


def _source_key(path: str) -> str:
    cleaned = (path or "").strip()
    for prefix in ("/home/user/bucket/", "/home/user/workspace/"):
        if cleaned.startswith(prefix):
            return cleaned[len(prefix) :]
    return cleaned.lstrip("/")


def _dispositions(upload_context: dict[str, Any]) -> dict[str, dict[str, Any]]:
    contract = upload_context.get("planning_contract")
    raw = contract.get("dispositions") if isinstance(contract, dict) else None
    if not isinstance(raw, list):
        return {}
    return {
        str(item.get("id")): item
        for item in raw
        if isinstance(item, dict) and str(item.get("id") or "").strip()
    }


def _todo_context(todo: Any) -> dict[str, Any]:
    context = getattr(todo, "context", None)
    return context if isinstance(context, dict) else {}


def _todo_value(todo: Any, field: str) -> Any:
    value = getattr(todo, field, None)
    if value is not None:
        return value
    return _todo_context(todo).get(field)


def _todo_sources(todo: Any) -> set[str]:
    """Resolve the same upload bindings on a planner Todo or its checkpoint dict."""
    fields = todo if isinstance(todo, dict) else vars(todo)
    values: list[Any] = [
        *(fields.get("required_artifacts") or []),
        *(fields.get("allowed_artifacts") or []),
        fields.get("entry_artifact"),
    ]
    context = fields.get("context") or {}
    for key in ("input_artifacts", "required_artifacts", "allowed_artifacts"):
        raw = context.get(key)
        if isinstance(raw, list):
            values.extend(raw)
        elif raw:
            values.append(raw)
    return {_source_key(str(value)) for value in values if str(value or "").strip()}


def _todo_skills(todo: Any, canonicalize: Callable[[list[str]], list[str]]) -> set[str]:
    context = _todo_context(todo)
    names = [
        *(getattr(todo, "skills", None) or []),
        getattr(todo, "stage_skill", None),
        context.get("stage_skill"),
    ]
    return set(canonicalize([str(name) for name in names if str(name or "").strip()]))


def _inspection_template_sources(
    todo: Any,
    *,
    binding: dict[str, Any],
    workflow_name: str,
    inspection_sources: set[str],
    canonicalize: Callable[[list[str]], list[str]],
) -> set[str] | None:
    """Recognize only an unambiguous preparation template, not a gene phase.

    The disposition already selects the source and Skill. Fill transport/runtime
    fields only; conflicting sources, scientific authority or phase metadata
    must remain visible to ordinary preflight instead of being erased.
    """

    context = _todo_context(todo)
    allowed_context = {
        "source_key", "source_path", "upload_path", "input_artifacts", "required_artifacts",
        "allowed_artifacts", "target", "requested_target", "todo_type",
        "stage_skill", "workflow", "requested_input_sequence_kind",
    }
    if (
        set(context) - allowed_context
        or getattr(todo, "status", None) not in {"pending", "planned"}
        or getattr(todo, "phase_status", None) not in {None, "pending", "planned"}
        or getattr(todo, "phase_revision", None) not in {None, 1}
        or _todo_skills(todo, canonicalize) != set(binding["skill_names"])
        or set(getattr(todo, "tools", None) or [])
        - {"inspect_uploaded_inputs", "read_skill_file", "run_code"}
    ):
        return None
    for field, expected in (
        ("todo_type", binding["todo_type"]),
        ("stage_skill", binding["stage_skill"]),
        ("workflow", workflow_name),
    ):
        if any(value not in (None, "", expected) for value in (
            getattr(todo, field, None), context.get(field),
        )):
            return None
    if any(getattr(todo, field, None) not in (None, "", [], {}) for field in (
        "phase_id", "phase_name", "phase_index", "phase_total", "stage",
        "entry_artifact", "result", "validation_status", "validation_summary",
        "forbidden_outputs", "failure_policy", "mode",
    )):
        return None

    source_groups: list[set[str]] = []
    for field in ("required_artifacts", "allowed_artifacts", "input_artifacts"):
        for value in (getattr(todo, field, None), context.get(field)):
            if value in (None, [], ""):
                continue
            values = value if isinstance(value, list) else [value]
            if not all(isinstance(item, str) and item.strip() for item in values):
                return None
            source_groups.append({_source_key(item) for item in values})
    for field in ("source_key", "source_path", "upload_path"):
        if field in context:
            value = context[field]
            if not isinstance(value, str) or not value.strip():
                return None
            source_groups.append({_source_key(value)})
    if not source_groups:
        # One explicit per-file disposition is enough to bind its sole
        # preparation template. Multiple sources cannot be assigned by guess.
        return set(inspection_sources) if len(inspection_sources) == 1 else None
    sources = source_groups[0]
    if any(group != sources for group in source_groups[1:]):
        return None
    return sources if sources and sources.issubset(inspection_sources) else None


def materialize_uploaded_input_preparation_todos(
    decision: Any,
    upload_context: dict[str, Any] | None,
    *,
    workflow_name: str,
    todo_factory: Callable[..., Any],
    canonicalize_skills: Callable[[list[str]], list[str]],
) -> None:
    """Insert missing source-bound preparation Todos from the Skill contract."""

    if (
        getattr(decision, "action_type", None) != "propose_plan"
        or str(getattr(decision, "workflow_name", "") or "").strip()
        != workflow_name
        or not isinstance(upload_context, dict)
    ):
        return
    raw_files = upload_context.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        return
    files = {
        _source_key(str(item.get("source_key") or "")): item
        for item in raw_files
        if isinstance(item, dict) and item.get("source_key")
    }
    if not files:
        return
    declarations = _dispositions(upload_context)
    inserted: list[Any] = []
    handling_items = getattr(decision, "uploaded_input_handling", None) or []
    todos = getattr(decision, "todos", None) or []
    inspection_sources = {
        _source_key(str(getattr(item, "source_key", "") or ""))
        for item in handling_items
        if getattr(item, "handling", None) == _UPLOAD_INSPECTION_DISPOSITION
    } & set(files)
    for item in handling_items:
        if getattr(item, "handling", None) != _UPLOAD_INSPECTION_DISPOSITION:
            continue
        source_key = _source_key(str(getattr(item, "source_key", "") or ""))
        declaration = declarations.get(getattr(item, "handling", None)) or {}
        binding = declaration.get("todo_binding")
        if source_key not in files or not isinstance(binding, dict):
            continue
        required_skills = [
            str(value).strip()
            for value in binding.get("skill_names") or []
            if str(value).strip()
        ]
        stage_skill = str(binding.get("stage_skill") or "").strip()
        todo_type = str(binding.get("todo_type") or "").strip()
        required_tools = [
            str(value).strip()
            for value in binding.get("required_tools") or []
            if str(value).strip()
        ]
        if not required_skills or not stage_skill or not todo_type or not required_tools:
            continue
        matching = [
            todo
            for todo in todos
            if str(_todo_value(todo, "todo_type") or "").strip() == todo_type
            and str(_todo_value(todo, "stage_skill") or "").strip() == stage_skill
            and source_key in _todo_sources(todo)
            and set(required_skills).issubset(_todo_skills(todo, canonicalize_skills))
            and set(required_tools).issubset(set(getattr(todo, "tools", None) or []))
        ]
        if matching:
            continue
        templates = [
            (todo, sources)
            for todo in todos
            if (sources := _inspection_template_sources(
                todo, binding=binding, workflow_name=workflow_name,
                inspection_sources=inspection_sources,
                canonicalize=canonicalize_skills,
            )) is not None and source_key in sources
        ]
        if len(templates) == 1:
            todo, sources = templates[0]
            paths = sorted(sources)
            todo.todo_type = todo_type
            todo.stage_skill = stage_skill
            todo.skills = list(required_skills)
            todo.tools = list(dict.fromkeys([*(todo.tools or []), *required_tools]))
            todo.required_artifacts = paths
            todo.allowed_artifacts = list(paths)
            todo.context = {
                **_todo_context(todo), "todo_type": todo_type,
                "stage_skill": stage_skill, "input_artifacts": list(paths),
                "required_artifacts": list(paths), "allowed_artifacts": list(paths),
            }
            continue
        filename = str(files[source_key].get("source_key") or source_key).rsplit(
            "/", 1
        )[-1]
        inserted.append(
            todo_factory(
                name=f"Inspect uploaded input {filename}",
                description=(
                    "Inspect the source-bound upload and materialize its typed "
                    "semantic inventory before dependent sequence identity work."
                ),
                status="pending",
                skills=required_skills,
                tools=required_tools,
                todo_type=todo_type,
                stage_skill=stage_skill,
                required_artifacts=[source_key],
                allowed_artifacts=[source_key],
                context={
                    "todo_type": todo_type,
                    "stage_skill": stage_skill,
                    "input_artifacts": [source_key],
                    "required_artifacts": [source_key],
                    "allowed_artifacts": [source_key],
                },
            )
        )
    if inserted:
        decision.todos[0:0] = inserted
