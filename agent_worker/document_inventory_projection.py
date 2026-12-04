"""Build bounded record fingerprints and source-labelled metrics inside the upload verifier."""
import json
import re
from collections import defaultdict
from decimal import Decimal
from pathlib import PurePosixPath

from agent_worker.document_comparison_preparation import supports_document_comparison_layout
from agent_worker.input_inventory_parser import _length_summary
from agent_worker.uploaded_input_facts import digest
from contracts.input_inventory import (
    AlphabetContentSummary, InputFieldFact, InputSemanticAssignments, InputSemanticRole,
    SequenceKind, UploadedFileKind,
)

PROFILE = "document_record_comparison.v1"
RECORD_FORMAT = "document_record_metadata.v1"
METRIC_FORMAT = "document_metric_metadata.v1"
_NUMBER = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?", re.ASCII)
_PART = re.compile(r'\[(?:"([A-Za-z0-9 _.-]{1,96})"|([0-9]{1,4}))\]')
_SEQUENCE_LIKE = re.compile(r"[ACGTU]{8}|[ACGTURYSWKMBDHVN]{16}", re.I | re.ASCII)


def _compact(value):
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def _windows(value, size):
    return (value[i:i+size] for i in range(len(value)-size+1))


def _safe_text(value, private_literals):
    if not isinstance(value, str) or not value.isascii() or not value.isprintable() or len(value) > 256:
        return False
    compact = _compact(value)
    return (not _SEQUENCE_LIKE.search(compact)
            and not any(fragment in private_literals for size in range(4,9) for fragment in _windows(compact,size)))


def _public_field(record, slot, name, value):
    return InputFieldFact(
        field_fact_id=f"{record.record_fact_id}.field.{slot}", column_name=name,
        value=value, value_length=len(value),
        content=AlphabetContentSummary(
            character_count=len(value), letter_count=sum(c.isalpha() for c in value),
            whitespace_count=sum(c.isspace() for c in value),
            other_character_count=sum(not c.isspace() and not c.isalpha() for c in value),
        ),
    )


def _public_metric(field, private_literals):
    path = field.column_name
    parts = list(_PART.finditer(path))
    if path != "$" + "".join(part.group() for part in parts):
        return False
    labels = [part.group(1) for part in parts if part.group(1) is not None]
    if any(not _safe_text(label, private_literals) for label in labels):
        return False
    value = field.value
    if len(value) <= 128 and _NUMBER.fullmatch(value):
        return Decimal(value).is_finite()
    if not parts or not parts[-1].group(1) or parts[-1].group(1).casefold() not in {"source", "citation", "provenance"}:
        return False
    if len(value) > 512:
        return False
    label = json.loads(value)
    return (_safe_text(label, private_literals) and bool(label.strip())
            and re.fullmatch(r"[A-Za-z0-9 ,.()_:/;-]+", label) is not None
            and "://" not in label)


def _reported_endpoint(field, private_literals):
    """For a multi-catalog summary expose only recorded proportions and observed counts."""
    match = re.fullmatch(r'\$\["(predicted|observed)_[A-Za-z0-9_]+"\]\["([A-Za-z0-9_.-]+)"\]', field.column_name)
    if not match or not _NUMBER.fullmatch(field.value) or not _public_metric(field, private_literals):
        return False
    category, key = match.groups()
    number = Decimal(field.value)
    if category == "predicted" or key == "rate":
        return 0 <= number <= 1
    return key in {"numerator", "denominator"} and field.value.isdigit()


def valid_document_files(files):
    keys = [f.source_key for f in files]
    return (len(keys) == len(set(keys)) and supports_document_comparison_layout(keys)
            and all(f.file_kind == (UploadedFileKind.JSON if f.source_key.lower().endswith(".json")
                                     else UploadedFileKind.FASTA) for f in files))


def project_document_inventory(inventory, expected):
    """Discard all record bodies before serializing any inventory, receipt, error or page."""
    files = inventory.uploaded_files
    if (not valid_document_files(files)
            or {f.source_key: f.metadata.get("source_file_sha256") for f in files} != expected
            or any(f.errors or not f.structural_facts for f in files)):
        raise ValueError("invalid_document_comparison_sources")
    catalogs = [f for f in files if f.file_kind == UploadedFileKind.FASTA]
    if any(not f.record_count or f.record_count > 500 for f in catalogs):
        raise ValueError("invalid_document_comparison_record_count")
    raw = []
    for file in catalogs:
        entries = []
        for record in file.structural_facts.records:
            source = {field.column_name:field.value for field in record.fields}
            header, body = source["header"].split(maxsplit=1), source["sequence"]
            entries.append((record, header[0] if header else "", body))
        raw.append(entries)
    # Limit the fingerprint set to fragments that occur in a prospective public label.
    # This protects labels and citations containing copied content even with separators added.
    labels = [part for file in files for part in PurePosixPath(file.source_key).parts]
    labels.extend(name for entries in raw for _,name,_ in entries if len(name) <= 96)
    for file in files:
        if file.file_kind == UploadedFileKind.JSON:
            for record in file.structural_facts.records:
                labels.extend(text for f in record.fields for text in (f.column_name, f.value) if len(text) <= 512)
    possible = {part for label in labels for part in _windows(_compact(label),8)}
    private_literals = set()
    for entries in raw:
        for _,_,body in entries:
            compact = _compact(body)
            if 4 <= len(compact) < 8:
                private_literals.add(compact)
            private_literals.update(part for part in _windows(compact,8) if part in possible)
    indices = []
    for entries in raw:
        index = defaultdict(list)
        for record, name, body in entries:
            if (_safe_text(name, private_literals) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", name)
                    and name != f"record_{record.record_index}"):
                index[name].append((record, body))
            else:
                name = ""
            record.label = name or None
            record.fields = [_public_field(record, i, key, value) for i,(key,value) in enumerate((
                ("record_id", name), ("content_length", str(len(body))), ("content_sha256", digest(body.encode())),
            ))]
        indices.append(index)
    if len(files) == 3:
        left, right = indices
        for name in left.keys() & right.keys():
            if len(left[name]) == len(right[name]) == 1:
                (a, x), (b, y) = left[name][0], right[name][0]
                prefix = next((i for i,pair in enumerate(zip(x,y)) if pair[0]!=pair[1]), min(len(x),len(y)))
                for record in (a,b):
                    record.fields.append(_public_field(record, 3, "common_prefix_length", str(prefix)))
    metric_allowed = _public_metric if len(files) == 3 else _reported_endpoint
    for file in files:
        if any(not re.fullmatch(r"[0-9a-f]{64}", part) and not _safe_text(part, private_literals)
               for part in PurePosixPath(file.source_key).parts):
            raise ValueError("unsafe_comparison_source_label")
        facts = file.structural_facts
        file.sequence_kind = SequenceKind.UNKNOWN
        file.content_type = "application/json" if file.file_kind == UploadedFileKind.JSON else "text/plain"
        if file.file_kind == UploadedFileKind.JSON:
            for record in facts.records:
                available = [f for f in record.fields if metric_allowed(f, private_literals)]
                record.fields = [_public_field(record,i,f.column_name,f.value) for i,f in enumerate(available)]
            facts.observed_format = METRIC_FORMAT
            facts.record_value_lengths = _length_summary(sum(f.value_length for f in r.fields) for r in facts.records)
        else:
            facts.observed_format = RECORD_FORMAT
    inventory.metadata["document_comparison_profile"] = PROFILE


def context_assignments(inventory, raw):
    """Accept file-level context classifications, persisting only the checked bindings."""
    proposal = InputSemanticAssignments.model_validate(raw)
    files = {f.source_key:f.structural_facts for f in inventory.uploaded_files}
    if len(proposal.assignments) != len(files) or {a.source_key for a in proposal.assignments} != set(files):
        raise ValueError("document_comparison_context_requires_all_sources")
    cleaned = []
    for i, assignment in enumerate(proposal.assignments):
        facts = files[assignment.source_key]
        known = {facts.file_fact_id}
        for row in facts.records:
            known.add(row.record_fact_id)
            known.update(f.field_fact_id for f in row.fields)
        if (assignment.semantic_role != InputSemanticRole.CONTEXT_ONLY or assignment.fact_id != facts.file_fact_id
                or not set(assignment.evidence_fact_ids) <= known or assignment.sequence_kind != SequenceKind.UNKNOWN
                or assignment.target_id or assignment.group_id):
            raise ValueError("document_comparison_requires_file_context_only")
        cleaned.append({
            "assignment_id": f"context-{i+1}", "source_key": assignment.source_key, "fact_id": facts.file_fact_id,
            "semantic_role": "context_only", "evidence_fact_ids": list(dict.fromkeys(assignment.evidence_fact_ids)),
            "rationale": "Existing document used only for comparison.", "confidence": assignment.confidence,
        })
    return InputSemanticAssignments(contract_ref=proposal.contract_ref, assignments=cleaned)
