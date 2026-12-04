"""Keep the document drafts actually consumed by a run across executor turns."""
from langchain_core.messages import AIMessage, ToolMessage

from agent_worker.document_audit_report import (
    collect_document_audit_evidence, document_audit_drafts, document_audit_plan, safe_document_audit_draft,
)
from agent_worker.uploaded_input_facts import digest


def _scope(config):
    cfg = config.get("configurable") or {}
    return {key: str(cfg.get(key) or "") for key in ("user_id", "session_id", "run_id")}


def _previous(state, scope):
    saved = state.get("observed_document_drafts") or {}
    return saved.get("messages", []) if saved.get("scope") == scope and all(scope.values()) else []


def _approved_message_ids(state, scope):
    """A protected draft originates at a completed worker step in this request."""
    from agent_worker.document_comparison_preparation import INSPECTION, REPORT
    marked = []
    for todo in state.get("todos") or []:
        context = todo.get("context") or {}
        for field in (INSPECTION, REPORT):
            if field in context:
                marked.append((todo, context[field]))
    if not marked:
        guard = state.get("document_comparison_guard")
        if guard is None or isinstance(guard, dict) and guard.get("mode") == "outside_scope":
            return None
        return set()
    goal_hash = digest(str(state.get("goal") or "").encode())
    owners = {todo["id"] for todo, marker in marked if todo.get("status") == "done" and isinstance(marker, dict)
              and marker.get("goal_sha256") == goal_hash and all(scope.values())
              and all(marker.get(k) == value for k, value in scope.items())}
    return {step["document_draft_message_id"] for step in state.get("steps") or []
            if step.get("todo_id") in owners and step.get("status") == "done"
            and isinstance(step.get("document_draft_message_id"), str) and step["document_draft_message_id"]}


def capture_consumed_drafts(state, config, conversation):
    """Record eligible messages only when their exact bytes reached the executor input."""
    if not document_audit_plan(state):
        return None
    candidates = document_audit_drafts(state)
    if not candidates or collect_document_audit_evidence(state, config, require_terminal=False) is None:
        return None
    scope = _scope(config)
    approved = _approved_message_ids(state, scope)
    prior = _previous(state, scope)
    seen = {(item["role"], item["sha256"]) for item in prior}
    consumed = {(msg.type, msg.id if approved is not None else None, msg.content)
                for msg in conversation if isinstance(msg.content, str)}
    added = []
    for msg in candidates:
        if approved is not None and (not isinstance(msg, AIMessage) or msg.id not in approved):
            continue
        checksum = digest(msg.content.encode())
        if (msg.type, msg.id if approved is not None else None, msg.content) not in consumed or (msg.type, checksum) in seen:
            continue
        item = {"role": msg.type, "content": msg.content, "sha256": checksum, "name": msg.name, "message_id": msg.id}
        if isinstance(msg, ToolMessage):
            item["tool_call_id"] = msg.tool_call_id
        seen.add((msg.type, checksum))
        added.append(item)
    if not added:
        return None
    entries = [*prior, *added]
    if len(entries) > 32 or sum(len(item["content"]) for item in entries) > 100_000:
        raise ValueError("The observed document drafts exceed the report review budget.")
    return {"scope": scope, "messages": entries}


def report_drafts(state, config):
    drafts = []
    seen = set()
    scope = _scope(config)
    approved = _approved_message_ids(state, scope)
    for item in _previous(state, scope):
        if approved is not None and (item.get("role") != "ai" or item.get("message_id") not in approved):
            continue
        body = item["content"]
        if digest(body.encode()) != item["sha256"]:
            raise ValueError("Invalid checksum on a consumed document draft.")
        if item["role"] == "ai":
            msg = AIMessage(content=body, name=item.get("name"), id=item.get("message_id"))
        elif item["role"] == "tool":
            msg = ToolMessage(content=body, name=item.get("name"), tool_call_id=item["tool_call_id"])
        else:
            raise ValueError("Invalid role on a consumed document draft.")
        if not safe_document_audit_draft(msg):
            raise ValueError("Invalid content in the retained document draft.")
        seen.add((msg.type, body))
        drafts.append(msg)
    for msg in document_audit_drafts(state):
        if approved is not None and (not isinstance(msg, AIMessage) or msg.id not in approved):
            continue
        key = (msg.type, msg.content)
        if key not in seen:
            seen.add(key)
            drafts.append(msg)
    return drafts
