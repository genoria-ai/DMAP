"""Carry exact reviewed JSON upload sources through a standalone document inspection."""
from __future__ import annotations

import json
import re
from typing import Mapping

from agent_worker.schema import TodoItemModel
from agent_worker.skill_execution_contract import SkillExecutionContractError
from agent_worker.tool_policy import allowed_tool_names_for_todo, is_review_todo, ordered_todo_skill_names, todo_is_upload_inspection
from agent_worker.todo_contract import todo_contract
from agent_worker.uploaded_input_facts import PAGE_SCHEMA, _tool_results


class InspectionBindingError(ValueError):
    pass


_SOURCE_FIELDS = ("input_artifacts", "allowed_artifacts", "required_artifacts", "entry_artifact",
                  "source_key", "source_path", "upload_path")
_INSPECTION_DISPOSITION = "inspect_with_uploaded_input_skill"
_REPORT_TYPES = {"report", "summary", "analysis", "analysis_report"}
_CONTROL_WORDS = {
    "action", "actions", "allow", "approval", "approved", "authority", "auth", "bucket", "callback", "command",
    "controller", "credentials", "delegate", "device", "endpoint", "execute", "execution",
    "external", "handler", "hook", "key", "mode", "operation", "owner", "path", "permission", "phase",
    "policy", "receipt", "review", "route", "run", "sandbox", "script", "session", "skill", "skills",
    "stage", "storage", "tool", "tools", "trust", "trusted", "url", "uri", "workflow",
}


def _descriptive_annotations(context, extra_keys):
    """Only passive literals can be submitted for read-only scope confirmation."""
    for key in extra_keys:
        name = re.sub(r"([a-z])([A-Z])", r"\1_\2", key).lower()
        words = set(re.split(r"[^a-z0-9]+", name))
        if key in TodoItemModel.model_fields or (key != "forbidden_actions" and words & _CONTROL_WORDS):
            return False
        raw = context[key]
        values = raw if isinstance(raw, list) else [raw]
        for value in values:
            if type(value) not in (str, int, float):
                return False
            if isinstance(value, str) and (
                "://" in value or "uploads/" in value or "\\" in value or value.strip().startswith(("/", "../", "~/"))
                or ("source" in words and ".json" in value.lower())
            ):
                return False
    return True


def standalone_document_plan(plan: Mapping, todos: list[dict]) -> bool:
    if plan.get("workflow_name") or plan.get("phase_plan") or plan.get("active_phase"):
        return False
    read_tools = {"inspect_uploaded_inputs", "read_uploaded_input_facts", "read_skill_file",
                  "read_document_parse_file", "inspect_workspace_file"}
    for todo in todos:
        if todo.get("status") in {"cancelled", "superseded"}:
            continue
        context = todo.get("context") or {}
        if is_review_todo(todo) or any(todo.get(key) or context.get(key) for key in ("workflow", "phase_id")):
            return False
        try:
            if not allowed_tool_names_for_todo(todo) <= read_tools:
                return False
        except SkillExecutionContractError:
            return False
    return True


def json_document_analysis_plan(state, todos, current):
    """An approved JSON inspection followed only by ordinary document analysis."""
    if any(state.get(key) for key in ("workflow_name", "phase_plan", "active_phase")):
        return False
    sources = todo_contract(current)["allowed_artifacts"]
    if not sources or not all(p.startswith("uploads/") and p.lower().endswith(".json") for p in sources):
        return False
    other = [t for t in todos if t.get("id") != current.get("id") and t.get("status") not in {"cancelled", "superseded"}]
    if not other or not todo_is_upload_inspection(current):
        return False
    for todo in other:
        context = todo.get("context") or {}
        kind = todo_contract(todo)["todo_type"]
        if (kind not in {None, "analysis", "data_analysis", "report", "summary", "analysis_report"}
                or is_review_todo(todo)
                or any(todo.get(k) or context.get(k) for k in ("workflow", "phase_id"))
                or set(ordered_todo_skill_names(todo)) - {"uploaded-input-inspection"}
                or set(todo.get("tools") or context.get("tools") or []) - {"run_code", "read_skill_file", "inspect_uploaded_inputs", "read_uploaded_input_facts", "inspect_workspace_file"}):
            return False
    return True


def _relative_key(value: str) -> str:
    for prefix in ("/home/user/bucket/", "/home/user/workspace/", "/home/gem/bucket/"):
        if value.startswith(prefix):
            return value[len(prefix):]
    return value


def _source_groups(todo: Mapping) -> list[list[str]]:
    groups = []
    for owner in (todo, todo.get("context") or {}):
        for key in _SOURCE_FIELDS:
            raw = owner.get(key)
            if not raw:
                continue
            values = raw if isinstance(raw, list) else [raw]
            if key == "source_key" and "source_bound_document_inspection" in owner:
                # A reviewed mixed-record plan can express one primary receipt plus additional
                # receipts. The document reader verifies all keys and digests against its binding.
                extra = owner.get("additional_sources") or []
                if isinstance(extra,list):
                    values = [*values, *(v.get("source_key") if isinstance(v,dict) else v for v in extra)]
            paths = [_relative_key(str(item)) for item in values]
            group = [path for path in paths if path != "input_inventory.json"]
            if group:
                groups.append(group)
    return groups


def _json_sources(groups: list[list[str]]) -> list[str] | None:
    """Every populated mirror must name the same inputs. The inventory is an output."""
    if not groups or not any(path.lower().endswith(".json") for group in groups for path in group):
        return None
    sources = groups[0]
    if any(len(set(group)) != len(group) or set(group) != set(sources) for group in groups):
        raise InspectionBindingError("JSON inspection has contradictory source declarations")
    return sources if all(path.lower().endswith(".json") for path in sources) else None


def _materialize_report_preparation(decision, context, selected, verified, *, report_annotations=False):
    """Before review, complete a unique declared reader or prepend it to a plain report."""
    rows = decision.uploaded_input_handling
    if (
        not selected or not decision.todos or decision.workflow_context or decision.clarification
        or decision.plan_action not in (None, "create_new_plan")
        or not all(key.startswith("uploads/") and key.lower().endswith(".json") for key in selected)
        or len(rows) != len(verified) or {_relative_key(row.source_key) for row in rows} != verified
        or any(row.handling not in {_INSPECTION_DISPOSITION, "not_relevant"} for row in rows)
    ):
        return
    declarations = (context.get("planning_contract") or {}).get("dispositions") or []
    binding = next((row.get("todo_binding") for row in declarations if row.get("id") == _INSPECTION_DISPOSITION), None)
    if not binding or binding.get("source_binding") != "required" or binding.get("position") != "first_active":
        return
    skills = binding.get("skill_names") or []
    stage = binding.get("stage_skill")
    todo_type = binding.get("todo_type")
    tools = binding.get("required_tools") or []
    if not skills or not stage or not todo_type or not tools:
        return
    runtime_tools = allowed_tool_names_for_todo({"skills":skills, "stage_skill":stage, "tools":tools})
    if not set(tools) <= runtime_tools <= {"read_skill_file", "inspect_uploaded_inputs", "read_uploaded_input_facts"}:
        return

    template = None
    reported_sources = set()
    for index, todo in enumerate(decision.todos):
        fields = todo.model_dump()
        ctx = todo.context
        if ctx.get("todo_type") is not None and not isinstance(ctx["todo_type"], str):
            return
        extra_keys = set(ctx) - {*_SOURCE_FIELDS, "todo_type", "stage_skill"}
        declared_types = {value for value in (todo.todo_type, ctx.get("todo_type")) if value}
        report_step = report_annotations and index > 0 and len(declared_types) <= 1 and declared_types <= _REPORT_TYPES
        if (
            todo.status not in {"planned", "pending"} or todo.phase_status not in {None,"planned","pending"}
            or todo.plan_action not in (None, "create_new_plan")
            or todo.phase_revision not in {None,1}
            or (extra_keys and (not report_annotations or not _descriptive_annotations(ctx, extra_keys)))
            or any(fields.get(k) not in (None, "", [], {}) for k in (
                "stage", "mode", "workflow", "phase_id", "phase_name", "phase_index", "phase_total",
                "forbidden_outputs", "failure_policy", "result", "validation_status", "validation_summary",
            ))
            or any(v not in (None,"",stage) for v in (todo.stage_skill, ctx.get("stage_skill")))
            or (not report_step and declared_types - {todo_type})
            or set(todo.skills) - set(skills)
        ):
            return
        groups = _source_groups(fields)
        try:
            sources = set(_json_sources(groups) or [])
        except InspectionBindingError:
            return
        if groups and (not sources or not sources <= selected):
            return
        is_reader = not report_step and bool(todo.skills or todo.stage_skill or ctx.get("stage_skill") or
                         todo.todo_type or ctx.get("todo_type") or set(todo.tools) & set(tools))
        if is_reader:
            if index != 0 or template is not None or not set(todo.tools) <= runtime_tools:
                return
            if sources != selected and (sources or len(selected) != 1):
                return
            if report_annotations and (len(selected) != 1 or sources != selected
                    or declared_types != {todo_type} or not (todo.skills or todo.stage_skill or ctx.get("stage_skill"))):
                return
            template = todo
        else:
            if set(todo.tools) - {"inspect_workspace_file"}:
                return
            reported_sources.update(sources)
    if template is None and (report_annotations or len(selected) > 1 and reported_sources != selected):
        return
    paths = sorted(selected)
    if template is None:
        template = TodoItemModel(name="Inspect the uploaded JSON", description=(
            "Read the selected uploaded JSON and record its source-bound facts for the report."
        ))
        decision.todos.insert(0, template)
    template.todo_type = todo_type
    template.stage_skill = stage
    template.skills = list(skills)
    template.tools = list(dict.fromkeys([*template.tools, *tools]))
    template.required_artifacts = template.required_artifacts or list(paths)
    template.allowed_artifacts = template.allowed_artifacts or list(paths)
    template.context.update(todo_type=todo_type, stage_skill=stage)
    for key, value in (("input_artifacts", paths), ("required_artifacts", template.required_artifacts),
                       ("allowed_artifacts", template.allowed_artifacts)):
        if not template.context.get(key):
            template.context[key] = list(value)


def planner_json_bindings(decision, context, *, materialize: bool = False, report_annotations: bool = False) -> list[str]:
    if decision.action_type != "propose_plan" or decision.workflow_name:
        return []
    plan = decision.model_dump()
    if not standalone_document_plan(plan, plan["todos"]):
        return []
    verified = {item["source_key"] for item in (context or {}).get("files") or []
                if isinstance(item, dict) and item.get("source_key")}
    selected = {_relative_key(entry.source_key) for entry in decision.uploaded_input_handling
                if entry.handling == _INSPECTION_DISPOSITION} & verified
    if materialize and context:
        _declare_existing_mixed_reader_tools(decision, context, selected, verified)
        _materialize_report_preparation(decision, context, selected, verified, report_annotations=report_annotations)
    inspections = [todo for todo in decision.todos if todo.status not in {"cancelled","superseded"}
                   and todo_is_upload_inspection(todo.model_dump())]
    permitted = sorted(key for key in selected if key.lower().endswith(".json"))
    errors = []
    for todo in inspections:
        groups = _source_groups(todo.model_dump())
        try:
            sources = _json_sources(groups)
        except InspectionBindingError:
            sources = []
        if not groups and permitted:
            sources = []
        if sources is not None and (not sources or not set(sources) <= set(permitted)):
            errors.append("JSON inspection requires an exact selected source. Verified inspection keys: " + json.dumps(permitted))
    return errors


def _declare_existing_mixed_reader_tools(decision, context, selected, verified):
    """Align an explicit, reviewed reader with its effective read-only tool set."""
    if not selected or selected != verified or not decision.todos or decision.workflow_context or decision.clarification:
        return
    if not 0 < sum(key.lower().endswith(".json") for key in selected) < len(selected):
        return
    rows = decision.uploaded_input_handling
    if len(rows) != len(selected) or any(row.handling != _INSPECTION_DISPOSITION for row in rows):
        return
    if not all(isinstance(f, dict) and re.fullmatch(r"sha256:[0-9a-f]{64}", str(f.get("source_file_sha256", "")))
               for f in context["files"]):
        return
    todo = decision.todos[0]
    fields = todo.model_dump()
    if (todo.tools or todo.todo_type != "upload_inspection" or todo.stage_skill != "uploaded-input-inspection"
            or todo.skills != ["uploaded-input-inspection"] or is_review_todo(fields)):
        return
    groups = _source_groups(fields)
    if not groups or any(len(g) != len(selected) or set(g) != selected for g in groups):
        return
    if any(allowed_tool_names_for_todo(other.model_dump()) for other in decision.todos[1:]):
        return
    dispositions = (context.get("planning_contract") or {}).get("dispositions") or []
    binding = next((d.get("todo_binding") for d in dispositions if d.get("id") == _INSPECTION_DISPOSITION), None)
    if not binding or binding.get("source_binding") != "required" or binding.get("position") != "first_active":
        return
    tools = binding.get("required_tools") or []
    allowed = allowed_tool_names_for_todo(fields)
    if tools and set(tools) <= allowed <= {"inspect_uploaded_inputs", "read_uploaded_input_facts", "read_skill_file"}:
        # The assigned Skill already authorizes every tool. Do not grant new
        # capabilities, bind new sources or change any downstream step.
        todo.tools = list(tools)


def reviewed_json_sources(todo: Mapping, steps: list) -> list[str] | None:
    groups = _source_groups(todo)
    if groups:
        return _json_sources(groups)
    # Receipts establish what was inspected, never what an unbound Todo was authorized to read.
    inventory_keys = []
    page_keys = set()
    for run, result in _tool_results({"steps": steps}, todo.get("id")):
        if run.get("name") == "inspect_uploaded_inputs" and result.get("status") in {
            "requires_semantic_classification", "ok",
        }:
            inventory = result.get("inventory") or {}
            inventory_keys = [item.get("source_key") for item in inventory.get("uploaded_files", [])]
            if not inventory_keys:
                inventory_keys = (run.get("input") or {}).get("paths") or []
        elif run.get("name") == "read_uploaded_input_facts" and result.get("schema_version") == PAGE_SCHEMA:
            if result.get("source_key"):
                page_keys.add(result["source_key"])
            else:
                page_keys.update(item.get("source_key") for item in result.get("items", []))
    keys = inventory_keys or page_keys
    if not keys:
        for step in reversed(steps):
            if step.get("todo_id") != todo.get("id"):
                continue
            for run in reversed(step.get("tool_runs") or []):
                if run.get("name") == "inspect_uploaded_inputs":
                    keys = (run.get("input") or {}).get("paths") or []
                    if keys:
                        break
            if keys:
                break
    if keys and all(isinstance(key, str) and key.lower().endswith(".json") for key in keys):
        raise InspectionBindingError("No approved JSON upload source is bound to this inspection Todo")
    return None


def approved_json_sources(state: Mapping | None, *, requested_paths=None) -> list[str] | None:
    state = state or {}
    todos = state.get("todos") or []
    if not standalone_document_plan(state, todos):
        return None
    todo = next((t for t in todos if t.get("id") == state.get("current_todo")), None)
    sources = reviewed_json_sources(todo, state.get("steps") or []) if todo and todo_is_upload_inspection(todo) else None
    if sources is None and isinstance(requested_paths, list) and requested_paths and all(
        isinstance(path, str) and path.lower().endswith(".json") for path in requested_paths
    ):
        raise InspectionBindingError("No approved JSON upload source is bound to this inspection Todo")
    return sources


def bind_inspection_input(args: dict, sources: list[str]) -> dict:
    """Bind a read or context classification to the exact previously reviewed sources."""
    if "paths" in args or "source_keys" in args:
        paths = args.get("paths")
        if paths == [] and "source_keys" not in args and isinstance(args.get("semantic_assignments"), dict):
            from contracts.input_inventory import InputSemanticAssignments, InputSemanticRole
            from agent_worker.uploaded_input_semantics import semantic_contract_ref

            try:
                classification = InputSemanticAssignments.model_validate(args["semantic_assignments"])
            except ValueError:
                classification = None
            if (classification and classification.contract_ref.model_dump(mode="json") == semantic_contract_ref()
                    and all(row.semantic_role == InputSemanticRole.CONTEXT_ONLY for row in classification.assignments)
                    and sources and {row.source_key for row in classification.assignments} == set(sources)):
                # The classification explicitly names every authorized source.
                # Its fact IDs and snapshot bytes still go through normal validation.
                paths = list(sources)
        if ("source_keys" in args or not isinstance(paths, list) or not all(isinstance(p,str) for p in paths)
                or len(paths) != len(sources) or {_relative_key(p) for p in paths} != set(sources)):
            raise InspectionBindingError("Use the exact approved JSON sources " + json.dumps(sources)
                                         + ". Omit paths to use the reviewed binding.")
    return {**args, "paths": list(sources)}


def has_current_json_inventory(state: Mapping, sources: list[str], config: Mapping) -> bool:
    todo_id = state.get("current_todo")
    cfg = config.get("configurable") or {}
    for step in reversed(state.get("steps") or []):
        if step.get("todo_id") != todo_id:
            continue
        for run in reversed(step.get("tool_runs") or []):
            if run.get("name") != "inspect_uploaded_inputs":
                continue
            if run.get("error") or run.get("status") != "done":
                return False
            raw = run.get("output")
            try:
                result = json.loads(raw) if isinstance(raw, str) else raw
                inventory = result["inventory"]
                scope = inventory["metadata"]["inspection_scope"]
                actual = [file["source_key"] for file in inventory["uploaded_files"]]
                return (result["status"] == "ok" and inventory["semantic_status"] == "semantically_classified"
                        and len(actual) == len(sources) and set(actual) == set(sources)
                        and scope["todo_id"] == todo_id and all(
                            scope[key] and (not cfg.get(key) or str(cfg[key]) == scope[key])
                            for key in ("user_id", "session_id", "run_id")))
            except (KeyError, TypeError, ValueError):
                return False
    return False
