"""Compare a submitted JSON document with the digest-bound document returned by a tool."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from agent_worker.structured_json import load_json_strict

_MAX_BYTES = 512_000
_MAX_CHANGES = 6


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _pointer(path, key):
    segment = str(key).replace("~", "~0").replace("/", "~1")
    return path + "/" + segment


def _bounded_path(path):
    if len(path) > 240:
        return path[:160] + "…#" + hashlib.sha256(path.encode()).hexdigest()
    return path


def _describe(value):
    if isinstance(value, list):
        return {"items": len(value)}
    if isinstance(value, dict):
        return {"properties": len(value)}
    if isinstance(value, str) and len(value) > 80:
        return {"characters": len(value), "sha256": hashlib.sha256(value.encode()).hexdigest()}
    return value


def _compare(before, after, path, changes, siblings=None):
    if len(changes) >= _MAX_CHANGES:
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before) | set(after)):
            child = _pointer(path, key)
            if key not in before or key not in after:
                changes.append({"path": _bounded_path(child), "change": "added" if key in after else "removed"})
            else:
                pos = len(changes)
                _compare(before[key], after[key], child, changes)
                if siblings and len(changes) > pos and type(after[key]) in (str, int):
                    rows, index, parent = siblings
                    for i, row in enumerate(rows):
                        if i != index and isinstance(row, dict) and type(row.get(key)) is type(after[key]) and row[key] == after[key]:
                            changes[pos]["same_observed_value_at"] = _bounded_path(_pointer(_pointer(parent, i), key))
                            break
            if len(changes) >= _MAX_CHANGES:
                break
    elif isinstance(before, list) and isinstance(after, list):
        if len(before) != len(after):
            changes.append({"path": _bounded_path(path), "submitted": _describe(before), "observed": _describe(after)})
        for i, (old, new) in enumerate(zip(before, after)):
            if len(changes) >= _MAX_CHANGES:
                break
            _compare(old, new, _pointer(path, i), changes, (after, i, path))
    elif type(before) != type(after) or before != after:
        changes.append({"path": _bounded_path(path), "submitted": _describe(before), "observed": _describe(after)})


def compare_observation(arguments: Any, output: Any) -> dict | None:
    """Bind only the state supplied to this call, preserving the original result."""
    if not isinstance(arguments, dict) or not isinstance(arguments.get("state"), (dict, list)):
        return None
    try:
        if isinstance(output, str):
            if len(output) > 2 * _MAX_BYTES:
                return None
            output = load_json_strict(output)
        # The 3 core keys must all be present. Evaluation transports may add
        # bounded identity fields (observed_json_file, returned_id_columns);
        # tolerate exactly those, but reject any other/unknown extra key.
        core = {"observed_state", "observed_state_sha256", "observation_id"}
        if not isinstance(output, dict) or not core <= set(output) or (set(output) - core) - {"observed_json_file", "returned_id_columns"}:
            return None
        observed = output["observed_state"]
        if not isinstance(observed, (dict, list)) or not isinstance(output["observation_id"], str) or not 0 < len(output["observation_id"]) <= 128:
            return None
        original_bytes = _encoded(arguments["state"])
        observed_bytes = _encoded(observed)
        if max(len(original_bytes), len(observed_bytes)) > _MAX_BYTES:
            return None
        actual = hashlib.sha256(observed_bytes).hexdigest()
        if actual != output["observed_state_sha256"]:
            return None
        changes = []
        if original_bytes != observed_bytes:
            _compare(arguments["state"], observed, "", changes)
        return {"observation_id":output["observation_id"], "submitted_sha256":hashlib.sha256(original_bytes).hexdigest(),
                "observed_sha256":actual,"documents_equal":original_bytes==observed_bytes,"first_changes":changes}
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return None


def observation_summary(check: dict) -> str:
    text = "Observed document matched the submitted state." if check["documents_equal"] else "Observed document differs from the submitted state."
    return text + " " + json.dumps(check, ensure_ascii=True, separators=(",", ":"))
