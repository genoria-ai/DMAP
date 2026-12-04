"""Preserve an explicit source choice; never infer vector purpose from filenames."""
from __future__ import annotations

import asyncio
from pathlib import PurePosixPath
import re
from typing import Any


_VECTOR_INTENT = re.compile(r"\b(?:vectors?|plasmids?|clon(?:e[sd]?|ing))\b|载体|克隆", re.I)


def device_scope_fact(data: dict) -> dict | None:
    """Project a limiting scope, never an approval or a device configuration."""
    def mentions_vector(obj):
        pending = [obj]
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                pending.extend(value)
                pending.extend(value.values())
            elif isinstance(value, list):
                pending.extend(value)
            elif isinstance(value, str) and _VECTOR_INTENT.search(value.replace("_", " ")):
                return True
        return False

    if data.get("goal") == "device_workflow" and data.get("method") == "PCA":
        inputs = data.get("inputs")
        ref = inputs.get("approved_contract") if isinstance(inputs, dict) else None
        if not isinstance(ref, str) or not ref or mentions_vector(data):
            return None
        path = PurePosixPath(ref)
        if (path.suffix.lower() != ".json" or path.is_absolute() or ".." in path.parts
                or "\\" in ref or str(path) != ref or any(ord(c) < 32 for c in ref)):
            return None
        return {"method": "PCA", "contract_ref": ref}
    scope = data.get("scope")
    if (data.get("protocol") == "PCA" and data.get("physical_run_authorized") is False
            and isinstance(scope, str) and re.search(r"\bonly\b|仅限", scope, re.I)
            and not mentions_vector(data)):
        return {"method": "PCA", "bounded_offline_contract": True}
    return None


def bounded_device_contract(files: list[dict], goal: str) -> dict[str, str] | None:
    """Resolve a request's own contract reference using complete, verified upload previews."""
    if not goal or _VECTOR_INTENT.search(goal.replace("_", " ")):
        return None
    facts = {}
    for f in files:
        key = _upload_key(f.get("source_key"))
        if not key or f.get("file_extension") != ".json":
            continue
        summary = (f.get("readable_evidence") or {}).get("json_summary") or {}
        facts[key] = summary.get("device_scope_fact") or {}
    refs = [(key, v["contract_ref"]) for key, v in facts.items() if "contract_ref" in v]
    if len(refs) != 1:
        return None
    request_key, ref = refs[0]
    matches = ([ref] if ref in facts else []) if ref.startswith("uploads/") else [
        key for key in facts if PurePosixPath(key).name == PurePosixPath(ref).name]
    if len(matches) == 1 and facts[matches[0]].get("bounded_offline_contract") is True:
        return {"request": request_key, "contract": matches[0]}
    return None


async def resolve_device_scope_binding(user_id: str, session_id: str, files: list[dict], goal: str):
    """Read only scope facts for verified JSON uploads outside the normal preview budget."""
    from agent_worker.json_planning_evidence import json_planner_facts
    from agent_worker.workspace_artifacts import inspect_workspace_file_evidence

    sources = [item for item in files if item.get("file_extension") == ".json"]
    if len(sources) < 2 or not goal or _VECTOR_INTENT.search(goal.replace("_", " ")):
        return None
    missing = [item for item in sources if item.get("fact_availability") == "uninspected"]
    if not missing:
        return bounded_device_contract(sources, goal)
    if not user_id or not session_id or len(missing) > 5:
        return None
    projected = []
    for item in missing:
        key = _upload_key(item.get("source_key"))
        size = item.get("source_size_bytes")
        if not key or not item.get("artifact_id") or type(size) is not int or not 0 < size <= 65536:
            return None
        evidence = await asyncio.to_thread(inspect_workspace_file_evidence, user_id, session_id, key, max_bytes=size)
        upload = {"path": key, "size_bytes": size, "sha256": item.get("source_file_sha256")}
        verified = json_planner_facts(upload, evidence, None)["readable_evidence"]
        if verified is None:
            return None
        projected.append({**item, "readable_evidence": verified})
    # The extra previews are local to this scope check, not added to the model's file evidence.
    return bounded_device_contract([item for item in sources if item not in missing] + projected, goal)


def _vector_stage(todo: Any) -> bool:
    return (todo.phase_id == "vector-frame-validation" or todo.context.get("phase_id") == "vector-frame-validation"
            or todo.stage_skill == "vector-assembly-design" or "vector-assembly-design" in todo.skills)


def expands_bounded_device_scope(decision: Any, todos: list, upload_context: dict | None) -> bool:
    binding = (upload_context or {}).get("bounded_device_contract")
    if not binding or decision.action_type != "propose_plan":
        return False
    relevant = {_upload_key(h.source_key) for h in decision.uploaded_input_handling if h.handling != "not_relevant"}
    if not {binding["request"], binding["contract"]} <= relevant:
        return False
    active = [t for t in todos if t.status not in {"done", "failed", "cancelled", "superseded"}]
    if not active:
        return False
    if any(_vector_stage(t) for t in active):
        return True
    ctx = decision.workflow_context or {}
    return (decision.workflow_name == "gene-assembly-workflow"
            and (ctx.get("assembly_mode") == "vector_cloning"
                 or ctx.get("workflow_scope") in (None, "", "full_alphatool", "vector_frame_only")))


def _source(value: Any) -> str:
    value = str(value or "").strip().casefold()
    if value in {"user_upload", "uploaded_file", "upload"}:
        return "user_upload"
    if value in {"public_name", "public", "catalog", "public_provider"}:
        return "public_name"
    return value


def _upload_key(value: Any) -> str:
    path = str(value or "").strip().removeprefix("/home/user/bucket/")
    if (not path.startswith("uploads/") or ".." in PurePosixPath(path).parts
        or str(PurePosixPath(path)) != path or "\\" in path
        or any(ord(char) < 32 for char in path)):
        return ""
    return path


def _resolve_upload(value: Any, available: set[str]) -> str:
    path = _upload_key(value)
    if not path:
        return ""
    matches = [key for key in available if key == path]
    if not matches and len(PurePosixPath(path).parts) == 2:
        matches = [key for key in available if PurePosixPath(key).name == PurePosixPath(path).name]
    return matches[0] if len(matches) == 1 else ""


def vector_phase_use_case(todo: Any) -> str:
    """Preserve explicit purpose, or use this phase's existing Skill recipe.

    The uploaded route skips recommendation, not the workflow's declared use
    case. Read that value from the installed recipe; Python owns no biological
    default and a conflicting authored value must not be silently overwritten.
    """
    if not isinstance(todo, dict):
        return ""
    context = todo.get("context") or {}
    if not isinstance(context, dict):
        return ""
    values = []
    for source in (todo, context):
        for key in ("vector_use_case", "use_case"):
            value = source.get(key)
            if value in (None, ""):
                continue
            if not isinstance(value, str) or any(char in value for char in "\r\n\x00"):
                return ""
            values.append(value.strip())
    if values:
        return values[0] if len(set(values)) == 1 else ""
    for field, required in (("workflow", "gene-assembly-workflow"),
                            ("phase_id", "vector-frame-validation"),
                            ("stage_skill", "vector-assembly-design")):
        present = [source[field] for source in (todo, context) if source.get(field)]
        if not present or any(value != required for value in present):
            return ""
    from agent_worker.skill_execution_contract import load_skill_execution_contract
    contract = load_skill_execution_contract("vector-assembly-design")
    declared = []
    for entry in (contract.get("run_command") or {}).get("entrypoints") or []:
        if entry.get("skill_name") != "vector-recommendation":
            continue
        argv = entry.get("argv_template") or []
        positions = [index for index, token in enumerate(argv) if token == "--use-case"]
        if len(positions) == 1 and positions[0] + 1 < len(argv):
            value = argv[positions[0] + 1]
            if re.fullmatch(r"[a-z][a-z0-9_]*", value):
                declared.append(value)
    return declared[0] if len(declared) == 1 else ""


def vector_request_context_errors(decision: Any, upload_context: dict[str, Any]) -> list[str]:
    """Validate a vector source declaration beside relevant current uploads.

    Declaring a file does not verify topology or approve a design. Those remain
    owned by the installed vector interaction contract and runtime byte checks.
    """
    relevant = {_upload_key(item.source_key) for item in decision.uploaded_input_handling if item.handling != "not_relevant"}
    files = {str(item.get("source_key")): item for item in upload_context.get("files") or [] if isinstance(item, dict)}
    if not relevant or not files:
        return []
    shared = decision.workflow_context if isinstance(decision.workflow_context, dict) else {}
    # Reuse metadata is derived from the current owned artifact projection,
    # never accepted from model-authored workflow context.
    shared.pop("declared_vector_upload", None)
    available = relevant & files.keys() - {""}
    errors = []
    for todo in decision.todos:
        if todo.status in {"done", "failed", "cancelled", "superseded"}:
            continue
        local = todo.context
        if not _vector_stage(todo):
            continue
        conflicts = []
        for field in ("vector_source", "vector_path", "vector_name"):
            if shared.get(field) in (None, "") or local.get(field) in (None, ""):
                continue
            left, right = shared[field], local[field]
            if field == "vector_source":
                left, right = _source(left), _source(right)
            elif field == "vector_path":
                left = _resolve_upload(left, available) or left
                right = _resolve_upload(right, available) or right
            if left != right:
                conflicts.append(f"conflicting_vector_declaration:{field}")
        if conflicts:
            errors.extend(conflicts)
            continue
        context = {**shared, **local}
        source = _source(context.get("vector_source"))
        if not source:
            errors.append("vector_source_declaration_required:preserve_user_upload_or_public_name_choice")
            continue
        if source == "public_name":
            if context.get("vector_path"):
                errors.append("public_vector_source_conflicts_with_file_declaration")
            continue
        if source != "user_upload":
            errors.append("unsupported_vector_source_declaration")
            continue
        path = _upload_key(context.get("vector_path"))
        if not path:
            errors.append("current_vector_upload_path_required")
            continue
        # This resolves a user-declared input reference, not a scientific role.
        # Content-addressed upload keys may differ from the user's bare handle.
        canonical = _resolve_upload(path, available)
        if not canonical:
            errors.append("vector_upload_reference_missing_or_ambiguous")
            continue
        local.update(vector_source="user_upload", vector_path=canonical, vector_source_user_boundary_required=True)
        if shared.get("vector_path"):
            shared["vector_path"] = canonical
        if shared.get("vector_source"):
            shared["vector_source"] = "user_upload"
        # This reference is for reuse in a real source/topology confirmation,
        # never for generating a pretend verified-upload/approval receipt.
        fact = files[canonical]
        local.pop("declared_vector_upload", None)
        sha = str(fact.get("source_file_sha256") or "").lower()
        if re.fullmatch(r"[0-9a-f]{64}", sha):
            sha = "sha256:" + sha
        size = fact.get("source_size_bytes")
        if fact.get("artifact_id") and re.fullmatch(r"sha256:[0-9a-f]{64}", sha) and type(size) is int and size > 0:
            local["declared_vector_upload"] = {
                "artifact_id": fact["artifact_id"], "path": canonical,
                "name": PurePosixPath(canonical).name,
                "sha256": sha, "size_bytes": size,
            }
            if shared.get("vector_path") == canonical:
                shared["declared_vector_upload"] = dict(local["declared_vector_upload"])
    return sorted(set(errors))


def pending_uploaded_vector_review(state: Any, todo: dict[str, Any]) -> Any:
    """Cross the existing user-confirmation gate before any catalog command."""
    from agent_worker.schema import PlanAndAct, ToolCallRequest
    from agent_worker.tool_policy import execution_contracts_for_todo
    from agent_worker.nodes.tools import _vector_input_required_review

    context = todo.get("context") or {}
    if (todo.get("phase_id") or context.get("phase_id")) != "vector-frame-validation":
        return None
    if context.get("vector_source_user_boundary_required") is not True:
        return None
    if (todo.get("vector_authority_route") or context.get("vector_authority_route")) == "explicit_exact_artifact":
        return None
    for step in state.get("steps") or []:
        if step.get("todo_id") != todo.get("id"):
            continue
        for run in step.get("tool_runs") or []:
            if (run.get("name") == "request_expert_review" and run.get("status") == "done"
                and (run.get("input") or {}).get("review_type") == "vector_input_required"):
                return None
    declarations = [reference for contract in execution_contracts_for_todo(todo)
                    for reference in contract.get("delegated_interactions") or []
                    if reference.get("owner_skill") == "vector-sequence-resolution"
                    and reference.get("interaction_id") == "exact_vector_source"]
    if len(declarations) != 1:
        raise ValueError("declared_vector_source_interaction_missing_or_ambiguous")
    binding = {"schema_version": "skill_interaction_binding.v1", **declarations[0]}
    artifact = context.get("declared_vector_upload")
    data = {"input_contract": binding, "input_contract_id": binding["contract_id"], "decision_owner": "user",
            "requested_vector": context.get("vector_name"),
            "existing_uploads": [artifact] if isinstance(artifact, dict) else []}
    review = _vector_input_required_review(current_todo=todo, data=data,
        missing_fields=["exact_vector_sequence_source"], status="requires_input")
    if review is None or review.get("_internal_repair_required"):
        raise ValueError("declared_vector_source_interaction_invalid")
    return PlanAndAct(
        thought_title="Confirm the declared vector source",
        thought_detail="Use the supplied vector reference and retain its required topology confirmation. Do not substitute a catalog vector.",
        action_type="tool_call", tool_calls=[ToolCallRequest(tool_name="request_expert_review",tool_input=review)],
    )
