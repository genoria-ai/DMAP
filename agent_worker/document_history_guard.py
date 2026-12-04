"""Validate protected checkpoint contents before allowing tool messages to reach a model."""
import json
import re

from langchain_core.messages import HumanMessage, ToolMessage
from contracts.input_inventory import InputInventory
from agent_worker.document_inventory_projection import (
    PROFILE, RECORD_FORMAT, METRIC_FORMAT, _public_field, _public_metric, _reported_endpoint, _safe_text,
    context_assignments, valid_document_files,
)
from agent_worker.input_inventory_parser import _fact_prefix
from agent_worker.uploaded_input_facts import digest, executor_projection, facts_page
from agent_worker.uploaded_input_semantics import load_uploaded_input_semantic_contract, semantic_contract_ref


def _inventory(payload, state, todo_id):
    raw=payload["inventory"]
    if digest(json.dumps(raw,ensure_ascii=False,indent=2).encode())!=payload["inventory_sha256"]:
        raise ValueError("different inventory bytes")
    if set(payload)-{"status","inventory","inventory_sha256","inventory_path","inventory_storage_key",
                     "semantic_contract","errors","retryable","fallback_allowed"}:
        raise ValueError("unexpected producer output")
    inv=InputInventory.model_validate(raw)
    if (not re.fullmatch(r"input_inventory_[0-9a-f]{32}",inv.inventory_id)
        or inv.metadata.get("document_comparison_profile")!=PROFILE or set(inv.metadata)!={"document_comparison_profile","inspection_scope"}
        or inv.notes or inv.warnings or inv.target_sets or inv.oligo_sets or inv.oligo_validation_reports or payload.get("errors")
        or inv.schema_version!="input_inventory.v2" or set(inv.metadata["inspection_scope"])!={"todo_id","run_id","user_id","session_id"}
        or inv.metadata["inspection_scope"]["todo_id"]!=todo_id or payload.get("semantic_contract")!=load_uploaded_input_semantic_contract()
        or inv.producer.contract_ref.model_dump()!=semantic_contract_ref()
        or inv.producer.skill_name!="uploaded-input-inspection"
        or inv.producer.producer_id not in {"agent_worker.input_inventory_parser.structural.v1","uploaded-input-inspection.semantic-materializer.v1"}):
        raise ValueError("unexpected inventory metadata")
    todo=next(t for t in state.get("todos") or [] if t.get("id")==todo_id)
    marker=todo["context"]["source_bound_document_inspection"]
    if (marker["goal_sha256"]!=digest(state["goal"].encode()) or
        any(inv.metadata["inspection_scope"][k]!=marker[k] for k in ("user_id","session_id","run_id"))):
        raise ValueError("foreign producer scope")
    scope=inv.metadata["inspection_scope"]
    path=payload["inventory_path"]
    if (not isinstance(path,str) or not (path=="input_inventory.json" or re.fullmatch(r"generated/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.json",path))
        or ".." in path.split("/") or payload.get("inventory_storage_key") not in {path,scope["user_id"]+"/"+scope["session_id"]+"/"+path}
        or str(inv.user_id)!=scope["user_id"] or str(inv.session_id)!=scope["session_id"]):
        raise ValueError("foreign producer artifact")
    if marker["source_sha256"]!={f.source_key:f.metadata["source_file_sha256"] for f in inv.uploaded_files}:
        raise ValueError("foreign upload")
    if not valid_document_files(inv.uploaded_files):
        raise ValueError("unexpected sources")
    metric_allowed = _public_metric if len(inv.uploaded_files) == 3 else _reported_endpoint
    for f in inv.uploaded_files:
        facts=f.structural_facts
        if (not facts or f.errors or f.warnings or facts.columns or f.sheet_names or f.detected_columns
            or not re.fullmatch(r"file_class_[0-9a-f]{32}",f.classification_id)
            or facts.file_fact_id!=_fact_prefix(f.source_key) or facts.parser_id!="agent_worker.input_inventory_parser.structural.v1"
            or f.parser!=facts.parser_id or facts.encoding not in {"utf-8","utf-8-sig","latin-1","gb18030","utf-8-replace",None}
            or f.content_type!=("application/json" if f.file_kind.value=="json" else "text/plain")
            or f.file_name!=f.source_key.rsplit("/",1)[-1] or f.record_count!=len(facts.records)
            or f.metadata!={"source_key":f.source_key,"source_file_sha256":marker["source_sha256"][f.source_key],"source_size_bytes":f.size_bytes}):
            raise ValueError("unexpected file facts")
        if facts.observed_format!=(RECORD_FORMAT if f.file_kind.value=="fasta" else METRIC_FORMAT):
            raise ValueError("raw record format")
        for idx,row in enumerate(facts.records,1):
            if row.source_sheet is not None or row.source_row is not None or row.record_index!=idx or row.record_fact_id!=f"{facts.file_fact_id}.record.{idx}":
                raise ValueError("unexpected record metadata")
            fields={field.column_name:field.value for field in row.fields}
            if len(fields)!=len(row.fields):
                raise ValueError("ambiguous fields")
            for i,field in enumerate(row.fields):
                if field!=_public_field(row,i,field.column_name,field.value):
                    raise ValueError("non-public content")
            if f.file_kind.value=="fasta":
                needed={"record_id","content_length","content_sha256"}
                permitted = (needed, needed | {"common_prefix_length"}) if len(inv.uploaded_files) == 3 else (needed,)
                if (set(fields) not in permitted
                    or (row.label or "")!=fields["record_id"] or not _safe_text(fields["record_id"],set())
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}",fields["content_sha256"])
                    or any(not re.fullmatch(r"(?:0|[1-9][0-9]{0,9})",fields[k]) for k in ("content_length","common_prefix_length") if k in fields)):
                    raise ValueError("invalid record fingerprint")
            elif row.label is not None or not all(metric_allowed(field,set()) for field in row.fields):
                raise ValueError("nonpublic metric")
    if inv.semantic_assignments is not None and context_assignments(inv,inv.semantic_assignments).model_dump()!=inv.semantic_assignments.model_dump():
        raise ValueError("unexpected classification")
    return inv


def unsafe_protected_history(state):
    snapshots={}
    evidence_by_call={}
    active_messages=state.get("messages") or []
    goal=state.get("goal")
    for index in reversed(range(len(active_messages))):
        if isinstance(active_messages[index],HumanMessage) and active_messages[index].content==goal:
            active_messages=active_messages[index:]
            break
    try:
        for step in state.get("steps") or []:
            todo_id=step.get("todo_id")
            for run in step.get("tool_runs") or []:
                name,raw=run.get("name"),run.get("output")
                if raw in (None,""):
                    continue
                if name=="read_skill_file" and (run.get("input") or {}).get("skill_name")=="uploaded-input-inspection":
                    if run.get("id") and isinstance(raw,str):
                        evidence_by_call[run["id"]]=raw
                    continue
                payload=json.loads(raw) if isinstance(raw,str) else raw
                if name not in {"inspect_uploaded_inputs","read_uploaded_input_facts"}:
                    if payload=={"status":"blocked","error":"document_comparison_requires_approved_inspection"}:
                        if run.get("id"):
                            evidence_by_call[run["id"]]=raw
                        continue
                    return True
                if payload.get("status") not in {"ok","requires_semantic_classification"}:
                    if set(payload)-{"status","error_code","retryable","fallback_allowed"}:
                        return True
                elif name=="inspect_uploaded_inputs":
                    inv=_inventory(payload,state,todo_id)
                    snapshots[todo_id,payload["inventory_path"],payload["inventory_sha256"]]=inv
                else:
                    args=run["input"]
                    path,sha=args["inventory_path"],args["expected_inventory_sha256"]
                    inv=snapshots[todo_id,path,sha]
                    if payload!=facts_page(inv,path=path,checksum=sha,binding=inv.metadata["inspection_scope"],
                            source_key=args.get("source_key") or "",cursor=args.get("cursor")):
                        return True
                if run.get("id"):
                    evidence_by_call[run["id"]]=executor_projection(payload)
        for msg in active_messages:
            if isinstance(msg,ToolMessage):
                if evidence_by_call.get(msg.tool_call_id)!=msg.content:
                    return True
            elif isinstance(msg,HumanMessage) and msg.additional_kwargs.get("flattened_tool_result"):
                body=msg.content.partition("\n")[2] if isinstance(msg.content,str) else None
                if evidence_by_call.get(msg.additional_kwargs.get("tool_call_id"))!=body:
                    return True
    except (ValueError,TypeError,AttributeError,KeyError,IndexError,StopIteration,RecursionError):
        return True
    return False
