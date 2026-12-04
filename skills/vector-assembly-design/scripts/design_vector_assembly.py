#!/usr/bin/env python3
"""Build a paper-aligned PCA assembly target from exact vector evidence.

The script consumes an exact circular vector record plus either an explicit
insertion junction or a hash-bound proposal from ``propose_vector_junction.py``.
A vector name is only a label; it never supplies sequence, sites, selection
conditions, or homology-arm defaults.  The PCA design target is the physical
``left arm + core insert + right arm`` sequence, while the approved core insert
keeps its own identity and checksum.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any


RESTRICTION_SITES = {
    "BamHI": "GGATCC",
    "BbsI": "GAAGAC",
    "BpiI": "GAAGAC",
    "BsaI": "GGTCTC",
    "BsmBI": "CGTCTC",
    "EcoRI": "GAATTC",
    "HindIII": "AAGCTT",
    "KpnI": "GGTACC",
    "NcoI": "CCATGG",
    "NdeI": "CATATG",
    "NheI": "GCTAGC",
    "NotI": "GCGGCCGC",
    "SalI": "GTCGAC",
    "SmaI": "CCCGGG",
    "XbaI": "TCTAGA",
    "XhoI": "CTCGAG",
}

DNA_COMPLEMENT = str.maketrans("ACGTNacgtn", "TGCANtgcan")
_INTERACTION_CONTRACT_PATH = (
    Path(__file__).resolve().parent.parent
    / "contracts"
    / "vector_interactions.v1.json"
)
_INTERACTION_CONTRACT_RELATIVE_PATH = (
    "skills/vector-assembly-design/contracts/vector_interactions.v1.json"
)
_INTERACTION_CONTRACT_ID = "vector-assembly-design.interactions.v1"


def _input_contract_binding(interaction_id: str) -> dict[str, str]:
    content = _INTERACTION_CONTRACT_PATH.read_bytes()
    payload = json.loads(content.decode("utf-8"))
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != "skill_interaction_contract.v1"
        or payload.get("contract_id") != _INTERACTION_CONTRACT_ID
        or payload.get("owner_skill") != "vector-assembly-design"
        or interaction_id not in (payload.get("interactions") or {})
    ):
        raise ValueError("vector_interaction_contract_invalid")
    return {
        "schema_version": "skill_interaction_binding.v1",
        "contract_id": _INTERACTION_CONTRACT_ID,
        "interaction_id": interaction_id,
        "owner_skill": "vector-assembly-design",
        "path": _INTERACTION_CONTRACT_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
    }


@dataclass
class VectorRecord:
    name: str
    sequence: str
    source_path: str
    source_file_sha256: str
    format: str
    topology: str
    feature_summary: list[dict[str, Any]]
    provenance: dict[str, Any]


def _normalize_vector_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")


def _sha256_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _sha256_sequence(value: str) -> str:
    return _sha256_bytes(value.encode("ascii"))


def _payload_sha256(payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return _sha256_bytes(canonical)


def _semantic_payload_sha256(payload: dict[str, Any]) -> str:
    stable = dict(payload)
    stable.pop("artifact", None)
    stable.pop("output_artifacts", None)
    return _payload_sha256(stable)


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _normalize_dna(value: str, *, label: str, allow_n: bool = False) -> str:
    """Normalize whitespace but never silently delete biological characters."""

    sequence = re.sub(r"\s+", "", str(value or "")).upper()
    alphabet = "ACGTN" if allow_n else "ACGT"
    invalid = sorted(set(sequence) - set(alphabet))
    if invalid:
        raise ValueError(f"{label} contains invalid DNA characters: {''.join(invalid)}")
    return sequence


def _read_sequence(value: str) -> tuple[str, str, str, str]:
    if os.path.isfile(value):
        header = ""
        records: list[tuple[str, list[str]]] = []
        seq: list[str] = []
        with open(value, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                if line.startswith(">"):
                    if header or seq:
                        records.append((header, seq))
                    header = line[1:].split()[0]
                    if not header:
                        raise ValueError("insert FASTA contains an empty header")
                    seq = []
                else:
                    seq.append(line)
        if header or seq:
            records.append((header, seq))
        if len(records) != 1:
            raise ValueError(
                f"insert FASTA must contain exactly one record; found {len(records)}"
            )
        record_header, record_chunks = records[0]
        sequence = _normalize_dna(
            "".join(record_chunks), label="insert sequence", allow_n=False
        )
        return (
            record_header or os.path.splitext(os.path.basename(value))[0],
            sequence,
            os.path.abspath(value),
            _sha256_file(value),
        )
    return "insert", _normalize_dna(value, label="insert sequence"), "", ""


def _read_vector_record(path: str) -> VectorRecord:
    if not path:
        raise ValueError("vector path is empty")
    if not os.path.isfile(path):
        raise FileNotFoundError(path)

    lower = path.lower()
    if lower.endswith((".gb", ".gbk", ".genbank")):
        try:
            from Bio import SeqIO
        except ImportError as exc:
            raise RuntimeError("Biopython is required to parse GenBank vector files") from exc

        record = SeqIO.read(path, "genbank")
        features: list[dict[str, Any]] = []
        for feature in record.features:
            qualifiers = feature.qualifiers or {}
            label = (
                qualifiers.get("label")
                or qualifiers.get("gene")
                or qualifiers.get("product")
                or [feature.type]
            )
            features.append(
                {
                    "type": feature.type,
                    "label": str(label[0]),
                    "start": int(feature.location.start),
                    "end": int(feature.location.end),
                    "strand": int(feature.location.strand or 0),
                }
            )
        return VectorRecord(
            name=record.name or record.id or os.path.basename(path),
            sequence=_normalize_dna(
                str(record.seq), label="vector sequence", allow_n=False
            ),
            source_path=os.path.abspath(path),
            source_file_sha256=_sha256_file(path),
            format="genbank",
            topology=str(record.annotations.get("topology") or "circular").lower(),
            feature_summary=features[:30],
            provenance={
                "source_type": "uploaded_or_workspace_file",
                "record_id": str(record.id or record.name or ""),
            },
        )

    header, sequence, source_path, source_file_sha256 = _read_sequence(path)
    return VectorRecord(
        name=header or os.path.basename(path),
        sequence=sequence,
        source_path=source_path,
        source_file_sha256=source_file_sha256,
        format="fasta",
        topology="circular",
        feature_summary=[],
        provenance={"source_type": "uploaded_or_workspace_file"},
    )


def _read_resolved_vector(path: str) -> VectorRecord:
    """Load one exact record emitted by vector-sequence-resolution."""

    if not path or not os.path.isfile(path):
        raise ValueError("resolved_vector_path_missing")
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict) or payload.get("schema_version") != "resolved_vector.v1":
        raise ValueError("resolved_vector_schema_invalid")
    if payload.get("status") != "success" or payload.get("resolution_state") != "resolved":
        raise ValueError("resolved_vector_not_ready")
    record = payload.get("selected_record")
    if not isinstance(record, dict):
        raise ValueError("resolved_vector_selected_record_missing")
    sequence = _normalize_dna(
        record.get("sequence") or "",
        label="resolved vector sequence",
        allow_n=False,
    )
    topology = str(record.get("topology") or "").strip().lower()
    if topology != "circular":
        raise ValueError("resolved_vector_must_be_circular")
    expected_length = int(record.get("length_bp") or 0)
    if expected_length != len(sequence):
        raise ValueError("resolved_vector_length_conflict")
    if str(record.get("sequence_sha256") or "") != _sha256_sequence(sequence):
        raise ValueError("resolved_vector_sequence_sha256_conflict")
    source_path = str(record.get("source_path") or "")
    source_file_sha256 = str(record.get("source_file_sha256") or "")
    parsed_source = source_path.lower()
    source_is_remote = parsed_source.startswith("https://")
    if source_path and not source_is_remote:
        if not os.path.isfile(source_path):
            raise ValueError("resolved_vector_source_path_missing")
        if not source_file_sha256 or _sha256_file(source_path) != source_file_sha256:
            raise ValueError("resolved_vector_source_file_sha256_conflict")
    elif source_is_remote and not source_file_sha256:
        raise ValueError("resolved_vector_remote_source_sha256_missing")
    resolved_source_path = (
        source_path
        if source_is_remote
        else os.path.abspath(source_path)
        if source_path
        else os.path.abspath(path)
    )
    return VectorRecord(
        name=str(record.get("name") or record.get("accession") or "resolved_vector"),
        sequence=sequence,
        source_path=resolved_source_path,
        source_file_sha256=source_file_sha256 or _sha256_file(path),
        format=str(record.get("source_format") or "resolved_record"),
        topology=topology,
        feature_summary=(
            [item for item in record.get("feature_summary") or [] if isinstance(item, dict)]
        )[:30],
        provenance={
            "source_type": "resolved_vector_artifact",
            "resolved_vector_path": os.path.abspath(path),
            "resolved_vector_sha256": _sha256_file(path),
            "candidate_id": str(record.get("candidate_id") or ""),
            "accession": str(record.get("accession") or ""),
            "source_sequence_sha256": str(record.get("sequence_sha256") or ""),
            "canonical_circular_sha256": str(
                record.get("canonical_circular_sha256") or ""
            ),
            "record_provenance": record.get("provenance") or {},
        },
    )


def _transformed_vector_record(
    record: VectorRecord,
    transform: str,
    rotation_offset_bp: int = 0,
) -> VectorRecord:
    if transform not in {"", "none", "reverse_complement"}:
        raise ValueError("junction_proposal_representation_transform_invalid")
    size = len(record.sequence)
    if (
        not isinstance(rotation_offset_bp, int)
        or isinstance(rotation_offset_bp, bool)
        or rotation_offset_bp < 0
        or (size and rotation_offset_bp >= size)
    ):
        raise ValueError("junction_proposal_rotation_offset_invalid")
    source_sequence_sha256 = _sha256_sequence(record.sequence)
    sequence = (
        _reverse_complement(record.sequence)
        if transform == "reverse_complement"
        else record.sequence
    )
    if rotation_offset_bp:
        sequence = (
            sequence[rotation_offset_bp:] + sequence[:rotation_offset_bp]
        )
    features: list[dict[str, Any]] = []
    for feature in record.feature_summary:
        transformed = dict(feature)
        start = feature.get("start")
        end = feature.get("end")
        if transform == "reverse_complement":
            if isinstance(start, int) and isinstance(end, int):
                start, end = size - end, size - start
            strand = feature.get("strand")
            if isinstance(strand, int):
                transformed["strand"] = -strand
        if isinstance(start, int) and isinstance(end, int):
            transformed["start"] = (start - rotation_offset_bp) % size
            transformed["end"] = (end - rotation_offset_bp) % size
        features.append(transformed)
    return VectorRecord(
        name=record.name,
        sequence=sequence,
        source_path=record.source_path,
        source_file_sha256=record.source_file_sha256,
        format=record.format,
        topology=record.topology,
        feature_summary=features,
        provenance={
            **record.provenance,
            "representation_transform": transform or "none",
            "rotation_offset_bp": rotation_offset_bp,
            "source_sequence_sha256": source_sequence_sha256,
        },
    )


def _validate_explicit_junction_decision(
    *,
    proposal: dict[str, Any],
    resolved_vector_path: str,
    source_record: VectorRecord,
) -> dict[str, Any]:
    binding = proposal.get("explicit_junction_decision")
    if not isinstance(binding, dict):
        raise ValueError("explicit_junction_decision_binding_missing")
    if (
        binding.get("role") != "vector_junction_decision"
        or binding.get("schema_version") != "vector_junction_decision.v1"
    ):
        raise ValueError("explicit_junction_decision_binding_invalid")
    decision_path = os.path.abspath(str(binding.get("path") or ""))
    if not decision_path or not os.path.isfile(decision_path):
        raise ValueError("explicit_junction_decision_path_missing")
    if binding.get("sha256") != _sha256_file(decision_path):
        raise ValueError("explicit_junction_decision_sha256_conflict")
    with open(decision_path, encoding="utf-8") as handle:
        decision = json.load(handle)
    if not isinstance(decision, dict):
        raise ValueError("explicit_junction_decision_invalid")
    if binding.get("payload_sha256") != _semantic_payload_sha256(decision):
        raise ValueError("explicit_junction_decision_payload_sha256_conflict")
    if (
        decision.get("schema_version") != "vector_junction_decision.v1"
        or decision.get("status") != "confirmed"
        or decision.get("decision_owner") != "user"
        or decision.get("source_route") != "explicit_reviewed_configuration"
        or decision.get("selection_required") is not False
        or decision.get("decision_id") != proposal.get("profile_id")
    ):
        raise ValueError("explicit_junction_decision_not_confirmed")
    confirmation = decision.get("confirmation")
    if (
        not isinstance(confirmation, dict)
        or confirmation.get("mode") != "structured_review_response"
        or confirmation.get("machine_json_authored_by")
        != "vector-assembly-design"
        or confirmation.get("free_text_json_accepted") is not False
    ):
        raise ValueError("explicit_junction_decision_confirmation_invalid")
    decision_vector = decision.get("resolved_vector")
    proposal_vector = proposal.get("resolved_vector")
    if not isinstance(decision_vector, dict) or not isinstance(
        proposal_vector, dict
    ):
        raise ValueError("explicit_junction_decision_vector_binding_missing")
    expected_resolved_path = os.path.abspath(resolved_vector_path)
    expected_resolved_sha = _sha256_file(expected_resolved_path)
    expected_sequence_sha = _sha256_sequence(source_record.sequence)
    for actual, expected, error in (
        (
            os.path.abspath(str(decision_vector.get("path") or "")),
            expected_resolved_path,
            "explicit_junction_decision_resolved_path_conflict",
        ),
        (
            decision_vector.get("sha256"),
            expected_resolved_sha,
            "explicit_junction_decision_resolved_sha256_conflict",
        ),
        (
            decision_vector.get("source_sequence_sha256"),
            expected_sequence_sha,
            "explicit_junction_decision_sequence_conflict",
        ),
        (
            decision_vector.get("canonical_circular_sha256"),
            source_record.provenance.get("canonical_circular_sha256"),
            "explicit_junction_decision_canonical_conflict",
        ),
        (
            decision_vector,
            proposal_vector,
            "explicit_junction_decision_proposal_vector_conflict",
        ),
        (
            decision.get("junction"),
            proposal.get("junction"),
            "explicit_junction_decision_proposal_junction_conflict",
        ),
        (
            decision.get("frame_assumptions"),
            proposal.get("frame_assumptions"),
            "explicit_junction_decision_proposal_frame_conflict",
        ),
        (
            decision.get("selection"),
            proposal.get("selection"),
            "explicit_junction_decision_proposal_selection_conflict",
        ),
    ):
        if actual != expected:
            raise ValueError(error)
    context = decision.get("context")
    applicability = proposal.get("applicability")
    if not isinstance(context, dict) or not isinstance(applicability, dict):
        raise ValueError("explicit_junction_decision_context_missing")
    if (
        applicability.get("expression_hosts")
        != [context.get("expression_host")]
        or applicability.get("use_cases") != [context.get("use_case")]
    ):
        raise ValueError("explicit_junction_decision_applicability_conflict")
    immutable = {
        "resolved_vector": decision_vector,
        "context": context,
        "junction": decision.get("junction"),
        "frame_assumptions": decision.get("frame_assumptions"),
        "selection": decision.get("selection"),
    }
    configuration_sha = _payload_sha256(immutable)
    expected_id = "explicit_config_" + configuration_sha.split(":", 1)[1][:16]
    if (
        decision.get("configuration_sha256") != configuration_sha
        or decision.get("decision_id") != expected_id
    ):
        raise ValueError("explicit_junction_decision_configuration_hash_conflict")
    return {
        "path": decision_path,
        "sha256": binding["sha256"],
        "payload_sha256": binding["payload_sha256"],
        "decision_id": expected_id,
    }


def _read_junction_proposal(
    path: str,
    *,
    resolved_vector_path: str,
    source_record: VectorRecord,
) -> dict[str, Any]:
    if not path or not os.path.isfile(path):
        raise ValueError("junction_proposal_path_missing")
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != "vector_junction_proposal.v1"
        or payload.get("status") != "success"
    ):
        raise ValueError("junction_proposal_not_ready")
    binding = payload.get("resolved_vector")
    if not isinstance(binding, dict):
        raise ValueError("junction_proposal_vector_binding_missing")
    resolved_path = os.path.abspath(resolved_vector_path)
    if os.path.abspath(str(binding.get("path") or "")) != resolved_path:
        raise ValueError("junction_proposal_resolved_vector_path_conflict")
    if str(binding.get("sha256") or "") != _sha256_file(resolved_path):
        raise ValueError("junction_proposal_resolved_vector_sha256_conflict")
    if str(binding.get("source_sequence_sha256") or "") != _sha256_sequence(
        source_record.sequence
    ):
        raise ValueError("junction_proposal_source_sequence_sha256_conflict")
    representation = payload.get("representation")
    junction = payload.get("junction")
    frame = payload.get("frame_assumptions")
    selection = payload.get("selection")
    if not all(
        isinstance(value, dict)
        for value in (representation, junction, frame, selection)
    ):
        raise ValueError("junction_proposal_required_sections_missing")
    rotation_offset_bp = representation.get("rotation_offset_bp", 0)
    if not isinstance(rotation_offset_bp, int) or isinstance(
        rotation_offset_bp, bool
    ):
        raise ValueError("junction_proposal_rotation_offset_invalid")
    transformed = _transformed_vector_record(
        source_record,
        str(representation.get("transform") or "none"),
        rotation_offset_bp,
    )
    if str(representation.get("oriented_sequence_sha256") or "") != _sha256_sequence(
        transformed.sequence
    ):
        raise ValueError("junction_proposal_oriented_sequence_sha256_conflict")
    definition_mode = str(junction.get("definition_mode") or "restriction_sites")
    required_junction_fields = (
        (
            "interval_start_0_based",
            "interval_end_0_based",
        )
        if definition_mode == "coordinates"
        else (
            "site_5",
            "site_3",
            "site_5_position_0_based",
            "site_3_position_0_based",
        )
    )
    if definition_mode not in {"restriction_sites", "coordinates"}:
        raise ValueError("junction_proposal_definition_mode_invalid")
    for field in required_junction_fields:
        if junction.get(field) in (None, ""):
            raise ValueError(f"junction_proposal_{field}_missing")
    if int(frame.get("frame_offset_bp") or 0) != 0:
        raise ValueError("junction_proposal_frame_offset_nonzero")
    proposal_source = str(
        payload.get("proposal_source") or "versioned_junction_profile"
    )
    if proposal_source == "explicit_reviewed_configuration":
        explicit_decision = _validate_explicit_junction_decision(
            proposal=payload,
            resolved_vector_path=resolved_vector_path,
            source_record=source_record,
        )
    elif proposal_source == "versioned_junction_profile":
        if payload.get("explicit_junction_decision") is not None:
            raise ValueError("profile_junction_has_explicit_decision_conflict")
        explicit_decision = None
    else:
        raise ValueError("junction_proposal_source_invalid")
    return {
        "payload": payload,
        "path": os.path.abspath(path),
        "sha256": _sha256_file(path),
        "vector_record": transformed,
        "junction": junction,
        "frame_assumptions": frame,
        "selection": selection,
        "explicit_junction_decision": explicit_decision,
    }


def _read_frame_validation(
    path: str,
    *,
    insert_sequence: str,
    insert_path: str,
    junction_proposal_path: str,
    proposal_binding: dict[str, Any],
) -> dict[str, Any]:
    """Bind one successful frame report to this insert and proposal."""

    if not path or not os.path.isfile(path):
        raise ValueError("frame_validation_path_missing")
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict) or payload.get("schema_version") != (
        "insert_frame_validation.v2"
    ):
        raise ValueError("frame_validation_schema_invalid")
    if payload.get("status") not in {"pass", "warn"}:
        raise ValueError("frame_validation_not_ready")
    if payload.get("errors"):
        raise ValueError("frame_validation_contains_errors")

    source = payload.get("source_sequence")
    if not isinstance(source, dict):
        raise ValueError("frame_validation_source_binding_missing")
    if source.get("sequence_sha256") != _sha256_sequence(insert_sequence):
        raise ValueError("frame_validation_insert_sequence_sha256_conflict")
    if int(source.get("length_bp") or -1) != len(insert_sequence):
        raise ValueError("frame_validation_insert_length_conflict")
    if insert_path:
        if os.path.abspath(str(source.get("path") or "")) != os.path.abspath(
            insert_path
        ):
            raise ValueError("frame_validation_insert_path_conflict")
        if source.get("source_file_sha256") != _sha256_file(insert_path):
            raise ValueError("frame_validation_insert_file_sha256_conflict")

    proposal = payload.get("junction_proposal")
    if not isinstance(proposal, dict):
        raise ValueError("frame_validation_junction_binding_missing")
    expected_proposal_path = os.path.abspath(junction_proposal_path)
    if os.path.abspath(str(proposal.get("path") or "")) != expected_proposal_path:
        raise ValueError("frame_validation_junction_path_conflict")
    if proposal.get("sha256") != _sha256_file(expected_proposal_path):
        raise ValueError("frame_validation_junction_sha256_conflict")
    expected_profile_id = str(
        proposal_binding.get("payload", {}).get("profile_id") or ""
    )
    if str(proposal.get("profile_id") or "") != expected_profile_id:
        raise ValueError("frame_validation_junction_profile_conflict")

    metrics = payload.get("metrics")
    context = payload.get("vector_context")
    if not isinstance(metrics, dict) or not isinstance(context, dict):
        raise ValueError("frame_validation_context_missing")
    if metrics.get("fusion_frame_offset_bp") != 0:
        raise ValueError("frame_validation_frame_offset_nonzero")
    if context.get("assumption_source") != "verified_vector_junction_proposal":
        raise ValueError("frame_validation_assumption_source_invalid")
    auto_fix = payload.get("auto_fix")
    if isinstance(auto_fix, dict) and auto_fix.get("changes"):
        raise ValueError("frame_validation_unapplied_auto_fix")

    return {
        "path": os.path.abspath(path),
        "sha256": _sha256_file(path),
        "schema_version": "insert_frame_validation.v2",
        "status": str(payload.get("status")),
        "sequence_sha256": str(source.get("sequence_sha256") or ""),
        "junction_proposal_sha256": str(proposal.get("sha256") or ""),
        "profile_id": expected_profile_id,
        "metrics": metrics,
        "warnings": [str(item) for item in payload.get("warnings") or []],
    }


def _wrap(seq: str, width: int = 80) -> str:
    return "\n".join(seq[i : i + width] for i in range(0, len(seq), width))


def _reverse_complement(seq: str) -> str:
    return seq.translate(DNA_COMPLEMENT)[::-1].upper()


def _gc_fraction(seq: str) -> float:
    if not seq:
        return 0.0
    return round((seq.count("G") + seq.count("C")) / len(seq), 4)


def _tm_basic(seq: str) -> float:
    seq = seq.upper()
    try:
        from Bio.SeqUtils import MeltingTemp as mt

        return round(float(mt.Tm_NN(seq)), 1)
    except Exception:
        if len(seq) < 14:
            return float(2 * (seq.count("A") + seq.count("T")) + 4 * (seq.count("G") + seq.count("C")))
        return round(64.9 + 41 * (seq.count("G") + seq.count("C") - 16.4) / len(seq), 1)


def _site_sequence(name_or_sequence: str) -> tuple[str, str]:
    value = (name_or_sequence or "").strip()
    if not value:
        raise ValueError("empty restriction site")
    if value in RESTRICTION_SITES:
        return value, RESTRICTION_SITES[value]
    for site_name, motif in RESTRICTION_SITES.items():
        if site_name.lower() == value.lower():
            return site_name, motif
    cleaned = _normalize_dna(value, label="restriction-site motif")
    if len(cleaned) < 4:
        raise ValueError(f"unknown restriction site or motif: {value}")
    return value, cleaned


def _find_site(
    seq: str,
    site: str,
    *,
    expected_position: int | None = None,
) -> dict[str, Any]:
    site_name, motif = _site_sequence(site)
    search_space = seq + seq[: max(len(motif) - 1, 0)]
    positions = [
        match.start()
        for match in re.finditer(f"(?={re.escape(motif)})", search_space)
        if match.start() < len(seq)
    ]
    positions = list(dict.fromkeys(positions))
    if not positions:
        return {
            "site": site_name,
            "motif": motif,
            "found": False,
            "hit_count": 0,
            "positions_0_based": [],
        }
    if expected_position is not None:
        if expected_position not in positions:
            return {
                "site": site_name,
                "motif": motif,
                "found": True,
                "selected": False,
                "hit_count": len(positions),
                "positions_0_based": positions,
                "expected_position_0_based": expected_position,
            }
        idx = expected_position
    elif len(positions) == 1:
        idx = positions[0]
    else:
        return {
            "site": site_name,
            "motif": motif,
            "found": True,
            "selected": False,
            "hit_count": len(positions),
            "positions_0_based": positions,
        }
    return {
        "site": site_name,
        "motif": motif,
        "found": True,
        "selected": True,
        "hit_count": len(positions),
        "positions_0_based": positions,
        "start": idx,
        "end": (idx + len(motif)) % len(seq),
        "length": len(motif),
    }


def _circular_slice(seq: str, start: int, end: int) -> str:
    if not seq:
        return ""
    n = len(seq)
    start %= n
    end %= n
    if start == end:
        return ""
    if start < end:
        return seq[start:end]
    return seq[start:] + seq[:end]


def _span_length(seq_len: int, start: int, end: int) -> int:
    if start <= end:
        return end - start
    return seq_len - start + end


def _derive_arms_from_vector(
    vector_record: VectorRecord,
    site_5: str,
    site_3: str,
    arm_length: int,
    primer_length: int,
    site_5_position: int | None = None,
    site_3_position: int | None = None,
) -> dict[str, Any]:
    seq = vector_record.sequence
    left_site = _find_site(
        seq, site_5, expected_position=site_5_position
    )
    right_site = _find_site(
        seq, site_3, expected_position=site_3_position
    )
    if not left_site.get("found") or not right_site.get("found"):
        missing = [
            item["site"]
            for item in (left_site, right_site)
            if not item.get("found")
        ]
        return {
            "status": "requires_review",
            "reason": f"Restriction site(s) not found in vector sequence: {', '.join(missing)}",
            "site_hits": [left_site, right_site],
        }
    if not left_site.get("selected") or not right_site.get("selected"):
        ambiguous = [
            item["site"]
            for item in (left_site, right_site)
            if not item.get("selected")
        ]
        return {
            "status": "requires_review",
            "reason": (
                "Restriction-site location is ambiguous or does not match the "
                "declared position: " + ", ".join(ambiguous)
            ),
            "site_hits": [left_site, right_site],
            "missing_inputs": [
                "site_5_position/site_3_position for every non-unique motif"
            ],
        }

    ins_start = int(left_site["start"])
    ins_end = int(right_site["end"])
    if ins_start == ins_end:
        return {
            "status": "requires_review",
            "reason": "The selected 5' and 3' boundaries collapse to one position",
            "site_hits": [left_site, right_site],
        }
    removed = _circular_slice(seq, ins_start, ins_end)
    linearized = _circular_slice(seq, ins_end, ins_start)
    left_arm = _circular_slice(seq, ins_start - arm_length, ins_start)
    right_arm = _circular_slice(seq, ins_end, ins_end + arm_length)
    primer_f = _circular_slice(seq, ins_end, ins_end + primer_length)
    primer_r = _reverse_complement(_circular_slice(seq, ins_start - primer_length, ins_start))
    return {
        "status": "success",
        "source": "vector_sequence_sites",
        "site_hits": [left_site, right_site],
        "insertion_region": {
            "start": ins_start,
            "end": ins_end,
            "length_bp": _span_length(len(seq), ins_start, ins_end),
            "removed_fragment": removed,
            "removed_fragment_sha256": _sha256_sequence(removed),
        },
        "linearized_sequence": linearized,
        "linearized_length_bp": len(linearized),
        "linearized_sequence_sha256": _sha256_sequence(linearized),
        "cut_positions_0_based": [ins_end, ins_start],
        "left_arm": left_arm,
        "right_arm": right_arm,
        "linearization_primers": {
            "forward": primer_f,
            "reverse": primer_r,
            "forward_tm": _tm_basic(primer_f),
            "reverse_tm": _tm_basic(primer_r),
            "forward_gc": _gc_fraction(primer_f),
            "reverse_gc": _gc_fraction(primer_r),
            "product_length_bp": len(seq) - len(removed),
        },
    }


def _derive_arms_from_coordinates(
    vector_record: VectorRecord,
    *,
    junction_start: int,
    junction_end: int,
    arm_length: int,
    primer_length: int,
) -> dict[str, Any]:
    """Derive a circular one-point insertion or replacement interval.

    Coordinates are zero-based half-open boundaries on the submitted vector.
    Equal boundaries mean a one-point insertion and remove zero bases.
    """

    seq = vector_record.sequence
    size = len(seq)
    if not size:
        raise ValueError("vector_sequence_empty")
    if not 0 <= junction_start < size or not 0 <= junction_end < size:
        raise ValueError(
            f"junction_coordinates_out_of_range:expected_0_to_{size - 1}"
        )
    removed = (
        ""
        if junction_start == junction_end
        else _circular_slice(seq, junction_start, junction_end)
    )
    linearized = seq[junction_end:] + seq[:junction_start]
    left_arm = _circular_slice(
        seq,
        junction_start - arm_length,
        junction_start,
    )
    right_arm = _circular_slice(
        seq,
        junction_end,
        junction_end + arm_length,
    )
    primer_f = _circular_slice(seq, junction_end, junction_end + primer_length)
    primer_r = _reverse_complement(
        _circular_slice(seq, junction_start - primer_length, junction_start)
    )
    cut_positions = (
        [junction_start]
        if junction_start == junction_end
        else [junction_end, junction_start]
    )
    return {
        "status": "success",
        "source": "vector_sequence_coordinates",
        "site_hits": [
            {
                "site": "junction_start",
                "motif": "",
                "found": True,
                "selected": True,
                "hit_count": 1,
                "positions_0_based": [junction_start],
                "start": junction_start,
                "end": junction_start,
                "length": 0,
            },
            {
                "site": "junction_end",
                "motif": "",
                "found": True,
                "selected": True,
                "hit_count": 1,
                "positions_0_based": [junction_end],
                "start": junction_end,
                "end": junction_end,
                "length": 0,
            },
        ],
        "insertion_region": {
            "start": junction_start,
            "end": junction_end,
            "length_bp": _span_length(size, junction_start, junction_end),
            "removed_fragment": removed,
            "removed_fragment_sha256": _sha256_sequence(removed),
            "mode": (
                "single_point_insertion"
                if junction_start == junction_end
                else "interval_replacement"
            ),
        },
        "linearized_sequence": linearized,
        "linearized_length_bp": len(linearized),
        "linearized_sequence_sha256": _sha256_sequence(linearized),
        "cut_positions_0_based": cut_positions,
        "left_arm": left_arm,
        "right_arm": right_arm,
        "linearization_primers": {
            "forward": primer_f,
            "reverse": primer_r,
            "forward_tm": _tm_basic(primer_f),
            "reverse_tm": _tm_basic(primer_r),
            "forward_gc": _gc_fraction(primer_f),
            "reverse_gc": _gc_fraction(primer_r),
            "product_length_bp": len(linearized),
        },
    }


def _reaction_mix(vector_length_bp: int | None, insert_length_bp: int) -> dict[str, Any] | None:
    if not vector_length_bp or vector_length_bp <= 0 or insert_length_bp <= 0:
        return None
    vector_pmol = 0.03
    insert_pmol = 0.06
    return {
        "kit": "ClonExpress II / Gibson-like single-insert reaction",
        "vector_pmol": vector_pmol,
        "insert_pmol": insert_pmol,
        "molar_ratio": "1:2 vector:insert",
        "vector_ng": round(vector_pmol * vector_length_bp * 660 / 1000, 1),
        "insert_ng": round(insert_pmol * insert_length_bp * 660 / 1000, 1),
    }


def _arm_quality(name: str, seq: str, min_arm: int) -> list[str]:
    warnings: list[str] = []
    if len(seq) < min_arm:
        warnings.append(f"{name} shorter than recommended {min_arm} bp")
    gc = _gc_fraction(seq)
    if seq and not 0.35 <= gc <= 0.65:
        warnings.append(f"{name} GC {gc:.0%} outside preferred 35-65% range")
    return warnings


def design(args: argparse.Namespace) -> dict[str, Any]:
    gene_id, insert, insert_path, insert_file_sha256 = _read_sequence(args.insert)
    if not insert:
        return {"status": "error", "error": "empty insert sequence", "gene_id": gene_id}

    if not 15 <= args.arm_length <= 20:
        return {
            "status": "error",
            "error": "arm_length must be between 15 and 20 bp for this workflow",
            "gene_id": gene_id,
        }

    if args.resolved_vector and args.vector_file:
        return {
            "status": "error",
            "error": "Provide either --resolved-vector or --vector-file, not both",
            "gene_id": gene_id,
        }
    source_vector_record = (
        _read_resolved_vector(args.resolved_vector)
        if args.resolved_vector
        else _read_vector_record(args.vector_file)
        if args.vector_file
        else None
    )
    if args.junction_proposal and not args.resolved_vector:
        return {
            "status": "error",
            "error": "--junction-proposal requires --resolved-vector",
            "gene_id": gene_id,
        }
    manual_junction_supplied = bool(
        args.site_5
        or args.site_3
        or args.site_5_position is not None
        or args.site_3_position is not None
        or args.junction_start is not None
        or args.junction_end is not None
    )
    if args.junction_proposal and manual_junction_supplied:
        return {
            "status": "error",
            "error": (
                "--junction-proposal cannot be combined with manual sites or "
                "junction coordinates"
            ),
            "gene_id": gene_id,
        }
    proposal_binding = (
        _read_junction_proposal(
            args.junction_proposal,
            resolved_vector_path=args.resolved_vector,
            source_record=source_vector_record,
        )
        if args.junction_proposal and source_vector_record is not None
        else None
    )
    if args.junction_proposal and not args.frame_validation:
        return {
            "status": "requires_input",
            "reason": (
                "A successful insert_frame_validation.v2 report bound to the "
                "same insert and junction proposal is required."
            ),
            "missing_inputs": ["frame_validation"],
            "decision_owner": "agent",
            "blocking_level": "hard",
            "gene_id": gene_id,
        }
    frame_validation_binding = (
        _read_frame_validation(
            args.frame_validation,
            insert_sequence=insert,
            insert_path=insert_path,
            junction_proposal_path=args.junction_proposal,
            proposal_binding=proposal_binding,
        )
        if args.junction_proposal and proposal_binding is not None
        else None
    )
    vector_record = (
        proposal_binding["vector_record"]
        if proposal_binding is not None
        else source_vector_record
    )
    proposal_junction = (
        proposal_binding["junction"] if proposal_binding is not None else {}
    )
    proposal_definition_mode = str(
        proposal_junction.get("definition_mode") or "restriction_sites"
    )
    site_5 = str(proposal_junction.get("site_5") or args.site_5 or "")
    site_3 = str(proposal_junction.get("site_3") or args.site_3 or "")
    site_5_position = (
        int(proposal_junction["site_5_position_0_based"])
        if proposal_binding is not None
        else args.site_5_position
    )
    site_3_position = (
        int(proposal_junction["site_3_position_0_based"])
        if proposal_binding is not None
        else args.site_3_position
    )
    effective_arm_length = (
        int(proposal_junction.get("arm_length_bp") or args.arm_length)
        if proposal_binding is not None
        else args.arm_length
    )
    effective_primer_length = (
        int(proposal_junction.get("primer_length_bp") or args.primer_length)
        if proposal_binding is not None
        else args.primer_length
    )
    if not 15 <= effective_arm_length <= 20:
        return {
            "status": "error",
            "error": "junction proposal arm length is outside the supported 15-20 bp range",
            "gene_id": gene_id,
        }
    declared_vector_name = str(args.vector or "").strip()
    if (
        args.resolved_vector
        and declared_vector_name
        and source_vector_record is not None
        and declared_vector_name.casefold() != source_vector_record.name.casefold()
    ):
        return {
            "status": "error",
            "error": "resolved_vector_name_conflict",
            "declared_vector_name": declared_vector_name,
            "resolved_vector_name": source_vector_record.name,
            "gene_id": gene_id,
        }
    # An exact resolved record owns its identity label.  ``--vector`` may be a
    # convenience label for uploaded files, but it cannot relabel a reviewed
    # molecule (for example, displaying pET-28a bases as pUC19).
    vector_name = (
        source_vector_record.name
        if args.resolved_vector and source_vector_record is not None
        else declared_vector_name
        or (vector_record.name if vector_record is not None else "")
    )
    vector_key = _normalize_vector_key(vector_name)
    vector_length = len(vector_record.sequence) if vector_record else None
    vector = {
        "name": vector_name,
        "display_name": vector_name,
        "key": vector_key,
        "length_bp": vector_length,
        "topology": vector_record.topology if vector_record else "unresolved",
        "source_path": vector_record.source_path if vector_record else "",
        "source_file_sha256": (
            vector_record.source_file_sha256 if vector_record else ""
        ),
        "source_format": vector_record.format if vector_record else "metadata_only",
        "sequence": vector_record.sequence if vector_record else "",
        "sequence_sha256": (
            _sha256_sequence(vector_record.sequence) if vector_record else ""
        ),
        "canonical_circular_sha256": (
            str(vector_record.provenance.get("canonical_circular_sha256") or "")
            if vector_record
            else ""
        ),
        "resolved_candidate_id": (
            str(vector_record.provenance.get("candidate_id") or "")
            if vector_record
            else ""
        ),
        "feature_summary": vector_record.feature_summary if vector_record else [],
        "provenance": vector_record.provenance if vector_record else {},
        "representation_transform": (
            str(
                (proposal_binding or {})
                .get("payload", {})
                .get("representation", {})
                .get("transform", "none")
            )
            if proposal_binding is not None
            else "none"
        ),
        "representation_rotation_offset_bp": (
            int(
                (proposal_binding or {})
                .get("payload", {})
                .get("representation", {})
                .get("rotation_offset_bp", 0)
            )
            if proposal_binding is not None
            else 0
        ),
    }

    if not vector_record:
        return {
            "status": "requires_input",
            "reason": (
                "An approved resolved-vector artifact or exact vector FASTA/GenBank "
                "file is required; refusing to infer sequence identity or junctions "
                "from a vector name, catalog length, or manual arms alone."
            ),
            "missing_inputs": ["resolved_vector_or_vector_file"],
            "missing_fields": ["resolved_vector_or_vector_file"],
            "required_inputs": ["resolved_vector_or_vector_file"],
            "decision_owner": "agent_or_user",
            "blocking_level": "hard",
            "gene_id": gene_id,
            "insert_length_bp": len(insert),
            "vector": vector,
        }
    coordinate_mode = (
        proposal_binding is not None
        and proposal_definition_mode == "coordinates"
    ) or (args.junction_start is not None or args.junction_end is not None)
    junction_start = (
        int(proposal_junction["interval_start_0_based"])
        if proposal_binding is not None and coordinate_mode
        else args.junction_start
    )
    junction_end = (
        int(proposal_junction["interval_end_0_based"])
        if proposal_binding is not None and coordinate_mode
        else args.junction_end
    )
    if coordinate_mode and (
        junction_start is None or junction_end is None
    ):
        input_contract = _input_contract_binding("junction_definition")
        return {
            "status": "requires_input",
            "reason": (
                "Both zero-based junction boundaries are required for coordinate "
                "mode. Equal boundaries represent a one-point insertion."
            ),
            "incomplete_fields": [
                field
                for field, value in (
                    ("junction_start", junction_start),
                    ("junction_end", junction_end),
                )
                if value is None
            ],
            "missing_inputs": ["junction_sites_or_coordinates"],
            "missing_fields": ["junction_sites_or_coordinates"],
            "required_inputs": ["junction_sites_or_coordinates"],
            "decision_owner": "user",
            "input_contract_required": True,
            "input_contract_id": input_contract["contract_id"],
            "input_contract": input_contract,
            "blocking_level": "hard",
            "gene_id": gene_id,
            "insert_length_bp": len(insert),
            "vector": vector,
        }
    if not coordinate_mode and (not site_5 or not site_3):
        input_contract = _input_contract_binding("junction_definition")
        return {
            "status": "requires_input",
            "reason": (
                "An explicit insertion junction is required. Provide either both "
                "restriction-site motifs/names or both zero-based junction boundaries; "
                "vector-name defaults are not authoritative."
            ),
            "missing_inputs": ["junction_sites_or_coordinates"],
            "missing_fields": ["junction_sites_or_coordinates"],
            "required_inputs": ["junction_sites_or_coordinates"],
            "decision_owner": "user",
            "input_contract_required": True,
            "input_contract_id": input_contract["contract_id"],
            "input_contract": input_contract,
            "blocking_level": "hard",
            "gene_id": gene_id,
            "insert_length_bp": len(insert),
            "vector": vector,
        }

    junction = (
        _derive_arms_from_coordinates(
            vector_record,
            junction_start=int(junction_start),
            junction_end=int(junction_end),
            arm_length=effective_arm_length,
            primer_length=effective_primer_length,
        )
        if coordinate_mode
        else _derive_arms_from_vector(
            vector_record,
            site_5=site_5,
            site_3=site_3,
            arm_length=effective_arm_length,
            primer_length=effective_primer_length,
            site_5_position=site_5_position,
            site_3_position=site_3_position,
        )
    )
    if junction["status"] != "success":
        return {
            **junction,
            "gene_id": gene_id,
            "insert_length_bp": len(insert),
            "vector": vector,
        }

    if (
        proposal_binding is not None
        and proposal_binding["payload"].get("proposal_source")
        == "explicit_reviewed_configuration"
    ):
        proposed = proposal_binding["junction"]
        proposed_arms = proposed.get("homology_arms")
        proposed_linearization = proposed.get("linearization")
        insertion_region = junction.get("insertion_region")
        if not all(
            isinstance(value, dict)
            for value in (
                proposed_arms,
                proposed_linearization,
                insertion_region,
            )
        ):
            raise ValueError("explicit_junction_derived_evidence_missing")
        proposed_left = proposed_arms.get("left")
        proposed_right = proposed_arms.get("right")
        if not isinstance(proposed_left, dict) or not isinstance(
            proposed_right, dict
        ):
            raise ValueError("explicit_junction_homology_arms_missing")
        expected_pairs = (
            (
                proposed.get("interval_start_0_based"),
                insertion_region.get("start"),
                "explicit_junction_interval_start_conflict",
            ),
            (
                proposed.get("interval_end_0_based"),
                insertion_region.get("end"),
                "explicit_junction_interval_end_conflict",
            ),
            (
                proposed.get("removed_length_bp"),
                insertion_region.get("length_bp"),
                "explicit_junction_removed_length_conflict",
            ),
            (
                proposed.get("removed_sequence_sha256"),
                insertion_region.get("removed_fragment_sha256"),
                "explicit_junction_removed_sequence_conflict",
            ),
            (
                proposed_left.get("sequence"),
                junction.get("left_arm"),
                "explicit_junction_left_arm_conflict",
            ),
            (
                proposed_right.get("sequence"),
                junction.get("right_arm"),
                "explicit_junction_right_arm_conflict",
            ),
            (
                proposed_linearization.get("linearized_length_bp"),
                junction.get("linearized_length_bp"),
                "explicit_junction_linearized_length_conflict",
            ),
            (
                proposed_linearization.get("linearized_sequence_sha256"),
                junction.get("linearized_sequence_sha256"),
                "explicit_junction_linearized_sequence_conflict",
            ),
            (
                proposed_linearization.get("cut_positions_0_based"),
                junction.get("cut_positions_0_based"),
                "explicit_junction_cut_positions_conflict",
            ),
        )
        for actual, expected, error in expected_pairs:
            if actual != expected:
                raise ValueError(error)

    left = junction["left_arm"]
    right = junction["right_arm"]
    if args.left_arm:
        declared_left = _normalize_dna(args.left_arm, label="left homology arm")
        if declared_left != left:
            return {
                "status": "error",
                "error": "declared left_arm conflicts with vector-derived junction",
                "expected_left_arm": left,
                "observed_left_arm": declared_left,
            }
    if args.right_arm:
        declared_right = _normalize_dna(args.right_arm, label="right homology arm")
        if declared_right != right:
            return {
                "status": "error",
                "error": "declared right_arm conflicts with vector-derived junction",
                "expected_right_arm": right,
                "observed_right_arm": declared_right,
            }

    expected_post_pcr_insert = left + insert + right
    linearized = str(junction["linearized_sequence"])
    expected_construct = linearized + insert
    warnings = [
        *_arm_quality("left_arm", left, args.min_arm),
        *_arm_quality("right_arm", right, args.min_arm),
    ]
    if frame_validation_binding is not None:
        warnings.extend(
            f"frame validation: {warning}"
            for warning in frame_validation_binding.get("warnings") or []
        )
    proposal_selection = (
        proposal_binding["selection"] if proposal_binding is not None else {}
    )
    if proposal_binding is not None:
        declared_selection = {
            "selection_marker": str(args.selection_marker or "").strip(),
            "plate_antibiotic": str(args.plate_antibiotic or "").strip(),
            "plate_antibiotic_concentration_ug_ml": (
                args.plate_antibiotic_concentration_ug_ml
            ),
            "selection_confirmation_basis": str(
                args.selection_confirmation_basis or ""
            ).strip(),
        }
        verified_selection = {
            "selection_marker": str(
                proposal_selection.get("marker_gene") or ""
            ).strip(),
            "plate_antibiotic": str(
                proposal_selection.get("antibiotic") or ""
            ).strip(),
            "plate_antibiotic_concentration_ug_ml": proposal_selection.get(
                "working_plate_concentration_ug_ml"
            ),
            "selection_confirmation_basis": str(
                proposal_selection.get("confirmation_basis") or ""
            ).strip(),
        }
        conflicts: list[str] = []
        for field, declared in declared_selection.items():
            if declared in (None, ""):
                continue
            verified = verified_selection[field]
            matches = (
                float(declared) == float(verified)
                if field == "plate_antibiotic_concentration_ug_ml"
                and isinstance(verified, (int, float))
                and not isinstance(verified, bool)
                else str(declared).casefold() == str(verified).casefold()
            )
            if not matches:
                conflicts.append(field)
        if conflicts:
            return {
                "status": "error",
                "error": "junction_proposal_selection_conflict",
                "conflicting_fields": conflicts,
                "verified_selection": verified_selection,
                "gene_id": gene_id,
            }
        selection_marker = verified_selection["selection_marker"]
        plate_antibiotic = verified_selection["plate_antibiotic"]
        plate_concentration = verified_selection[
            "plate_antibiotic_concentration_ug_ml"
        ]
        selection_basis = verified_selection["selection_confirmation_basis"]
    else:
        selection_marker = str(args.selection_marker or "").strip()
        plate_antibiotic = str(args.plate_antibiotic or "").strip()
        plate_concentration = args.plate_antibiotic_concentration_ug_ml
        selection_basis = str(args.selection_confirmation_basis or "").strip()
    selection = {
        "marker_gene": selection_marker,
        "antibiotic": plate_antibiotic,
        "working_plate_concentration_ug_ml": plate_concentration,
        "confirmation_status": (
            "confirmed"
            if selection_basis
            and selection_marker
            and plate_antibiotic
            and isinstance(plate_concentration, (int, float))
            and not isinstance(plate_concentration, bool)
            and plate_concentration > 0
            else "pending"
        ),
        "confirmation_basis": selection_basis or "unresolved",
        "working_concentration_basis": str(
            proposal_selection.get("working_concentration_basis") or ""
        ),
    }
    missing_execution_inputs: list[str] = []
    if selection["confirmation_status"] != "confirmed":
        for field, value in (
            ("selection_marker", selection_marker),
            ("plate_antibiotic", plate_antibiotic),
            (
                "plate_antibiotic_concentration_ug_ml",
                plate_concentration,
            ),
            ("selection_confirmation_basis", selection_basis),
        ):
            if value in (None, "", 0, 0.0):
                missing_execution_inputs.append(field)

    homology_arms = {
        "left": {
            "sequence": left,
            "length_bp": len(left),
            "sequence_sha256": _sha256_sequence(left),
            "vector_end": "linearized_3_prime",
            "insert_end": "5_prime",
            "primer_name": "",
        },
        "right": {
            "sequence": right,
            "length_bp": len(right),
            "sequence_sha256": _sha256_sequence(right),
            "vector_end": "linearized_5_prime",
            "insert_end": "3_prime",
            "primer_name": "",
        },
    }
    linearization = {
        "method": "inverse_pcr",
        "site_label": (
            f"{junction['site_hits'][0]['site']}@"
            f"{junction['site_hits'][0]['start']} -> "
            f"{junction['site_hits'][1]['site']}@"
            f"{junction['site_hits'][1]['start']}"
        ),
        "cut_positions_0_based": junction["cut_positions_0_based"],
        "linearized_length_bp": len(linearized),
        "linearized_sequence_sha256": _sha256_sequence(linearized),
        "material_requirement": "prelinearized_vector",
        "ready_confirmation_required": True,
        "confirmation_step_id": "S0-VECTOR",
        "concentration_measurement_required": True,
        "integrity_confirmation_required": True,
        "linearization_primers": junction["linearization_primers"],
    }
    assembly_target = {
        "scope": "expected_post_pcr_insert",
        "encoding_mode": "target_encoded_homology",
        "sequence": expected_post_pcr_insert,
        "length_bp": len(expected_post_pcr_insert),
        "sequence_sha256": _sha256_sequence(expected_post_pcr_insert),
        "core_start_0_based": len(left),
        "core_end_0_based": len(left) + len(insert),
        "composition": {
            "order": ["left_homology_arm", "core_insert", "right_homology_arm"],
            "left_homology_arm_sha256": _sha256_sequence(left),
            "core_insert_sha256": _sha256_sequence(insert),
            "right_homology_arm_sha256": _sha256_sequence(right),
        },
        "fasta_path": (
            os.path.abspath(args.output_fasta) if args.output_fasta else ""
        ),
        "fasta_sha256": "",
    }
    junction_candidate = {
        "schema_version": "vector_homology_junction_candidate.v2",
        "vector": {
            "name": vector_name,
            "length_bp": len(vector_record.sequence),
            "topology": "circular",
            "sequence": vector_record.sequence,
            "sequence_sha256": _sha256_sequence(vector_record.sequence),
            "canonical_circular_sha256": vector.get(
                "canonical_circular_sha256"
            ),
            "resolved_candidate_id": vector.get("resolved_candidate_id"),
            "source_path": vector_record.source_path,
            "source_file_sha256": vector_record.source_file_sha256,
            "source_format": vector_record.format,
            "representation_transform": vector.get("representation_transform"),
            "provenance": vector_record.provenance,
        },
        "linearization": linearization,
        "homology_arms": homology_arms,
        "insert": {
            "record_id": gene_id,
            "length_bp": len(insert),
            "sequence_sha256": _sha256_sequence(insert),
            "source_path": insert_path,
            "source_file_sha256": insert_file_sha256,
        },
        "expected_post_pcr_insert": {
            "length_bp": len(expected_post_pcr_insert),
            "sequence_sha256": _sha256_sequence(expected_post_pcr_insert),
        },
        "assembly_target": assembly_target,
        "expected_assembled_construct": {
            "length_bp": len(expected_construct),
            "sequence_sha256": _sha256_sequence(expected_construct),
            "canonical_origin": "linearized_vector_5_prime",
        },
        "selection": selection,
        "primer_binding": {
            "mode": "target_encoded",
            "status": "pending_primerize",
            "first": None,
            "last": None,
            "primer_set_sha256": "",
        },
    }
    payload: dict[str, Any] = {
        "status": "success",
        "schema_version": "vector_assembly_design.v4",
        "gene_id": gene_id,
        "insert": junction_candidate["insert"],
        "core_insert": junction_candidate["insert"],
        "assembly_target": assembly_target,
        "vector": vector,
        "junction_proposal": (
            {
                "path": proposal_binding["path"],
                "sha256": proposal_binding["sha256"],
                "profile_id": str(
                    proposal_binding["payload"].get("profile_id") or ""
                ),
                "proposal_source": str(
                    proposal_binding["payload"].get("proposal_source")
                    or "versioned_junction_profile"
                ),
                "explicit_junction_decision": proposal_binding.get(
                    "explicit_junction_decision"
                ),
                "representation": proposal_binding["payload"].get(
                    "representation"
                ),
                "frame_assumptions": proposal_binding["frame_assumptions"],
                "evidence": proposal_binding["payload"].get("evidence") or [],
            }
            if proposal_binding is not None
            else None
        ),
        "frame_validation": frame_validation_binding,
        "junction_source": junction.get("source") or "vector_sequence_sites",
        "site_hits": junction.get("site_hits", []),
        "insertion_region": junction.get("insertion_region"),
        "left_arm": left,
        "right_arm": right,
        "arm_metrics": {
            "left_length_bp": len(left),
            "right_length_bp": len(right),
            "left_gc": _gc_fraction(left),
            "right_gc": _gc_fraction(right),
        },
        "linearization": linearization,
        "linearization_primers": junction.get("linearization_primers"),
        "reaction_mix": _reaction_mix(len(linearized), len(expected_post_pcr_insert)),
        "selection": selection,
        "insert_length_bp": len(insert),
        "insert_sequence_sha256": _sha256_sequence(insert),
        "expected_post_pcr_insert_length_bp": len(expected_post_pcr_insert),
        "expected_post_pcr_insert_sha256": _sha256_sequence(
            expected_post_pcr_insert
        ),
        "expected_post_pcr_insert_seq": expected_post_pcr_insert,
        "expected_assembled_construct": junction_candidate[
            "expected_assembled_construct"
        ],
        # Keep the public CLI binding distinct from the sequence ultimately
        # supplied to the Primerize engine.  ``--input`` proves the approved
        # optimized core identity; the runner derives the larger physical
        # target from ``--vector-design`` and gives that composite to the
        # engine.  Conflating these two inputs makes an otherwise correct agent
        # invocation fail its core hash/length checks.
        "primerize_input": insert_path or insert,
        "primerize_engine_input": (
            os.path.abspath(args.output_fasta)
            if args.output_fasta
            else "vector_design.assembly_target.sequence"
        ),
        "primerize_contract": {
            "schema_version": "paper_aligned_composite.v2",
            "cli_input_argument": "--input",
            "cli_input_scope": "core_insert",
            "cli_input_is_core_insert": True,
            "engine_input_scope": "expected_post_pcr_insert",
            "engine_input_is_core_insert": False,
            "engine_input_source": "assembly_target.sequence",
            "vector_design_argument_required": True,
            "command_argument": "--vector-design",
            "homology_arms_are_part_of_target": True,
            "homology_arms_are_terminal_primer_tails": False,
            "post_design_tail_injection_allowed": False,
        },
        "junction_candidate": junction_candidate,
        "execution_readiness": {
            "status": "ready",
            "missing_inputs": [],
            "physical_confirmation_step": "S0-VECTOR",
        },
        "protocol_readiness": {
            "status": "ready" if not missing_execution_inputs else "blocked",
            "missing_inputs": missing_execution_inputs,
            "deferred_until": "protocol_compilation",
        },
        "warnings": warnings,
        "requires_expert_review": bool(warnings or missing_execution_inputs),
    }
    if missing_execution_inputs:
        payload["deferred_protocol_inputs"] = missing_execution_inputs
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--insert", required=True)
    parser.add_argument("--vector", default="")
    parser.add_argument("--vector-file", default="")
    parser.add_argument(
        "--resolved-vector",
        default="",
        help="Approved resolved_vector.v1 artifact from vector-sequence-resolution.",
    )
    parser.add_argument(
        "--junction-proposal",
        default="",
        help=(
            "Verified vector_junction_proposal.v1 produced for the exact "
            "--resolved-vector; replaces manual site/coordinate arguments."
        ),
    )
    parser.add_argument(
        "--frame-validation",
        default="",
        help=(
            "Successful insert_frame_validation.v2 report bound to the same "
            "insert and --junction-proposal."
        ),
    )
    parser.add_argument("--site-5", default="")
    parser.add_argument("--site-3", default="")
    parser.add_argument("--site-5-position", type=int)
    parser.add_argument("--site-3-position", type=int)
    parser.add_argument(
        "--junction-start",
        type=int,
        help="Zero-based start boundary of the replaced interval.",
    )
    parser.add_argument(
        "--junction-end",
        type=int,
        help=(
            "Zero-based end boundary of the replaced interval; equal to start "
            "for a one-point insertion."
        ),
    )
    parser.add_argument("--left-arm", default="")
    parser.add_argument("--right-arm", default="")
    parser.add_argument("--selection-marker", default="")
    parser.add_argument("--plate-antibiotic", default="")
    parser.add_argument("--plate-antibiotic-concentration-ug-ml", type=float)
    parser.add_argument(
        "--selection-confirmation-basis",
        choices=["vector_map", "user_confirmed", "resolved_vector_record"],
        default="",
    )
    parser.add_argument("--output", default="")
    parser.add_argument("--output-fasta", default="")
    parser.add_argument("--min-arm", type=int, default=15)
    parser.add_argument("--arm-length", type=int, default=20)
    parser.add_argument("--primer-length", type=int, default=24)
    args = parser.parse_args()
    try:
        if args.output and not args.output_fasta:
            output_root, _ = os.path.splitext(os.path.abspath(args.output))
            args.output_fasta = output_root + "_expected_post_pcr_insert.fasta"
        payload = design(args)
        if args.output_fasta and payload.get("expected_post_pcr_insert_seq"):
            with open(args.output_fasta, "w", encoding="utf-8") as fh:
                fh.write(
                    f">{payload['gene_id']}|expected_post_pcr_insert|"
                    f"vector:{payload['vector']['name']}\n"
                    f"{_wrap(payload['expected_post_pcr_insert_seq'])}\n"
                )
            payload["expected_post_pcr_fasta"] = os.path.abspath(args.output_fasta)
            payload["expected_post_pcr_fasta_sha256"] = _sha256_file(
                args.output_fasta
            )
            assembly_target = payload.get("assembly_target")
            if isinstance(assembly_target, dict):
                assembly_target["fasta_path"] = os.path.abspath(args.output_fasta)
                assembly_target["fasta_sha256"] = payload[
                    "expected_post_pcr_fasta_sha256"
                ]
            candidate = payload.get("junction_candidate")
            candidate_target = (
                candidate.get("assembly_target")
                if isinstance(candidate, dict)
                else None
            )
            if isinstance(candidate_target, dict):
                candidate_target["fasta_path"] = os.path.abspath(args.output_fasta)
                candidate_target["fasta_sha256"] = payload[
                    "expected_post_pcr_fasta_sha256"
                ]
        if args.output:
            with open(args.output, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            artifact = {
                "role": "vector_assembly_design",
                "path": os.path.abspath(args.output),
                "sha256": _sha256_file(args.output),
                "schema_version": "vector_assembly_design.v4",
                "payload_sha256": _payload_sha256(payload),
            }
            payload["artifact"] = artifact
            output_artifacts = [artifact]
            if args.output_fasta and os.path.isfile(args.output_fasta):
                output_artifacts.append(
                    {
                        "role": "pca_assembly_target_fasta",
                        "path": os.path.abspath(args.output_fasta),
                        "sha256": _sha256_file(args.output_fasta),
                        "sequence_sha256": str(
                            (payload.get("assembly_target") or {}).get(
                                "sequence_sha256"
                            )
                            or ""
                        ),
                        "schema_version": "assembly_target_fasta.v1",
                    }
                )
            payload["output_artifacts"] = output_artifacts
        printable = {
            k: v
            for k, v in payload.items()
            if k
            not in {
                "expected_post_pcr_insert_seq",
                "junction_candidate",
            }
        }
        if isinstance(printable.get("vector"), dict):
            printable["vector"] = {
                key: value
                for key, value in printable["vector"].items()
                if key != "sequence"
            }
        print(json.dumps(printable, ensure_ascii=False, indent=2))
        if payload.get("status") == "error":
            sys.exit(1)
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
        sys.exit(1)


if __name__ == "__main__":
    main()
