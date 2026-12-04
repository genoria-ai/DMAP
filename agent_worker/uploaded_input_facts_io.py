"""Ownership-checked storage adapter for the upload evidence protocol."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import re
from typing import Any, Mapping

from contracts.input_inventory import InputInventory, UploadedFileKind
from agent_worker.document_comparison_preparation import bound_comparison_sources
from agent_worker.document_inventory_projection import PROFILE, RECORD_FORMAT, METRIC_FORMAT
from agent_worker.readonly_json_inspection import InspectionBindingError, approved_json_sources, reviewed_json_sources
from agent_worker.structured_json import load_json_strict
from agent_worker.tool_policy import allowed_tool_names_for_todo
from agent_worker.uploaded_input_facts import (
    UploadedFactsError, digest, facts_page, json_text, next_single_source_cursor, require_complete_reads,
    scope_binding, structural_receipt, next_required_document_page,
)

MAX_SNAPSHOT_BYTES = 128 * 1024 * 1024


async def validated_structural_snapshot(
    *, path: str, checksum: str | None, user_id: str, session_id: str,
    run_id: str, state: Mapping[str, Any] | None,
    require_reads: bool = False, expected_sources: set[str] | None = None,
) -> InputInventory:
    from agent_worker.nodes.tools import _safe_input_inventory_relative_key, _session_storage_key, _verified_upload_relative_key
    from agent_worker.workspace_artifacts import _canonical_sha256, load_current_user_upload_provenance, verify_persisted_user_upload_bytes
    from infra.config import settings
    from infra.r2_client import get_r2_client

    todo_id = str((state or {}).get("current_todo") or "")
    if not all((user_id, session_id, run_id, todo_id)) or not isinstance(state, Mapping):
        raise UploadedFactsError("current_inspection_scope_required")
    try:
        from agent_worker.document_request_guard import document_guard_required, exposed_legacy_outputs, require_protected_reader
        cfg={"configurable":{"session_id":session_id,"user_id":user_id,"run_id":run_id}}
        if await document_guard_required(state,cfg,tool_name="read_uploaded_input_facts"):
            if exposed_legacy_outputs(state):
                raise ValueError("unsafe_legacy_record_history")
            require_protected_reader(state,cfg,"read_uploaded_input_facts")
        comparison = bound_comparison_sources(state, user_id, session_id, run_id)
    except (ValueError,RuntimeError) as exc:
        raise UploadedFactsError("document_comparison_binding_mismatch") from exc
    current = next((todo for todo in state.get("todos") or [] if todo.get("id") == todo_id), {})
    if (current.get("todo_type") or (current.get("context") or {}).get("todo_type")) != "upload_inspection":
        raise UploadedFactsError("facts_read_outside_inspection_todo")
    safe_path = _safe_input_inventory_relative_key(path)
    if safe_path is None or safe_path != path:
        raise UploadedFactsError("unsafe_inventory_path")
    binding = scope_binding(user_id, session_id, run_id, todo_id)
    receipt = structural_receipt(state, path=path, binding=binding)
    expected_sha = receipt.get("inventory_sha256")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", str(expected_sha or "")):
        raise UploadedFactsError("inspection_snapshot_hash_missing")
    if checksum is not None and checksum != expected_sha:
        raise UploadedFactsError("inspection_snapshot_hash_mismatch")

    def read_snapshot() -> bytes:
        response = get_r2_client().get_object(
            Bucket=settings.R2_GLOBAL_BUCKET,
            Key=_session_storage_key(path, user_id=user_id, session_id=session_id),
        )
        body = response["Body"]
        try:
            return body.read(MAX_SNAPSHOT_BYTES + 1)
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()

    try:
        data = await asyncio.to_thread(read_snapshot)
    except Exception as exc:
        raise UploadedFactsError("inspection_snapshot_unreadable") from exc
    if len(data) > MAX_SNAPSHOT_BYTES:
        raise UploadedFactsError("inspection_snapshot_exceeds_read_limit")
    if digest(data) != expected_sha:
        raise UploadedFactsError("inspection_snapshot_bytes_changed")
    try:
        inventory = InputInventory.model_validate(load_json_strict(data.decode("utf-8")))
    except (ValueError, TypeError) as exc:
        raise UploadedFactsError("invalid_structural_inventory") from exc
    if (
        inventory.semantic_status != "requires_semantic_classification"
        or inventory.metadata.get("inspection_scope") != binding
        or str(inventory.user_id) != user_id or str(inventory.session_id) != session_id
    ):
        raise UploadedFactsError("foreign_or_consumed_inspection_snapshot")
    sources = [file.source_key for file in inventory.uploaded_files]
    if comparison is not None or inventory.metadata.get("document_comparison_profile"):
        if (comparison is None or inventory.metadata.get("document_comparison_profile") != PROFILE
                or {f.source_key:f.metadata.get("source_file_sha256") for f in inventory.uploaded_files} != comparison
                or any(not f.structural_facts or f.structural_facts.observed_format != (
                    METRIC_FORMAT if f.file_kind == UploadedFileKind.JSON else RECORD_FORMAT
                ) for f in inventory.uploaded_files)):
            raise UploadedFactsError("document_comparison_snapshot_mismatch")
    if len(set(sources)) != len(sources) or any(
        _verified_upload_relative_key(source, user_id=user_id, session_id=session_id) != source
        for source in sources
    ):
        raise UploadedFactsError("unsafe_or_duplicate_fact_sources")
    if expected_sources is not None and set(sources) != expected_sources:
        raise UploadedFactsError("inspection_snapshot_sources_changed")
    keys = [_session_storage_key(source, user_id=user_id, session_id=session_id) for source in sources]
    provenance = await load_current_user_upload_provenance(user_id, session_id, keys)
    for file, key in zip(inventory.uploaded_files, keys, strict=True):
        current_source = provenance.get(key) or {}
        row = current_source.get("artifact")
        sha = _canonical_sha256(getattr(row, "checksum", None))
        if (
            current_source.get("status") != "trusted"
            or sha is None or file.metadata.get("source_file_sha256") != sha
            or file.size_bytes != getattr(row, "size_bytes", None)
            or not await asyncio.to_thread(
                verify_persisted_user_upload_bytes, key, relative_path=file.source_key,
                object_size_bytes=file.size_bytes, object_sha256=None, artifact_row=row,
            )
        ):
            raise UploadedFactsError("uploaded_source_changed_or_untrusted")
    if require_reads:
        require_complete_reads(state, inventory, path=path, checksum=expected_sha, binding=binding)
    return inventory


@dataclass(frozen=True)
class CompleteJsonFactPages:
    source_key: str
    file_fact_id: str
    inventory_path: str


async def single_json_fact_continuation(
    state: Mapping, config: Mapping, pending: Mapping, *, report_complete: bool = False,
) -> dict[str, str] | CompleteJsonFactPages | None:
    """Suggest one authorized metadata read without scheduling it or accepting a classification."""
    if len(pending) != 1:
        return None
    todo_id = state.get("current_todo")
    current = next((todo for todo in state.get("todos") or [] if todo.get("id") == todo_id), {})
    if current.get("status") != "running":
        return None
    cfg = config.get("configurable") or {}
    user_id, session_id, run_id = (cfg.get(key) for key in ("user_id", "session_id", "run_id"))
    if not all((user_id, session_id, run_id, todo_id)):
        return None
    path, receipt = next(iter(pending.items()))
    checksum = receipt.get("inventory_sha256")
    try:
        sources = approved_json_sources(state)
        if not sources or len(sources) != 1 or "read_uploaded_input_facts" not in allowed_tool_names_for_todo(current):
            return None
        inventory = await validated_structural_snapshot(
            path=path, checksum=checksum, user_id=str(user_id), session_id=str(session_id),
            run_id=str(run_id), state=state, expected_sources=set(sources),
        )
        if len(inventory.uploaded_files) != 1 or inventory.uploaded_files[0].file_kind != UploadedFileKind.JSON:
            return None
        binding = scope_binding(str(user_id), str(session_id), str(run_id), str(todo_id))
        cursor = next_single_source_cursor(
            state, inventory, source_key=sources[0], path=path, checksum=checksum,
            binding=binding,
        )
        if report_complete and not cursor:
            require_complete_reads(state, inventory, path=path, checksum=checksum, binding=binding)
            return CompleteJsonFactPages(sources[0], inventory.uploaded_files[0].structural_facts.file_fact_id, path)
    except Exception:
        # Revalidation is optional for the retry prompt. Its failure must never supply a cursor.
        return None
    if not cursor:
        return None
    return {"inventory_path": path, "expected_inventory_sha256": checksum, "source_key": sources[0], "cursor": cursor}


async def audit_document_read_guidance(state: Mapping, config: Mapping, pending: Mapping, *, group_json_pages: bool = False) -> dict | None:
    """Describe required metadata reads or public binding IDs without authoring any classification."""
    if len(pending) != 1:
        return None
    cfg = config.get("configurable") or {}
    ids = tuple(cfg.get(k) for k in ("user_id", "session_id", "run_id"))
    if not all(ids) or not state.get("current_todo"):
        return None
    user_id, session_id, run_id = map(str, ids)
    path, receipt = next(iter(pending.items()))
    checksum = receipt.get("inventory_sha256")
    try:
        current = next((t for t in state.get("todos") or [] if t.get("id") == state["current_todo"]), {})
        allowed = allowed_tool_names_for_todo(current) or set()
        if current.get("status") != "running" or not {"inspect_uploaded_inputs", "read_uploaded_input_facts"} <= allowed:
            return None
        sources = bound_comparison_sources(state, user_id, session_id, run_id)
        if not sources:
            reviewed_json = reviewed_json_sources(current, state.get("steps") or [])
            if reviewed_json and (len(reviewed_json) > 1 or not approved_json_sources(state)):
                sources = reviewed_json
        if not sources:
            # For an ordinary mixed-document audit, bind to the previously
            # approved inspection's inputs. Snapshot verification checks the
            # exact set, current bytes, owner and originating receipt below.
            declared = current.get("allowed_artifacts") or (current.get("context") or {}).get("allowed_artifacts")
            if not isinstance(declared, list):
                return None
            sources = [key for key in declared if isinstance(key, str) and key.startswith("uploads/")]
            json_count = sum(key.lower().endswith(".json") for key in sources)
            if not 0 < json_count < len(sources):
                return None
        inventory = await validated_structural_snapshot(
            path=path, checksum=checksum, user_id=user_id, session_id=session_id, run_id=run_id,
            state=state, expected_sources=set(sources),
        )
        binding = scope_binding(user_id, session_id, run_id, str(state["current_todo"]))
        next_page = next_required_document_page(state, inventory, path=path, checksum=checksum, binding=binding)
        if next_page is not None:
            guidance = {"next_read": next_page}
            if group_json_pages and all(f.file_kind == UploadedFileKind.JSON for f in inventory.uploaded_files):
                # Only prefetch from this source and immutable snapshot. All calls
                # still go through the ordinary dispatcher and return separate receipts.
                reads = [next_page]
                previous = {run.get("input", {}).get("cursor") for step in state.get("steps", [])
                            if step.get("todo_id") == state["current_todo"] for run in step.get("tool_runs", [])
                            if run.get("name") == "read_uploaded_input_facts" and run.get("status") == "done"
                            and (run.get("input") or {}).get("source_key") == next_page["source_key"]
                            and (run.get("input") or {}).get("expected_inventory_sha256") == checksum}
                while next_page["source_key"] and len(reads) < 4:
                    page = facts_page(inventory, path=path, checksum=checksum, binding=binding,
                                      source_key=next_page["source_key"], cursor=reads[-1].get("cursor"))
                    cursor = page["next_cursor"]
                    if not cursor or cursor in previous:
                        break
                    reads.append({**next_page, "cursor": cursor})
                guidance["document_read_batch"] = reads
            return guidance
        return {"inventory_path": path, "contract_ref": inventory.producer.contract_ref.model_dump(mode="json"),
                "file_fact_ids": {f.source_key: f.structural_facts.file_fact_id for f in inventory.uploaded_files},
                **({"file_context_only": True} if inventory.metadata.get("document_comparison_profile") == PROFILE else {})}
    except (ValueError, KeyError, TypeError, RuntimeError):
        return None


async def read_uploaded_facts(
    tool_input: Mapping[str, Any], *, user_id: str, session_id: str,
    run_id: str, state: Mapping[str, Any] | None,
) -> str:
    try:
        path = str(tool_input.get("inventory_path") or "")
        checksum = str(tool_input.get("expected_inventory_sha256") or "")
        sources = approved_json_sources(state)
        inventory = await validated_structural_snapshot(
            path=path, checksum=checksum, user_id=user_id,
            session_id=session_id, run_id=run_id, state=state,
            expected_sources=set(sources) if sources else None,
        )
        if sources is None and all(file.file_kind == UploadedFileKind.JSON for file in inventory.uploaded_files):
            # A compacted checkpoint can retain only the snapshot hash and scope.
            # The verified object still identifies a JSON-only read that needs a reviewed binding.
            approved_json_sources(state, requested_paths=[file.source_key for file in inventory.uploaded_files])
        page = facts_page(
            inventory, path=path, checksum=checksum,
            binding=scope_binding(user_id, session_id, run_id, str(state["current_todo"])),
            source_key=str(tool_input.get("source_key") or ""), cursor=tool_input.get("cursor"),
        )
        return json_text(page)
    except (UploadedFactsError, InspectionBindingError) as exc:
        return json_text({"status": "failed", "error_code": str(exc), "retryable": False, "fallback_allowed": False})
