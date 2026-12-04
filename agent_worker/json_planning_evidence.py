"""Describe the JSON values actually published to a planner for a verified upload."""
import json

from agent_worker.uploaded_input_facts import PAGE_CHARS, json_text
from agent_worker.workspace_artifacts import _canonical_sha256


PARTIAL_JSON_FACTS = {"json_structure_only", "json_partial_values"}


def current_classified_json_files(snapshot, steps):
    if not snapshot or snapshot.get("semantic_status") != "semantically_classified":
        return {}
    binding = snapshot.get("_snapshot") or {}
    sha = _canonical_sha256(binding.get("sha256"))
    if not sha or not binding.get("path"):
        return {}
    for step in reversed(steps):
        for run in reversed(step.get("tool_runs") or []):
            if run.get("name") != "inspect_uploaded_inputs" or run.get("status") != "done" or run.get("error"):
                continue
            result = run.get("output")
            if isinstance(result, str):
                try:
                    result = json.loads(result)
                except ValueError:
                    continue
            if (isinstance(result, dict) and result.get("status") == "ok"
                    and result.get("inventory_sha256") == sha and result.get("inventory_path") == binding["path"]):
                return {file["source_key"]: file for file in snapshot.get("uploaded_files") or []
                        if isinstance(file, dict) and file.get("source_key") and file.get("file_kind") == "json"}
    return {}


def json_planner_facts(upload, evidence, classified_file):
    """A checksum over read bytes does not make unprojected values available."""
    sha = _canonical_sha256(upload.get("sha256"))
    size = upload.get("size_bytes")
    summary = (evidence or {}).get("json_summary")
    preview_verified = (
        sha and isinstance(size, int) and isinstance(summary, dict)
        and evidence.get("status") == "ok" and evidence.get("content_kind") == "json"
        and evidence.get("path") == upload["path"] and evidence.get("truncated") is False
        and evidence.get("read_bytes") == evidence.get("size_bytes") == size
        and _canonical_sha256(evidence.get("sha256_read_prefix")) == sha
    )
    availability = "uninspected"
    if preview_verified:
        availability = "json_partial_values" if summary.get("selected_scalar_fields") else "json_structure_only"
    values = {}
    complete = True
    if (sha and classified_file and classified_file.get("size_bytes") == size
            and _canonical_sha256((classified_file.get("metadata") or {}).get("source_file_sha256")) == sha):
        for record in (classified_file.get("structural_facts") or {}).get("records") or []:
            for field in record.get("fields") or []:
                name, literal = field.get("column_name"), field.get("value")
                if not isinstance(name, str) or not isinstance(literal, str) or name in values:
                    complete = False
                    continue
                if len(literal) > PAGE_CHARS or len(json_text({**values, name: literal})) > PAGE_CHARS:
                    complete = False
                    continue
                values[name] = literal
        if values:
            availability = "classified" if complete else "json_partial_values"
    return {
        "fact_availability": availability,
        "readable_evidence": evidence if preview_verified else None,
        "json_leaf_values": values,
    }
