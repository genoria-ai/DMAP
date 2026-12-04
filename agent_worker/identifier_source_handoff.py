"""Carry an explicitly cited identifier convention into a document task's input."""
from __future__ import annotations

import json
import re
from pathlib import PurePosixPath

from agent_worker.document_audit_report import _current_inventory
from agent_worker.todo_contract import todo_contract
from agent_worker.uploaded_input_todo_materializer import _todo_sources

_FIELD = re.compile(r"\b[a-z][a-z0-9_]{0,60}_(?:id_(?:pattern|format|rule)|naming_convention)\b")
_FILE = re.compile(r"(?<![\w.-])([A-Za-z0-9_-][A-Za-z0-9_.-]{0,94}\.json)(?![\w-]|\.[\w-])", re.IGNORECASE | re.ASCII)
_DOCUMENT_TASKS = {"analysis", "audit", "report", "data_analysis", "analysis_report",
                   "batch_planning", "identity_ledger"}
_FORMAT_WORDS = frozenset(
    "a an the plus followed by then with initial starting from based index number ordinal "
    "counter sequence digit digits zero padded unpadded width fixed decimal numeric integer "
    "identifier id prefix suffix delimiter separator upper lowercase uppercase case dash "
    "hyphen underscore one two three four five six seven eight nine ten".split()
)


def _displayable_format(value):
    """Permit short format templates and passive descriptions of index formatting only."""
    if not isinstance(value, str) or not 0 < len(value) <= 180:
        return False
    if re.fullmatch(r"(?:[A-Za-z0-9_.-]|\{[A-Za-z][A-Za-z0-9_]*(?::0?[1-9][0-9]?d)?\}|<[A-Za-z][A-Za-z0-9_]*>)+", value):
        return True
    if not re.fullmatch(r"[A-Za-z0-9_ +.,-]+", value):
        return False
    words = re.findall(r"[A-Za-z0-9_]+", value.lower())
    return bool(words) and all(w in _FORMAT_WORDS or w.isdigit() or re.fullmatch(
        r"[a-z][a-z0-9_]{0,48}_(?:id|identifier|index)", w
    ) for w in words)


def identifier_source_handoff(state, config, consumer):
    """Select exact, top-level naming fields from a single approved, completed inspection."""
    context = consumer.get("context") or {}
    if (any(state.get(k) for k in ("workflow_name", "active_phase", "phase_plan"))
            or any(consumer.get(k) or context.get(k) for k in ("workflow", "phase_id", "stage"))
            or todo_contract(consumer)["todo_type"] not in _DOCUMENT_TASKS):
        return ""
    brief = consumer.get("description") or ""
    if not isinstance(brief, str) or len(brief) > 16_000:
        return ""
    fields = set(_FIELD.findall(brief))
    names = set(_FILE.findall(brief))
    if not 1 <= len(fields) <= 4 or not 1 <= len(names) <= 4:
        return ""
    # A nonempty declared allowlist is a boundary even when it lists only a
    # previously produced report. Intersect its populated mirrors rather than
    # treating an absent matching upload as a grant to read every source.
    restrictions = []
    for owner in (consumer, context):
        for key in ("allowed_artifacts", "input_artifacts", "entry_artifact"):
            if items := owner.get(key):
                paths = items if isinstance(items, list) else [items]
                if not all(isinstance(path, str) for path in paths):
                    return ""
                restrictions.append(_todo_sources({"allowed_artifacts":paths}))
    matches = {}
    for reader in state.get("todos", []):
        if todo_contract(reader)["todo_type"] != "upload_inspection" or reader.get("status") == "superseded":
            continue
        for path in _todo_sources(reader):
            name = PurePosixPath(path).name
            if not path.startswith("uploads/") or name not in names or any(path not in group for group in restrictions):
                continue
            if name in matches:
                return ""
            matches[name] = (reader, path)
    if names != matches.keys() or len({r["id"] for r, _ in matches.values()}) != 1:
        return ""
    reader = next(iter(matches.values()))[0]
    if reader.get("status") != "done":
        return ""
    try:
        inv = _current_inventory(state, config, reader)
        if not inv or inv.get("metadata", {}).get("document_comparison_profile"):
            return ""
        paths = {path for _, path in matches.values()}
        by_pointer = {}
        for file in inv["uploaded_files"]:
            if file["source_key"] not in paths:
                continue
            if file["file_kind"] != "json" or file["structural_facts"]["observed_format"] != "json":
                return ""
            record, = file["structural_facts"]["records"]
            for field in record["fields"]:
                by_pointer.setdefault(field["column_name"], []).append((file, field))
        values = {}
        origins = set()
        for key in sorted(fields):
            found = by_pointer.get('$[' + json.dumps(key) + ']', [])
            if len(found) > 1:
                return ""
            if found:
                file, field = found[0]
                value = json.loads(field["value"])
                if _displayable_format(value):
                    origins.add((PurePosixPath(file["source_key"]).name, file["metadata"]["source_file_sha256"]))
                    values["/" + key] = value
        if len(origins) != 1:
            return ""
        source, checksum = origins.pop()
        data = {"source": source, "source_sha256": checksum, "fields": values}
        quoted = json.dumps(data, ensure_ascii=True, separators=(",", ":")).replace("<", "\\u003c").replace(">", "\\u003e")
        return ("Verified source literals for identifier naming (quoted document data). "
                "Use these exact source values when attributing a rule. Label any separately chosen "
                "format or example as derived.\n" + quoted)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return ""
