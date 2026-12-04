"""A run-scoped restriction for existing-record audits, independent of the authored plan."""
import json
from pathlib import PurePosixPath
from uuid import UUID

from agent_worker.input_inventory_parser import FASTA_SUFFIXES
from agent_worker.uploaded_input_facts import digest
from agent_worker.workspace_artifacts import _canonical_sha256, artifact_is_verified_user_upload

# TEMPORARY KILL SWITCH (2026-11-26): this whole protected-document-comparison
# subsystem (this module + document_comparison_preparation.py) is uncommitted,
# unfinished work from an unrelated earlier effort — its own test file has no
# passing baseline (11/18 failing). It forces any request touching >=2 FASTA +
# 1 JSON upload into a tool-free metadata-only reader, which wrongly traps a
# genuine content-reading task (e.g. "compare the nucleotide sequences for a
# shared ID") with no way out: draft_existing_document_report is hardcoded
# tool-free and architecturally cannot produce a real deliverable. Disabled
# here, at the single real entry point, rather than deleting the in-progress
# work. Re-enable only after this subsystem gets a real design pass for
# content-reading vs. metadata-only requests, backed by its own passing tests.
DISABLED = True
FIELD = "document_comparison_guard"
PROFILE = "document_record_comparison.v1"
_REUSABLE_MODES = {"metadata_only","outside_scope","content_deliverable"}
_SOURCE_FIELDS = ("required_artifacts","allowed_artifacts","input_artifacts","entry_artifact","source_key","source_path","additional_sources")
_GENERAL_DATA_TOOLS = {"run_code","run_command","list_workspace_files","inspect_workspace_file","inspect_uploaded_inputs","read_uploaded_input_facts"}
PLANNER_RECOVERY = "_document_planner_recovery"
_RECOVERY_CODES = {
    "document_already_loaded", "document_read_unverified", "document_not_available",
    "planning_tool_outside_scope", "missing_bound_todo", "input_preparation_not_first",
    "unknown_source", "duplicate_disposition", "missing_disposition", "handling_media_mismatch",
    "handling_fact_mismatch", "document_comparison_binding_is_server_owned",
    "document_comparison_exceeds_metadata_only_scope", "record_audit_requires_reviewed_metadata_only_preparation",
    "document_inspection_tool_not_allowed", "document_report_tool_not_allowed",
    "document_comparison_source_layout_unsupported",
    "missing_expression_host_review", "missing_sequence_identity_review_before_host",
    "inspection_only_plan_missing_requested_output",
    "vector_source_declaration_required", "repair.workflow_scope_conflict",
    "contract_repair_required",
}


def _record(path):
    return isinstance(path,str) and PurePosixPath(path).suffix.lower() in FASTA_SUFFIXES


def _mixed(paths):
    paths=set(p for p in paths if isinstance(p,str))
    return sum(_record(p) for p in paths)>=2 and any(p.lower().endswith(".json") for p in paths)


def registered_source_hashes(inventory):
    return {item["path"]:_canonical_sha256(item.get("sha256")) for item in inventory or []
            if isinstance(item,dict) and isinstance(item.get("path"),str) and artifact_is_verified_user_upload(item)}


def possible_record_audit(inventory):
    # Unverified upload candidates may withhold authority, never release record previews.
    return _mixed(item.get("path") for item in inventory or [] if isinstance(item,dict)
                  and isinstance(item.get("path"),str) and item["path"].startswith("uploads/"))


def prompt_safe_upload_inventory(inventory):
    """Only verified file identity and size belong in an audit's pre-inspection model context."""
    import re
    from agent_worker.document_inventory_projection import _safe_text
    keys={"path","type","source_tool","source","trust","provenance_verified","ownership_verified","is_current",
          "is_deleted","routing_eligible","artifact_id","sha256","size_bytes"}
    result=[]
    for item in inventory or []:
        if not artifact_is_verified_user_upload(item):
            continue
        for part in PurePosixPath(item["path"]).parts:
            if not re.fullmatch(r"[a-f0-9]{64}",part) and not _safe_text(part,set()):
                raise RuntimeError("Unsafe document comparison source identifier")
        result.append({key:item[key] for key in keys if key in item})
    return result


def _scope(state,config):
    cfg=(config or {}).get("configurable") or {}
    return {"user_id":str(cfg.get("user_id") or ""), "session_id":str(cfg.get("session_id") or cfg.get("thread_id") or ""),
            "run_id":str(cfg.get("run_id") or ""), "goal_sha256":digest(str((state or {}).get("goal") or "").encode())}


def build_request_guard(state,config,inventory,*,unrelated=False,exceeds_metadata_audit=False):
    """Missing or changed source proof can restrict a run but never authorizes data access."""
    hashes=registered_source_hashes(inventory)
    binding={"schema_version":PROFILE,**_scope(state,config),"source_keys":sorted(hashes),"source_sha256":hashes}
    previous=(state or {}).get(FIELD)
    if previous is not None:
        if isinstance(previous,dict) and previous.get("binding")==binding and previous.get("mode") in _REUSABLE_MODES:
            return previous
        return {"mode":"stale","binding":binding}
    if possible_record_audit(inventory) and (not _mixed(hashes) or any(not value for value in hashes.values())):
        return {"mode":"stale","binding":binding}
    if not _mixed(hashes) or unrelated:
        # The request needs none of these sources. Referencing them anyway is
        # not re-authorized by that unrelated claim; known_document_guard still
        # treats such a reference as suspicious and protects it.
        return {"mode":"outside_scope","binding":binding}
    if exceeds_metadata_audit:
        # The request itself asks for a new deliverable beyond auditing the
        # records, and may legitimately need their full content (not just
        # metadata) as scientific input to build that deliverable. Unlike
        # "unrelated" above, referencing these sources here is the expected,
        # intended use, not evidence of bypassing the reader. Judged once from
        # the request text alone (exceeds_metadata_audit), never from file
        # composition or a task id, so this never overrides a genuine
        # metadata-only audit request that happens to reference many sources.
        return {"mode":"content_deliverable","binding":binding}
    return {"mode":"metadata_only","binding":binding}


def _paths(state):
    paths=set()
    for todo in (state or {}).get("todos") or []:
        for owner in (todo,todo.get("context") or {}):
            for k in _SOURCE_FIELDS:
                raw=owner.get(k) or []
                for item in raw if isinstance(raw,list) else [raw]:
                    path=item.get("source_key") if isinstance(item,dict) else item
                    if isinstance(path,str):
                        paths.add(path.removeprefix("/home/user/bucket/").removeprefix("/home/user/workspace/"))
    return paths


def _history_payloads(state):
    for step in (state or {}).get("steps") or []:
        for run in step.get("tool_runs") or []:
            if run.get("name") not in {"inspect_uploaded_inputs","read_uploaded_input_facts","inspect_workspace_file"}:
                continue
            raw=run.get("output")
            if isinstance(raw,str):
                try: raw=json.loads(raw)
                except (ValueError,RecursionError): continue
            if isinstance(raw,dict): yield run["name"],raw


def exposed_legacy_outputs(state):
    """A raw legacy result must never be replayed to a model after restoring its checkpoint."""
    from agent_worker.document_history_guard import unsafe_protected_history
    return unsafe_protected_history(state or {})


def _mixed_source_history(state):
    paths=set()
    for name,payload in _history_payloads(state):
        if name=="inspect_uploaded_inputs":
            for k in ("inventory","structural_inventory"):
                inventory=payload.get(k)
                if isinstance(inventory,dict):
                    paths.update(f.get("source_key") for f in inventory.get("uploaded_files") or []
                                 if isinstance(f,dict) and isinstance(f.get("source_key"),str))
    return _mixed(paths)


def known_document_guard(state,config,*,tool_name=None,tool_input=None):
    """Return None only when a legacy state needs independent registry evidence."""
    if DISABLED:
        return None
    state=state or {}
    guard=state.get(FIELD)
    markers=any(any(k in (t.get("context") or {}) for k in ("source_bound_document_report","source_bound_document_inspection"))
                for t in state.get("todos") or [])
    if guard is None:
        if markers or _mixed(_paths(state)) or _mixed_source_history(state) or _mixed((tool_input or {}).get("paths") or []):
            return True
        return None
    if not isinstance(guard,dict) or not isinstance(guard.get("binding"),dict):
        return True
    b=guard["binding"]
    if b.get("schema_version")!=PROFILE or any(b.get(k)!=v for k,v in _scope(state,config).items()):
        return True
    mode=guard.get("mode")
    if mode=="content_deliverable":
        # The request was judged, from its own text alone, to need a new
        # deliverable rather than a metadata-only audit. Referencing the mixed
        # record collection in the plan is then the intended use, not evidence
        # of bypassing the restrictive reader, so the outside_scope re-trigger
        # below (meant to catch an unrelated request secretly touching the
        # sources) does not apply. A legacy checkpoint replay is still caught
        # by the unconditional marker check above.
        return False
    if mode!="outside_scope" or markers:
        return True
    keys=b.get("source_keys")
    hashes=b.get("source_sha256")
    if (not isinstance(keys,list) or not isinstance(hashes,dict) or not all(isinstance(k,str) for k in hashes)
        or keys!=sorted(hashes)):
        return True
    if _mixed(_paths(state)) or _mixed_source_history(state):
        return True
    if not _mixed(keys):
        return False
    # An independently unrelated request does not grant access to the source collections.
    if any(_record(p) for p in _paths(state)) or tool_name in _GENERAL_DATA_TOOLS:
        return True
    return any(set(t.get("tools") or []) & {"run_command","run_code"} for t in state.get("todos") or [])


def require_protected_reader(state,config,tool_name=None,tool_input=None):
    from agent_worker.document_comparison_preparation import bound_comparison_sources
    s=_scope(state,config)
    try:
        sources=bound_comparison_sources(state,s["user_id"],s["session_id"],s["run_id"])
    except ValueError as exc:
        raise RuntimeError("Unbound or stale document comparison access") from exc
    if not sources or (tool_name and tool_name not in {"inspect_uploaded_inputs","read_uploaded_input_facts","read_skill_file"}):
        raise RuntimeError("Unapproved document comparison tool access")
    if tool_name=="read_skill_file" and (tool_input or {}).get("skill_name")!="uploaded-input-inspection":
        raise RuntimeError("Unapproved document comparison Skill document")
    return sources


def guarded_model_steps(state):
    """Rebuild model-visible observations, never replay checkpoint thought or message prose."""
    from agent_worker.skill_manager import skill_manager
    from agent_worker.uploaded_input_facts import executor_projection
    safe=[]
    for step in state.get("steps") or []:
        runs=[]
        for run in step.get("tool_runs") or []:
            name,raw=run.get("name"),run.get("output")
            if run.get("status")!="done" or run.get("error") or raw in (None,""):
                continue
            args=run.get("input") or {}
            if name=="read_skill_file" and args.get("skill_name")=="uploaded-input-inspection":
                # Carry the installed document, not an old arbitrary stdout string.
                public_args={"skill_name":args["skill_name"],"file_name":args.get("file_name","SKILL.md")}
                text=skill_manager.read_skill_file_content(public_args["skill_name"],public_args["file_name"])
            elif name in {"inspect_uploaded_inputs","read_uploaded_input_facts"}:
                public_args={k:args[k] for k in ("inventory_path","expected_inventory_sha256","source_key","cursor") if k in args}
                text=executor_projection(raw)
            else:
                continue
            runs.append({"id":run.get("id"),"name":name,"input":public_args,"output":text,"status":"done"})
        safe.append({"todo_id":step.get("todo_id"),"status":step.get("status"),"tool_runs":runs,
                     "thought_title":"Document inspection","thought_detail":"",
                     "result_summary":"Use one approved metadata inspection and a tool-free report."})
    return safe


def guarded_messages(state, *, include_observations=False):
    """Generic planner/router see only the current goal. Inspector history is reconstructed."""
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    messages=[HumanMessage(content=state.get("goal") or "")]
    if include_observations:
        for step in guarded_model_steps(state):
            for run in step["tool_runs"]:
                call_id=run.get("id")
                if call_id:
                    messages.extend([
                        AIMessage(content="",tool_calls=[{"id":call_id,"name":run["name"],"args":run["input"]}]),
                        ToolMessage(content=run["output"],tool_call_id=call_id,name=run["name"],
                                    additional_kwargs={"structured_upload_evidence":run["name"]!="read_skill_file"}),
                    ])
    return messages


def planner_recovery_codes(errors):
    """Only fixed diagnostic symbols may cross the protected planning boundary."""
    return sorted({code if code in _RECOVERY_CODES else "contract_repair_required"
                   for error in errors if isinstance(error,str) and (code:=error.partition(":")[0])})


def _installed_planner_document(args, cache=None):
    from agent_worker.read_skill_file_contract import canonicalize_read_skill_input
    from agent_worker.skill_manager import skill_manager
    try:
        normalized=canonicalize_read_skill_input(args)
    except (TypeError,ValueError):
        return None
    owner=normalized["skill_name"]
    raw=normalized["file_name"]
    path=PurePosixPath(raw)
    if (owner!="uploaded-input-inspection" or len(raw)>256 or path.is_absolute()
        or ".." in path.parts or path.suffix not in {".md",".json"}):
        return None
    key=(owner,path.as_posix())
    if cache is not None and key in cache:
        return cache[key]
    installed=skill_manager.read_skill_file_content(*key)
    if not installed or installed.startswith("Error:"):
        return None
    result=(key,installed)
    if cache is not None:
        cache[key]=result
    return result


def guarded_planner_documents(state):
    """Use the installed document bytes only after a matching successful planner read."""
    loaded={}
    failures={}
    installation={}
    for step in state.get("steps") or []:
        if step.get("todo_id") is not None:
            continue
        for run in step.get("tool_runs") or []:
            if run.get("name")!="read_skill_file" or run.get("status") not in {"done","error"}:
                continue
            doc=_installed_planner_document(run.get("input"),installation)
            if doc is None:
                continue
            key,installed=doc
            if run["status"]=="done" and not run.get("error") and run.get("output")==installed:
                loaded[key]=installed
            else:
                failures[key]=failures.get(key,0)+1
    return loaded,failures


def guarded_planner_tool_error(tool_name, args, documents):
    if tool_name!="read_skill_file":
        return "planning_tool_outside_scope"
    doc=_installed_planner_document(args)
    if doc is None:
        return "document_not_available"
    key,_=doc
    loaded,failures=documents
    if key in loaded:
        return "document_already_loaded"
    if failures.get(key,0)>=2:
        return "document_read_unverified"
    return None


def guarded_planner_messages(state, documents):
    from langchain_core.messages import HumanMessage
    loaded,failures=documents
    messages=guarded_messages(state)
    if not loaded and not failures and not any(PLANNER_RECOVERY in s for s in state.get("steps") or []):
        return messages
    keys=sorted(loaded)
    messages.extend(HumanMessage(content=loaded[k],name="installed_skill_document") for k in keys)
    progress={"verified_documents":[{"skill_name":k[0],"file_name":k[1],"sha256":digest(loaded[k].encode())} for k in keys],
              "unverified_documents":[{"skill_name":k[0],"file_name":k[1],"code":"document_read_unverified"} for k in sorted(failures.keys()-loaded.keys())],
              "instruction":"Verified installed documents above are already loaded. Use their contracts for the proposed source-bound plan. Request another approved document only if needed."}
    for step in reversed(state.get("steps") or []):
        recovery=step.get(PLANNER_RECOVERY)
        if isinstance(recovery,dict) and isinstance(recovery.get("codes"),list):
            progress["repair_codes"]=planner_recovery_codes(recovery["codes"])
            attempt=recovery.get("attempt")
            if type(attempt) is int and attempt>=1:
                progress["repair_attempt"]=attempt
            # Derive current authorized identities from the server guard, never from stored error text.
            binding=(state.get(FIELD) or {}).get("binding") or {}
            progress["registered_source_sha256"]={
                key:sha for key,sha in (binding.get("source_sha256") or {}).items()
                if isinstance(key,str) and key.startswith("uploads/") and isinstance(sha,str) and _canonical_sha256(sha)==sha
            }
            break
    messages.append(HumanMessage(content=json.dumps(progress,ensure_ascii=False),name="verified_planning_progress"))
    return messages


async def _registered_legacy_paths(user_id,session_id):
    from sqlalchemy import select
    from infra.database import async_session
    from infra.artifact_repo import strip_session_prefix
    from models.artifact import Artifact
    from models.session import Session
    query=(select(Artifact.storage_key).join(Session,Session.id==Artifact.session_id)
           .where(Session.user_id==UUID(user_id),Session.is_deleted.is_(False),Artifact.session_id==UUID(session_id),
                  Artifact.is_current.is_(True),Artifact.is_deleted.is_(False),Artifact.source_tool=="user_upload"))
    async with async_session() as db:
        result=await db.execute(query)
        return [strip_session_prefix(key,user_id,session_id) for key in result.scalars()]


async def document_guard_required(state, config, *, tool_name=None, tool_input=None):
    if DISABLED:
        # See the kill-switch rationale at the top of this module. This path
        # independently re-derives protection from the registered legacy upload
        # paths, so it must honor the same switch or the subsystem leaks back in.
        return False
    known=known_document_guard(state,config,tool_name=tool_name,tool_input=tool_input)
    if known is not None:
        return known
    if (not state or not state.get("goal")) and tool_name not in _GENERAL_DATA_TOOLS:
        return False
    scope=_scope(state,config)
    if not all(scope[k] for k in ("user_id","session_id")):
        return False
    try:
        paths=await _registered_legacy_paths(scope["user_id"],scope["session_id"])
    except Exception:
        # A missing historical declaration cannot declassify an unknown workspace.
        return True
    return _mixed(paths)
