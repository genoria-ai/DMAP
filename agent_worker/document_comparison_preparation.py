"""Source contracts for comparing existing record IDs, lengths, digests and recorded metrics."""
import re
from copy import deepcopy
import json
from pathlib import PurePosixPath

from agent_worker.input_inventory_parser import FASTA_SUFFIXES
from agent_worker.readonly_json_inspection import _SOURCE_FIELDS, _descriptive_annotations, _relative_key
from agent_worker.schema import TodoItemModel
from agent_worker.tool_policy import allowed_tool_names_for_todo, is_review_todo
from agent_worker.uploaded_input_facts import digest

PROFILE = "document_record_comparison.v1"
INSPECTION = "source_bound_document_inspection"
REPORT = "source_bound_document_report"
_DISPOSITION = "inspect_with_uploaded_input_skill"
DOCUMENT_INSPECTION_TOOLS = frozenset({"read_skill_file", "inspect_uploaded_inputs", "read_uploaded_input_facts"})
_SHA = re.compile(r"sha256:[0-9a-f]{64}")


def document_comparison_file_counts(keys):
    suffixes = [PurePosixPath(key).suffix.lower() for key in keys]
    catalogs = sum(suffix in FASTA_SUFFIXES for suffix in suffixes)
    json_files = suffixes.count(".json")
    return catalogs, json_files, len(suffixes) - catalogs - json_files


def supports_document_comparison_layout(keys):
    catalogs, json_files, others = document_comparison_file_counts(keys)
    return catalogs >= 2 and json_files >= 1 and others == 0


def _standalone(state):
    return not any(state.get(key) for key in ("workflow_name", "phase_plan", "active_phase"))


def preplanning_record_metadata(state, inventory, evidence):
    """Keep record bodies and unverified snippets out of the prospective audit prompt."""
    paths = {item["path"] for item in inventory if isinstance(item,dict) and isinstance(item.get("path"),str)
             and item["path"].startswith("uploads/")}
    from agent_worker.document_request_guard import FIELD, possible_record_audit
    if ((not _standalone(state) and not state.get(FIELD)) or not possible_record_audit(inventory) or not isinstance(evidence, dict)):
        return evidence
    safe = []
    for file in evidence.get("files") or []:
        if file.get("path") not in paths:
            continue
        row = {key:file[key] for key in ("status","path","file_name","type","size_bytes","read_bytes",
               "truncated","content_kind","content_type","sha256_read_prefix") if key in file}
        if file.get("content_kind") == "json":
            row["json_summary"] = {"format":"json", "top_level_type":(file.get("json_summary") or {}).get("top_level_type")}
        elif file.get("content_kind") == "sequence":
            summary = file.get("sequence_summary") or {}
            row["sequence_summary"] = {key:summary[key] for key in ("record_count","total_length_observed") if key in summary}
        safe.append(row)
    return {**evidence, "files":safe}


def _valid_hashes(hashes):
    if not isinstance(hashes,dict) or not all(isinstance(k,str) for k in hashes) or not supports_document_comparison_layout(hashes):
        return False
    for key, sha in hashes.items():
        if not isinstance(key,str) or not isinstance(sha,str) or not _SHA.fullmatch(sha):
            return False
        parts = key.split("/")
        if parts[0] != "uploads" or any(part in {"",".",".."} for part in parts) or "\\" in key:
            return False
        if len(parts) > 2 and re.fullmatch(r"[0-9a-f]{64}",parts[1]) and parts[1] != sha[7:]:
            return False
    return True


def metadata_comparison_available(state, context):
    if not _standalone(state) or not context:
        return False
    hashes = {f.get("source_key"):f.get("source_file_sha256") for f in context.get("files") or []}
    return _valid_hashes(hashes)


def bound_comparison_sources(state, user_id, session_id, run_id):
    """Return the restrictive inspection binding. Marked drift and downstream reads fail closed."""
    state = state or {}
    from agent_worker.document_request_guard import FIELD, known_document_guard
    config = {"configurable":{"user_id":user_id,"session_id":session_id,"run_id":run_id}}
    required = known_document_guard(state,config)
    todos = state.get("todos") or []
    marked = [t for t in todos if any(k in (t.get("context") or {}) for k in (INSPECTION, REPORT))]
    if not marked:
        if required:
            raise ValueError("unmarked_record_comparison_inspection")
        for step in state.get("steps") or []:
            if not state.get("current_todo") or step.get("todo_id") != state["current_todo"]:
                continue
            for run in step.get("tool_runs") or []:
                if run.get("name") != "inspect_uploaded_inputs" or run.get("status") != "done" or run.get("error"):
                    continue
                result = run.get("output")
                if isinstance(result,str) and PROFILE in result:
                    try:
                        result = json.loads(result)
                    except (ValueError,RecursionError):
                        continue
                if isinstance(result,dict) and ((result.get("inventory") or {}).get("metadata") or {}).get("document_comparison_profile") == PROFILE:
                    raise ValueError("record_comparison_reader_binding_lost")
        return None
    readers = [t for t in marked if INSPECTION in (t.get("context") or {})]
    if len(readers) != 1 or readers[0].get("id") != state.get("current_todo") or not _standalone(state):
        raise ValueError("record_comparison_read_outside_bound_inspection")
    reader = readers[0]
    ctx = reader["context"]
    marker = ctx[INSPECTION]
    guard = state.get(FIELD)
    if guard is not None and (not isinstance(guard,dict) or guard.get("mode")!="metadata_only" or guard.get("binding")!=marker):
        raise ValueError("record_comparison_request_binding_changed")
    if not isinstance(marker,dict) or not isinstance(state.get("goal"),str) or not state["goal"]:
        raise ValueError("invalid_record_comparison_binding")
    hashes = marker.get("source_sha256")
    if not _valid_hashes(hashes):
        raise ValueError("invalid_record_comparison_source_hashes")
    paths = sorted(hashes)
    if (
        marker.get("schema_version") != PROFILE or marker.get("source_keys") != paths
        or marker.get("goal_sha256") != digest(state["goal"].encode())
        or not all(v and str(v)==marker.get(k) for k,v in (("user_id",user_id),("session_id",session_id),("run_id",run_id)))
        or (reader.get("todo_type") or ctx.get("todo_type")) != "upload_inspection" or REPORT in ctx
        or reader.get("status") in {"cancelled", "superseded", "failed"}
        or any(owner.get(k) != paths for owner,k in ((reader,"required_artifacts"),(reader,"allowed_artifacts"),
                 (ctx,"input_artifacts"),(ctx,"required_artifacts"),(ctx,"allowed_artifacts")))
        or any(t["context"].get(REPORT) != marker for t in marked if t is not reader)
        # A plan may pre-author the paired report Todo with its tools already
        # declared (the Planner contract allows this); that is not drift. A
        # mismatched or absent REPORT marker already fails this same check, so
        # only an unmatched marker here is evidence of an unrelated/rogue Todo.
        or any((t.get("context") or {}).get(REPORT)!=marker for t in todos
               if t is not reader and t.get("status") not in {"cancelled","superseded"})
    ):
        raise ValueError("stale_or_conflicting_record_comparison_binding")
    sources = {k:{"source_file_sha256":sha} for k,sha in hashes.items()}
    try:
        _declared_groups(reader,ctx,sources,verify_ids=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("record_comparison_source_declarations_changed") from exc
    return dict(hashes)


def _declared_groups(fields, ctx, files, *, verify_ids):
    """Return one internally consistent explicit set. Additional sources extend one exact primary."""
    groups = []
    for owner in (fields, ctx):
        for key in _SOURCE_FIELDS:
            raw = owner.get(key)
            if not raw:
                continue
            values = raw if isinstance(raw,list) else [raw]
            if key == "source_key" and ctx.get("additional_sources") is not None:
                if not isinstance(ctx["additional_sources"],list):
                    raise ValueError
                values = list(values)
                for extra in ctx["additional_sources"]:
                    if isinstance(extra,dict):
                        if set(extra) - {"source_key","artifact_id","source_file_sha256"}:
                            raise ValueError
                        path = extra.get("source_key")
                        if not isinstance(path,str):
                            raise ValueError
                        actual = files.get(path, {})
                        for field in (("source_file_sha256","artifact_id") if verify_ids else ("source_file_sha256",)):
                            if field in extra and (not actual.get(field) or actual[field] != extra[field]):
                                raise ValueError
                        values.append(path)
                    else:
                        values.append(extra)
            if not all(isinstance(v,str) for v in values):
                raise ValueError
            paths = [_relative_key(v) for v in values if _relative_key(v) != "input_inventory.json"]
            if paths:
                if len(paths) != len(set(paths)) or not set(paths) <= files.keys():
                    raise ValueError
                groups.append(set(paths))
    if "additional_sources" in ctx and not ctx.get("source_key"):
        raise ValueError
    primary = files.get(_relative_key(str(ctx.get("source_key") or ""))) or {}
    identity = ("artifact_id","source_file_sha256") if verify_ids else ("source_file_sha256",)
    if any(k in ctx and (not primary.get(k) or ctx[k] != primary[k]) for k in identity):
        raise ValueError
    if groups and any(g != groups[0] for g in groups):
        raise ValueError
    return groups[0] if groups else set()


def _safe_plan_sources(todo, files):
    ctx = todo.context
    sources = _declared_groups(todo.model_dump(),ctx,files,verify_ids=True)
    extras = set(ctx) - {*_SOURCE_FIELDS, "additional_sources","artifact_id","source_file_sha256","stage_skill","todo_type"}
    for key in extras:
        value = ctx[key]
        if key.endswith(("_source_key","_source_path")):
            if not isinstance(value,str) or _relative_key(value) not in files:
                raise ValueError
        elif isinstance(value,str) and value in files:
            # An exact descriptive cross-reference never increases the approved set.
            continue
        elif not _descriptive_annotations(ctx, {key}):
            raise ValueError
    return sources


def document_comparison_candidate(decision, upload_context, state, config):
    """Build a private metadata-only proposal for a separate semantic review before publication."""
    from agent_worker.document_request_guard import DISABLED as _DOCUMENT_GUARD_DISABLED
    if _DOCUMENT_GUARD_DISABLED:
        # See the matching kill switch and rationale in document_request_guard.py.
        return None
    if (decision.action_type != "propose_plan" or not decision.todos or not upload_context
        or not _standalone(decision.model_dump()) or not _standalone(state) or decision.workflow_context
        or decision.clarification or decision.plan_action not in (None,"create_new_plan")):
        return None
    files = {file["source_key"]:file for file in upload_context.get("files") or [] if file.get("source_key")}
    selected = [_relative_key(row.source_key) for row in decision.uploaded_input_handling if row.handling == _DISPOSITION]
    hashes = {key:files[key].get("source_file_sha256") for key in selected if key in files}
    if (len(selected) != len(files) or set(selected) != set(files) or len(decision.uploaded_input_handling) != len(files)
        or not _valid_hashes(hashes)):
        return None
    declarations = (upload_context.get("planning_contract") or {}).get("dispositions") or []
    binding = next((d.get("todo_binding") for d in declarations if d.get("id")==_DISPOSITION),None)
    if not binding or binding.get("position") != "first_active" or binding.get("source_binding") != "required":
        return None
    skills, stage, kind = binding.get("skill_names"), binding.get("stage_skill"), binding.get("todo_type")
    if not skills or not stage or kind != "upload_inspection":
        return None
    tools = allowed_tool_names_for_todo({"skills":skills,"stage_skill":stage,"tools":binding.get("required_tools") or []})
    if tools != DOCUMENT_INSPECTION_TOOLS:
        return None
    cfg = config.get("configurable") or {}
    scope = {"user_id":cfg.get("user_id"),"session_id":cfg.get("session_id") or cfg.get("thread_id"),"run_id":cfg.get("run_id")}
    goal = state.get("goal")
    if not all(scope.values()) or not isinstance(goal,str) or not goal:
        return None
    paths = sorted(hashes)
    marker = {"schema_version":PROFILE, **{k:str(v) for k,v in scope.items()}, "goal_sha256":digest(goal.encode()),
              "source_keys":paths, "source_sha256":hashes}
    proposed = [todo.model_copy(deep=True) for todo in decision.todos]
    reader = None
    for i,todo in enumerate(proposed):
        t = todo.model_dump(); ctx = todo.context
        if (todo.status not in {"pending","planned"} or todo.phase_status not in {None,"pending","planned"}
            or is_review_todo(t) or todo.phase_revision not in (None,1)
            or set(todo.skills) - set(skills) or any(v not in (None,"",stage) for v in (todo.stage_skill,ctx.get("stage_skill")))
            or INSPECTION in ctx or REPORT in ctx
            or any(t.get(k) not in (None,"",[],{}) for k in ("mode","workflow","stage","phase_id","phase_name",
               "phase_index","phase_total","result","failure_policy","validation_status","validation_summary","forbidden_outputs"))):
            return None
        try:
            sources = _safe_plan_sources(todo,files)
        except ValueError:
            return None
        declared_type = todo.todo_type or ctx.get("todo_type")
        if todo.todo_type and ctx.get("todo_type") not in (None,todo.todo_type):
            return None
        is_reader = declared_type == kind or bool(set(todo.tools) & (tools - {"read_skill_file"})) or (
            i == 0 and not declared_type and (todo.skills or todo.stage_skill == stage or ctx.get("stage_skill") == stage))
        if is_reader:
            if i or reader is not None or not set(todo.tools) <= tools or declared_type not in (None,kind):
                return None
            if sources and sources != set(paths):
                return None
            reader = todo
        elif todo.tools or todo.skills or todo.stage_skill or ctx.get("stage_skill"):
            # A requested capability on a reporting step is not silently removed or reinterpreted.
            return None
    if reader is None:
        reader = TodoItemModel(name="Inspect the uploaded record collections and metrics",
            description=("Inventory catalog membership and the recorded aggregate endpoints. Register other "
                         "JSON attachments by source identity only." if len(paths) > 3 else
                         "Inventory the existing record IDs, lengths, content digests and source-labelled metrics for the comparison."))
        proposed.insert(0,reader)
    reader.todo_type, reader.skills, reader.stage_skill, reader.tools = kind, list(skills), stage, sorted(tools)
    reader.required_artifacts, reader.allowed_artifacts = list(paths), list(paths)
    reader.context.update(todo_type=kind,stage_skill=stage,input_artifacts=list(paths),required_artifacts=list(paths),
                          allowed_artifacts=list(paths))
    reader.context[INSPECTION] = deepcopy(marker)
    for todo in proposed[1:]:
        todo.context[REPORT] = deepcopy(marker)
    return proposed
