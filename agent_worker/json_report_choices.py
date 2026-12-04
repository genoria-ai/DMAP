"""Read a closed vocabulary explicitly referenced by an uploaded JSON report format."""

from __future__ import annotations

import json
import re

from agent_worker.structured_json import load_json_strict, strip_markdown_json_fence
from agent_worker.document_audit_report import _json_pointer


_CATALOG_ITEM = re.compile(r'^\$\["([A-Za-z_][A-Za-z0-9_]*_catalog)"\]\[(0|[1-9][0-9]*)\]$')
_FORMAT_ITEM = re.compile(r'^\$\["response_format"\]\["([A-Za-z_][A-Za-z0-9_]*)"\]\[0\]$')


def report_choices(pages):
    """Use one source with an explicit format and a contiguous observed string catalog."""
    observations = {}
    for page in pages:
        source = page.get("source_key")
        if not source:
            continue
        fields = observations.setdefault(source, {})
        for item in page.get("items", []):
            column = item.get("column_name")
            if item.get("kind") != "field" or not isinstance(column, str) or item.get("value_complete") is not True:
                continue
            literal = item.get("value_preview")
            if not isinstance(literal, str) or (column in fields and fields[column] != literal):
                return None
            fields[column] = literal
    if len(observations) != 1:
        return None
    source, fields = next(iter(observations.items()))
    catalogs, formats = {}, {}
    for column, literal in fields.items():
        ref = _CATALOG_ITEM.fullmatch(column)
        fmt = _FORMAT_ITEM.fullmatch(column)
        if not ref and not fmt:
            continue
        try:
            value = load_json_strict(literal)
        except ValueError:
            return None
        if not isinstance(value, str) or not value.strip():
            return None
        if ref:
            catalogs.setdefault(ref[1], {})[int(ref[2])] = value
        else:
            formats[fmt[1]] = value
    pairs = [(field, values) for field, reference in formats.items()
             for catalog, values in catalogs.items()
             if catalog in re.findall(r'[A-Za-z_][A-Za-z0-9_]*', reference)]
    if len(pairs) != 1:
        return None
    field, values = pairs[0]
    if not 1 <= len(values) <= 24 or set(values) != set(range(len(values))):
        return None
    choices = [values[i] for i in range(len(values))]
    if len(set(choices)) != len(choices):
        return None
    # This projection quotes only complete literals already observed by the agent.
    return {"source": source, "output_field": field, "choices": choices, "fields": fields}


def observed_record_differences(fields):
    """Compare observed JSON leaves of corresponding reference and draft sections."""
    sides = {"reference": {}, "draft": {}}
    for column, literal in fields.items():
        try:
            parts = _json_pointer(column).split("/", 3)
        except ValueError:
            continue
        if len(parts) >= 3 and parts[1] in sides:
            section = sides[parts[1]].setdefault(parts[2], {})
            section[parts[3] if len(parts) == 4 else ""] = literal
    differences = {}
    for name in sorted(sides["reference"].keys() & sides["draft"].keys()):
        ref, draft = sides["reference"][name], sides["draft"][name]
        if ref != draft:
            differences[name] = {
                "observed_only_in_reference": {p: ref[p] for p in sorted(ref.keys() - draft.keys())},
                "observed_only_in_draft": {p: draft[p] for p in sorted(draft.keys() - ref.keys())},
                "different_literals": {p: [ref[p], draft[p]] for p in sorted(ref.keys() & draft.keys())
                                       if ref[p] != draft[p]},
                "same_observed_leaves": sum(ref[p] == draft[p] for p in ref.keys() & draft.keys()),
            }
    return differences


def checked_decisions(raw, spec):
    """Require a separate, source-cited judgment for each observed option."""
    decisions = load_json_strict(strip_markdown_json_fence(raw))
    if not isinstance(decisions, dict) or set(decisions) != set(spec["choices"]):
        raise ValueError("Return one decision for every listed option.")
    cited_data = {p for p in spec["fields"] if not _CATALOG_ITEM.fullmatch(p)
                  and not p.startswith('$["response_format"]')}
    # Structural inspectors publish leaves. A citation to a particular array
    # or object is also observable if that precise container has a published
    # descendant. Neither the document root nor a top-level section suffices.
    def observed(path):
        if not isinstance(path, str):
            return False
        if path in cited_data:
            return True
        try:
            pointer = _json_pointer(path)
        except ValueError:
            return False
        return pointer.count("/") >= 2 and any(field.startswith(path + "[") for field in cited_data)

    selected = []
    for option in spec["choices"]:
        item = decisions[option]
        if not isinstance(item, dict) or type(item.get("applies")) is not bool:
            raise ValueError("An option has no determinate applicability judgment.")
        paths = item.get("paths")
        if (not isinstance(paths, list) or not paths
                or not all(observed(p) for p in paths)):
            raise ValueError("Cite observed data fields for each judgment.")
        if item["applies"]:
            selected.append(option)
    return {"field": spec["output_field"], "selected": selected, "decisions": decisions}


def matches_choices(answer, assessment):
    try:
        obj = load_json_strict(strip_markdown_json_fence(answer))
    except (TypeError, ValueError, RecursionError):
        return False
    values = obj.get(assessment["field"]) if isinstance(obj, dict) else None
    return (isinstance(values, list) and all(isinstance(v, str) for v in values)
            and len(values) == len(set(values)) and set(values) == set(assessment["selected"]))


def check_repair_record_shape(answer, spec):
    """Read the public format's required fields and flag edits to shared source literals."""
    try:
        candidate = load_json_strict(strip_markdown_json_fence(answer))
    except (ValueError, TypeError):
        return False, {}
    if not isinstance(candidate, dict):
        return False, {}
    fields = {_json_pointer(k): v for k, v in spec["fields"].items() if k.startswith("$[")}
    changes = {}
    for pointer, literal in fields.items():
        parts = pointer.split("/")
        if len(parts) < 3 or parts[1] != "response_format":
            continue
        key = parts[2].replace("~1", "/").replace("~0", "~")
        if key not in candidate:
            return False, {}
        if len(parts) != 3:
            continue
        declaration = load_json_strict(literal)
        if not isinstance(declaration, str):
            continue
        shape = re.fullmatch(
            r"(?:a |an )?(?:json )?object with (?:the )?same (?:top-level )?(?:keys|fields) as "
            r"(?:the )?`?([a-z_][a-z0-9_]*)`?\.?", declaration.strip(), re.I,
        )
        if not shape:
            continue
        record = candidate[key]
        if not isinstance(record, dict):
            return False, {}
        prefix = "/" + shape[1] + "/"
        for path, original in fields.items():
            if not path.startswith(prefix):
                continue
            relative = path[len(prefix):]
            member = relative.split("/")[0].replace("~1", "/").replace("~0", "~")
            if member not in record:
                return False, {}
            if "/" in relative or fields.get("/reference/" + relative) != original:
                continue
            expected = load_json_strict(original)
            value = record[member]
            if type(value) is not type(expected) or value != expected:
                changes[path] = {"reference_and_draft_literal": original,
                                 "submitted_literal": json.dumps(value, ensure_ascii=False)}
    return True, changes
