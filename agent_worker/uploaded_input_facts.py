"""Bounded, role-free upload evidence pages and checkpoint-backed read receipts.

Cursors are positions, not authorization. The storage adapter verifies owner,
current bytes and the exact producer receipt on every read.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Mapping

from contracts.input_inventory import InputInventory

PAGE_CHARS = 3500
PAGE_SCHEMA = "uploaded_input_facts_page.v1"
JSON_RECORD_LAYOUT = "shared_json_record_id.v1"
SUMMARY_SCHEMA = "uploaded_input_inspection_summary.v1"


class UploadedFactsError(ValueError):
    pass


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def scope_binding(user_id: str, session_id: str, run_id: str, todo_id: str) -> dict[str, str]:
    return {"user_id": user_id, "session_id": session_id, "run_id": run_id, "todo_id": todo_id}


def _scope_id(binding: Mapping[str, str], path: str, checksum: str, source: str) -> str:
    return hashlib.sha256(json_text([binding, path, checksum, source]).encode()).hexdigest()


def _cursor(scope: str, kind: str, index: int, offset: int = 0) -> str:
    return f"{scope}:{kind}:{index}:{offset}"


def _position(cursor: str | None, scope: str) -> tuple[str, int, int]:
    if cursor is None:
        return "facts", 0, 0
    match = re.fullmatch(r"([a-f0-9]{64}):(facts|value):(0|[1-9][0-9]*):(0|[1-9][0-9]*)", cursor)
    if not match or match[1] != scope:
        raise UploadedFactsError("stale_or_foreign_facts_cursor")
    return match[2], int(match[3]), int(match[4])


def account_json_facts_page(attempt, page, previous, *, max_iterations):
    """Discount only fresh forward reads, up to one extra page per budgeted iteration."""
    args = attempt.get("tool_input")
    if not isinstance(page, dict) or not isinstance(args, dict):
        return
    source = args.get("source_key")
    if (not isinstance(source, str) or not source.lower().endswith(".json")
            or page.get("schema_version") != PAGE_SCHEMA or page.get("status") != "ok"
            or page.get("kind") != "facts" or page.get("source_key") != source
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", str(page.get("inventory_sha256")))
            or args.get("expected_inventory_sha256") != page.get("inventory_sha256")
            or args.get("inventory_path", "input_inventory.json") != page.get("inventory_path")):
        return
    scope = page.get("scope")
    start, end, total = (page.get(k) for k in ("start", "end", "total"))
    if (not isinstance(scope, str) or not re.fullmatch(r"[a-f0-9]{64}", scope)
            or not all(type(n) is int for n in (start, end, total)) or not 0 <= start < end <= total):
        return
    cursor = args.get("cursor")
    expected_next = _cursor(scope, "facts", end) if end < total else None
    if cursor != (_cursor(scope, "facts", start) if start else None) or page.get("next_cursor") != expected_next:
        return
    if expected_next:
        attempt["next_json_facts_cursor"] = expected_next
    if not cursor:
        return
    reads = [old for old in previous if isinstance(old, dict) and old.get("tool_name") == "read_uploaded_input_facts"]
    issued = any(old.get("next_json_facts_cursor") == cursor for old in reads)
    used = any(isinstance(old.get("tool_input"), dict) and old["tool_input"].get("cursor") == cursor for old in reads)
    discounted = sum(old.get("operation_kind") == "preparation" for old in reads)
    if issued and not used and discounted < max_iterations:
        attempt["operation_kind"] = "preparation"


def _facts(file: Any) -> list[tuple[dict[str, Any], str]]:
    facts = file.structural_facts
    if facts is None:
        raise UploadedFactsError("structural_facts_missing")
    rows: list[tuple[dict[str, Any], str]] = [({
        "fact_id": facts.file_fact_id, "kind": "file", "format": facts.observed_format,
        "record_count": file.record_count, "warnings": file.warnings, "errors": file.errors,
    }, "")]
    for record in facts.records:
        rows.append(({"fact_id": record.record_fact_id, "kind": "record", "record_index": record.record_index}, record.label or ""))
        for field in record.fields:
            rows.append(({
                "fact_id": field.field_fact_id, "kind": "field", "record_fact_id": record.record_fact_id,
                "column_name": field.column_name, "value_length": field.value_length,
                "compatible_alphabets": field.content.compatible_alphabets,
                "alphabet_symbols": field.content.alphabet_symbols,
            }, field.value))
    for column in facts.columns:
        item = column.model_dump(mode="json")
        # Column summaries are evidence, never a semantic role decision.
        item["kind"] = "column"
        item["fact_id"] = item.pop("column_fact_id")
        rows.append((item, ""))
    return rows


def facts_page(
    inventory: InputInventory, *, path: str, checksum: str,
    binding: Mapping[str, str], source_key: str = "", cursor: str | None = None,
) -> dict[str, Any]:
    scope = _scope_id(binding, path, checksum, source_key)
    kind, start, offset = _position(cursor, scope)
    common_record_id = None
    if source_key:
        files = [file for file in inventory.uploaded_files if file.source_key == source_key]
        if len(files) != 1:
            raise UploadedFactsError("facts_source_not_in_inventory")
        raw_rows = _facts(files[0])
        facts = files[0].structural_facts
        if (kind == "facts" and inventory.metadata.get("json_page_layout") == JSON_RECORD_LAYOUT
                and facts.observed_format == "json" and len(facts.records) == 1):
            common_record_id = facts.records[0].record_fact_id
    else:
        raw_rows = [({
            "source_key": file.source_key,
            "source_file_sha256": file.metadata.get("source_file_sha256"),
            "source_size_bytes": file.size_bytes,
            "record_count": file.record_count,
        }, "") for file in inventory.uploaded_files]
    if start >= len(raw_rows):
        raise UploadedFactsError("facts_cursor_out_of_range")
    base: dict[str, Any] = {
        "schema_version": PAGE_SCHEMA, "status": "ok", "inventory_path": path,
        "inventory_sha256": checksum, "source_key": source_key, "scope": scope,
        "kind": kind, "start": start, "total": len(raw_rows), "next_cursor": None,
    }
    if common_record_id:
        base.update(page_layout=JSON_RECORD_LAYOUT, record_fact_id=common_record_id)
    if kind == "value":
        if not source_key:
            raise UploadedFactsError("catalog_has_no_value_chunks")
        value = raw_rows[start][1]
        if offset >= len(value):
            raise UploadedFactsError("facts_value_offset_out_of_range")
        # Use complete JSON even when escaping makes a chunk larger on the wire.
        end = min(offset + 1000, len(value))
        while end > offset:
            result = {**base, "fact_id": raw_rows[start][0]["fact_id"], "offset": offset,
                      "value_length": len(value), "value_sha256": digest(value.encode()),
                      "value": value[offset:end], "end_offset": end,
                      "next_cursor": _cursor(scope, "value", start, end) if end < len(value) else None}
            if len(json_text(result)) <= PAGE_CHARS:
                return result
            end = offset + (end - offset) // 2
        raise UploadedFactsError("facts_metadata_exceeds_page_budget")
    if offset:
        raise UploadedFactsError("invalid_facts_page_offset")
    rows = []
    for index in range(start, len(raw_rows)):
        meta, value = raw_rows[index]
        row = dict(meta)
        if common_record_id and row.get("record_fact_id") == common_record_id:
            del row["record_fact_id"]
        if value:
            row.update(value_preview=value[:120], value_length=len(value),
                       value_sha256=digest(value.encode()), value_complete=len(value) <= 120)
            if len(value) > 120:
                row["value_cursor"] = _cursor(scope, "value", index)
        end = index + 1
        candidate = {**base, "items": [*rows, row], "end": end,
                     "next_cursor": _cursor(scope, "facts", end) if end < len(raw_rows) else None}
        if len(json_text(candidate)) > PAGE_CHARS:
            break
        rows.append(row)
    if not rows:
        raise UploadedFactsError("facts_metadata_exceeds_page_budget")
    end = start + len(rows)
    return {**base, "items": rows, "end": end,
            "next_cursor": _cursor(scope, "facts", end) if end < len(raw_rows) else None}


def _tool_results(state: Mapping[str, Any], todo_id: str):
    for step in state.get("steps") or []:
        if step.get("todo_id") != todo_id:
            continue
        for run in step.get("tool_runs") or []:
            if run.get("status") != "done" or run.get("error"):
                continue
            value = run.get("output")
            try:
                value = json.loads(value) if isinstance(value, str) else value
            except (ValueError, TypeError):
                continue
            if isinstance(value, dict):
                yield run, value


def structural_receipt(state: Mapping[str, Any], *, path: str, binding: Mapping[str, str]) -> dict[str, Any]:
    latest = None
    for run, payload in _tool_results(state, binding["todo_id"]):
        if run.get("name") != "inspect_uploaded_inputs" or payload.get("inventory_path") != path:
            continue
        if payload.get("status") != "requires_semantic_classification":
            continue
        inventory = payload.get("inventory") or {}
        if (inventory.get("metadata") or {}).get("inspection_scope") == binding:
            latest = payload
    if latest is None:
        raise UploadedFactsError("current_inspection_snapshot_missing")
    return latest


def _verified_fact_pages(state: Mapping[str, Any], inventory: InputInventory, *, path: str, checksum: str, binding: Mapping[str, str]):
    """Yield successful facts pages that exactly reproduce under the current scope."""
    for run, payload in _tool_results(state, binding["todo_id"]):
        if run.get("name") != "read_uploaded_input_facts" or payload.get("schema_version") != PAGE_SCHEMA:
            continue
        args = run.get("input") or {}
        if not isinstance(args, Mapping):
            continue
        if args.get("inventory_path") != path or args.get("expected_inventory_sha256") != checksum:
            continue
        source = args.get("source_key") or ""
        try:
            expected = facts_page(inventory, path=path, checksum=checksum, binding=binding, source_key=source, cursor=args.get("cursor"))
        except UploadedFactsError:
            continue
        if payload == expected and expected["kind"] == "facts":
            yield source, expected


def next_single_source_cursor(state: Mapping[str, Any], inventory: InputInventory, *, source_key: str, path: str, checksum: str, binding: Mapping[str, str]) -> str | None:
    """A unique continuation requires the catalog and a contiguous prefix of verified pages."""
    catalog_read = False
    intervals = {}
    for source, page in _verified_fact_pages(state, inventory, path=path, checksum=checksum, binding=binding):
        if source == "":
            catalog_read = page["start"] == 0 and page["end"] == page["total"] == 1
        elif source == source_key:
            if any(item.get("value_cursor") for item in page["items"]):
                return None
            intervals[page["start"]] = (page["end"], page["next_cursor"])
    if not catalog_read:
        return None
    end, continuation = 0, None
    for start in sorted(intervals):
        if start != end:
            return None
        end, continuation = intervals[start]
    return continuation


def require_complete_reads(state: Mapping[str, Any], inventory: InputInventory, *, path: str, checksum: str, binding: Mapping[str, str]) -> None:
    """Recompute each page receipt, rather than trusting client coverage flags."""
    covered: dict[str, set[int]] = {}
    for source, page in _verified_fact_pages(state, inventory, path=path, checksum=checksum, binding=binding):
        covered.setdefault(source, set()).update(range(page["start"], page["end"]))
    requirements = {"": len(inventory.uploaded_files), **{file.source_key: len(_facts(file)) for file in inventory.uploaded_files}}
    for source, count in requirements.items():
        if covered.get(source, set()) != set(range(count)):
            raise UploadedFactsError("uploaded_structural_facts_not_fully_read")


def next_required_document_page(state, inventory, *, path, checksum, binding):
    """Find the first gap using only pages recomputed from the protected snapshot."""
    pages = {}
    for source, page in _verified_fact_pages(state, inventory, path=path, checksum=checksum, binding=binding):
        pages.setdefault(source, {})[page["start"]] = page
    for source in ("", *(file.source_key for file in inventory.uploaded_files)):
        args = {"inventory_path": path, "expected_inventory_sha256": checksum, "source_key": source}
        end = 0
        for start, page in sorted(pages.get(source, {}).items()):
            if start > end:
                return args
            if page["end"] <= end:
                continue
            end = page["end"]
            if page["next_cursor"] is None:
                break
            args["cursor"] = page["next_cursor"]
        else:
            return args
    return None


def executor_projection(observation: Any) -> str:
    """Never turn complete scientific-control JSON into a malformed prefix."""
    try:
        payload = json.loads(observation) if isinstance(observation, str) else observation
        if not isinstance(payload, dict):
            raise ValueError()
        if payload.get("schema_version") == PAGE_SCHEMA:
            projected = payload
        else:
            projected = {
                "schema_version": SUMMARY_SCHEMA,
                **{key: payload[key] for key in ("status", "inventory_path", "inventory_sha256", "error_code", "retryable", "fallback_allowed") if key in payload},
            }
            if payload.get("status") == "requires_semantic_classification":
                projected.update(
                    contract_ref=(payload.get("semantic_contract") or {}).get("contract_ref"),
                    instruction="Read the source catalog, then read each source's structural facts pages with read_uploaded_input_facts to the extent the request needs. Empty source_key means catalog. When the request already names the target record (for example via select_ids) and that record's bytes hash-bind, classify it directly from the facts you have read for it; follow next_cursor only as far as the evidence you still need, not reflexively until null. Then submit semantic_assignments using the published schema and exact field fact IDs. Read value_cursor only when the preview is insufficient. Do not infer semantic roles from names or lengths.",
                    next_read={"inventory_path": payload["inventory_path"], "expected_inventory_sha256": payload["inventory_sha256"], "source_key": ""},
                )
                if (payload.get("inventory") or {}).get("metadata", {}).get("document_comparison_profile") == "document_record_comparison.v1":
                    projected["instruction"] = (
                        "Read the catalog, then every page of approved record metadata and metrics. "
                        "Follow next_cursor until null for each source. Assign exactly one context_only "
                        "role per source using that file's own file fact ID, evidence IDs and the published contract_ref."
                    )
            if payload.get("error_code") == "incomplete_document_comparison_reads":
                projected["instruction"] = "Required structural pages remain unread. Continue from the verified metadata reads."
            elif payload.get("error_code") == "invalid_document_comparison_context":
                projected["instruction"] = "Read all approved facts and assign each source file fact as context_only."
            elif payload.get("error"):
                projected["error"] = str(payload["error"])[:700]
            if payload.get("error_code") == "invalid_semantic_assignment_contract":
                from agent_worker.uploaded_input_semantics import semantic_contract_ref
                installed = semantic_contract_ref()
                if (payload.get("semantic_contract") or {}).get("contract_ref") == installed:
                    projected["contract_ref"] = installed
                    projected["instruction"] = (
                        "Use this installed contract_ref when correcting the rejected assignment. "
                        "Continue with the current inventory snapshot."
                    )
            if payload.get("status") == "ok":
                projected["instruction"] = "The hash-bound semantic inventory is complete. Finish this inspection Todo; identity confirmation remains a separate stage."
                if (payload.get("inventory") or {}).get("semantic_status") == "semantically_classified":
                    projected["stored_inventory_layout"] = (
                        "In the saved JSON, uploaded_files, structural_facts.records, and each record's fields "
                        "are arrays. Select the field by column_name or field_fact_id. The complete stored "
                        "literal is in field.value and its length is in field.value_length. "
                        "value_preview and value_sha256 belong to read_uploaded_input_facts page items."
                    )
        text = json_text(projected)
        if len(text) <= PAGE_CHARS:
            return text
    except (ValueError, TypeError, KeyError):
        pass
    return json_text({"schema_version": SUMMARY_SCHEMA, "status": "error", "error_code": "invalid_or_oversized_upload_evidence", "retryable": False})
