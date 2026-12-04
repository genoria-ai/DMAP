#!/usr/bin/env python3
"""Codon optimization using DNAChisel.

Usage:
    python codon_optimize.py --input "ATGAAA..." --organism e_coli
    python codon_optimize.py --input sequences.fasta --organism h_sapiens --output optimized.fasta

Output: JSON to stdout.
"""

import argparse
import glob
import hashlib
import json
import os
import re
import sys
from pathlib import Path

# Direct script execution sets sys.path[0] to this scripts directory. Add the
# repository root in local/test layouts; packaged workers already expose
# contracts on PYTHONPATH.
_REPO_ROOT = Path(__file__).resolve().parents[3]
if (_REPO_ROOT / "contracts").is_dir() and str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from contracts.sequence_identity import extract_insdc_location


_FASTA_OUTPUT_EXTENSIONS = frozenset({".fa", ".fasta", ".fna"})
_DEFAULT_RANDOM_SEED = 42
_MAX_NUMPY_LEGACY_SEED = (2**32) - 1


class OutputPathPreflightError(ValueError):
    """Structured, no-write failure raised by output-path validation."""

    def __init__(self, error_type: str, message: str, **details):
        super().__init__(message)
        self.error_type = error_type
        self.details = details


def _parse_random_seed(value: str) -> int:
    """Parse a seed accepted by NumPy's legacy global RandomState."""

    try:
        seed = int(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("seed must be an integer") from exc
    if not 0 <= seed <= _MAX_NUMPY_LEGACY_SEED:
        raise argparse.ArgumentTypeError(
            f"seed must be between 0 and {_MAX_NUMPY_LEGACY_SEED}"
        )
    return seed


def _seed_optimizer_rng(seed: int, *, source: str) -> dict:
    """Seed the RNG DNAChisel 3.x uses and return auditable provenance.

    DNAChisel 3.2.x draws mutations and shuffles optimization locations through
    NumPy's process-global ``numpy.random`` API. The optimizer is a CLI, so
    seeding that state once before any problem is constructed makes one run
    deterministic without leaking state into another process.
    """

    import dnachisel
    import numpy as np

    np.random.seed(seed)
    return {
        "schema_version": "dnachisel.reproducibility.v1",
        "random_seed": seed,
        "seed_source": source,
        "rng_backend": "numpy.random.legacy_global_random_state",
        "dnachisel_version": str(
            getattr(dnachisel, "__version__", "unknown") or "unknown"
        ),
        "numpy_version": str(getattr(np, "__version__", "unknown") or "unknown"),
    }


def _canonical_path(path: str) -> str:
    return os.path.normcase(
        os.path.realpath(os.path.abspath(os.path.expanduser(path)))
    )


def _prepare_output_paths(
    input_value: str,
    output_value: str,
    report_value: str,
) -> tuple[str, str]:
    """Validate all write targets and return FASTA + full-JSON paths.

    This runs before dependency loading or sequence parsing so a bad path can
    never partially overwrite the approved input, FASTA, or full JSON report.
    """

    output_file = str(output_value or "")
    json_output_file = ""
    if output_file:
        output_extension = os.path.splitext(output_file)[1].lower()
        if output_extension not in _FASTA_OUTPUT_EXTENSIONS:
            raise OutputPathPreflightError(
                "invalid_output_path",
                "--output names the FASTA artifact and must end in .fasta, "
                ".fa, or .fna; do not pass .json because the sibling JSON "
                "report is generated automatically",
                allowed_output_extensions=sorted(_FASTA_OUTPUT_EXTENSIONS),
                supplied_output=output_file,
            )
        json_output_file = os.path.splitext(output_file)[0] + ".json"

    if report_value and os.path.splitext(report_value)[1].lower() != ".json":
        raise OutputPathPreflightError(
            "invalid_report_path",
            "--report must end in .json.",
            supplied_report=report_value,
        )

    role_paths: dict[str, str] = {}
    if os.path.exists(input_value):
        role_paths["input"] = _canonical_path(input_value)
    if output_file:
        role_paths["output_fasta"] = _canonical_path(output_file)
    if json_output_file:
        role_paths["output_json"] = _canonical_path(json_output_file)
    if report_value:
        role_paths["report"] = _canonical_path(report_value)

    roles_by_path: dict[str, list[str]] = {}
    for role, path in role_paths.items():
        roles_by_path.setdefault(path, []).append(role)
    collisions = [
        {"path": path, "roles": roles}
        for path, roles in roles_by_path.items()
        if len(roles) > 1
    ]
    if collisions:
        raise OutputPathPreflightError(
            "output_path_collision",
            "Input, FASTA output, full JSON sidecar, and compact report must "
            "use distinct paths.",
            collisions=collisions,
        )

    return output_file, json_output_file


def _check_deps():
    """Check required dependencies, exit with JSON error if missing."""
    missing = []
    try:
        import dnachisel  # noqa: F401
    except ImportError:
        missing.append("dnachisel")
    try:
        from Bio import SeqIO  # noqa: F401
    except ImportError:
        missing.append("biopython")
    if missing:
        print(json.dumps({
            "error": f"Missing libraries: {', '.join(missing)}. Run: pip install {' '.join(missing)}",
            "total_sequences": 0, "optimized_count": 0, "failed_count": 0, "results": [],
        }))
        sys.exit(1)


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", (value or "").strip()).strip("_").lower()
    return slug or "sequence"


def _looks_like_sequence(value: object) -> bool:
    if not isinstance(value, str):
        return False
    clean = re.sub(r"\s+", "", value).upper()
    if len(clean) < 3:
        return False
    return all(c in "ACDEFGHIKLMNPQRSTVWY*ATCGN" for c in clean)


def _normalize_sequence(value: object) -> str:
    return re.sub(r"\s+", "", str(value or "")).upper()


def _sequence_sha256(sequence: str) -> str:
    return "sha256:" + hashlib.sha256(
        _normalize_sequence(sequence).encode("ascii")
    ).hexdigest()


def _file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _strict_json_load(path: str) -> dict:
    """Load one JSON object and reject duplicate keys."""

    def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
        result: dict = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate_json_key:{key}")
            result[key] = value
        return result

    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle, object_pairs_hook=reject_duplicate_keys)
    if not isinstance(payload, dict):
        raise ValueError("json_artifact_must_be_object")
    return payload


def _normalize_sha256(value: object) -> str:
    digest = str(value or "").strip().lower()
    if digest.startswith("sha256:"):
        digest = digest.split(":", 1)[1]
    return digest


def _resolve_receipt_artifact(
    identity_path: str,
    pointer: object,
    *,
    role: str,
) -> str:
    root = os.path.realpath(os.path.dirname(os.path.abspath(identity_path)) or ".")
    declared = ""
    if isinstance(pointer, dict):
        declared = str(pointer.get("path") or "").strip()
    elif isinstance(pointer, str):
        declared = pointer.strip()
    if not declared:
        raise ValueError(f"approval_receipt_{role}_path_missing")
    candidate = declared if os.path.isabs(declared) else os.path.join(root, declared)
    resolved = os.path.realpath(os.path.abspath(candidate))
    try:
        in_workspace = os.path.commonpath([root, resolved]) == root
    except ValueError:
        in_workspace = False
    if not in_workspace:
        raise ValueError(f"approval_receipt_{role}_path_escape")
    if not os.path.isfile(resolved):
        raise ValueError(f"approval_receipt_{role}_file_missing:{declared}")
    return resolved


def _verify_identity_approval_receipt(identity_path: str, identity: dict) -> dict:
    """Verify the immutable receipt for an approved SequenceIdentityV3."""

    if identity.get("schema_version") != "sequence_identity.v3":
        return {}
    status = str(identity.get("selection_status") or "pending").strip().lower()
    if status == "not_required":
        return {"status": "not_required"}
    if status != "approved":
        return {}

    suffix = "_sequence_identity_approved.json"
    absolute_identity = os.path.realpath(os.path.abspath(identity_path))
    if not absolute_identity.endswith(suffix):
        raise ValueError("approved_identity_filename_invalid")
    receipt_path = absolute_identity[: -len(suffix)] + (
        "_sequence_identity_approval_receipt.json"
    )
    if not os.path.isfile(receipt_path):
        raise ValueError("sequence_identity_approval_receipt_missing")
    receipt = _strict_json_load(receipt_path)
    if (
        receipt.get("schema_version") != "sequence_identity_approval_receipt.v1"
        or receipt.get("review_type") != "sequence_selection"
        or receipt.get("decision") != "approved"
    ):
        raise ValueError("sequence_identity_approval_receipt_invalid")

    approved_ref = receipt.get("approved_identity")
    source_ref = receipt.get("source_identity")
    approved_path = _resolve_receipt_artifact(
        identity_path, approved_ref, role="approved_identity"
    )
    source_path = _resolve_receipt_artifact(
        identity_path, source_ref, role="source_identity"
    )
    expected_source_name = os.path.basename(absolute_identity).replace(
        suffix, "_sequence_identity.json"
    )
    if approved_path != absolute_identity:
        raise ValueError("approval_receipt_approved_identity_path_conflict")
    if os.path.basename(source_path) != expected_source_name:
        raise ValueError("approval_receipt_source_identity_path_conflict")
    for role, ref, path in (
        ("approved_identity", approved_ref, approved_path),
        ("source_identity", source_ref, source_path),
    ):
        declared_hash = _normalize_sha256(
            ref.get("sha256") if isinstance(ref, dict) else None
        )
        actual_hash = _normalize_sha256(_file_sha256(path))
        if not re.fullmatch(r"[0-9a-f]{64}", declared_hash):
            raise ValueError(f"approval_receipt_{role}_sha256_invalid")
        if declared_hash != actual_hash:
            raise ValueError(f"approval_receipt_{role}_sha256_conflict")

    source = _strict_json_load(source_path)
    source_selected = source.get("selected_sequence")
    source_selected = source_selected if isinstance(source_selected, dict) else {}
    selected = identity.get("selected_sequence")
    selected = selected if isinstance(selected, dict) else {}
    selected_hash = _normalize_sha256(selected.get("sha256"))
    if (
        source.get("schema_version") != "sequence_identity.v3"
        or source.get("selection_status") != "pending"
        or _normalize_sha256(source_selected.get("sha256")) != selected_hash
        or _normalize_sha256(receipt.get("selected_sequence_sha256"))
        != selected_hash
    ):
        raise ValueError("approval_receipt_selected_sequence_conflict")
    requested_target = str(identity.get("requested_target") or "")
    if (
        not requested_target
        or str(source.get("requested_target") or "") != requested_target
        or str(receipt.get("requested_target") or "") != requested_target
    ):
        raise ValueError("approval_receipt_requested_target_conflict")
    source_info = identity.get("source")
    source_info = source_info if isinstance(source_info, dict) else {}
    source_pending_info = source.get("source")
    source_pending_info = (
        source_pending_info if isinstance(source_pending_info, dict) else {}
    )
    accession = str(
        source_info.get("accession_version") or source_info.get("accession") or ""
    )
    pending_accession = str(
        source_pending_info.get("accession_version")
        or source_pending_info.get("accession")
        or ""
    )
    if not accession or pending_accession != accession or str(
        receipt.get("source_accession") or ""
    ) != accession:
        raise ValueError("approval_receipt_source_accession_conflict")
    for field in ("review_response_sha256", "review_binding_sha256"):
        if not re.fullmatch(r"[0-9a-f]{64}", _normalize_sha256(receipt.get(field))):
            raise ValueError(f"approval_receipt_{field}_invalid")
    return {
        "status": "verified",
        "path": receipt_path,
        "sha256": _file_sha256(receipt_path),
    }


def _accession_tokens(value: object) -> set[str]:
    """Return exact accession tokens without enabling substring matches."""

    raw = str(value or "").strip().lower()
    if not raw:
        return set()
    tokens = {raw}
    for token in re.split(r"[|,;\s]+", raw):
        if not token:
            continue
        tokens.add(token)
        if ":" in token:
            tokens.add(token.rsplit(":", 1)[-1])
    return tokens


def _sequence_from_json(value: object, accession: str = "") -> str:
    """Find a protein/DNA sequence in common search result JSON shapes."""
    preferred_keys = (
        "sequence",
        "protein_sequence",
        "nucleotide_sequence",
        "dna_sequence",
        "optimized_sequence",
    )
    if isinstance(value, dict):
        if accession:
            seen_accessions: set[str] = set()
            for key in (
                "accession_version",
                "accession",
                "source_accession",
                "id",
                "candidate_id",
            ):
                seen_accessions.update(_accession_tokens(value.get(key)))
            if seen_accessions and not (
                _accession_tokens(accession) & seen_accessions
            ):
                # Keep walking nested values; this record itself is not the selected one.
                pass
            else:
                for key in preferred_keys:
                    candidate = value.get(key)
                    if _looks_like_sequence(candidate):
                        return re.sub(r"\s+", "", str(candidate)).upper()
        else:
            for key in preferred_keys:
                candidate = value.get(key)
                if _looks_like_sequence(candidate):
                    return re.sub(r"\s+", "", str(candidate)).upper()
        for item in value.values():
            found = _sequence_from_json(item, accession=accession)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _sequence_from_json(item, accession=accession)
            if found:
                return found
    return ""


def _apply_mutations(sequence: str, mutations: list[str] | None) -> str:
    if not sequence or not mutations:
        return sequence
    seq = list(sequence.upper())
    for mutation in mutations:
        match = re.fullmatch(r"([A-Z*])(\d+)([A-Z*])", str(mutation).strip().upper())
        if not match:
            raise ValueError(f"invalid_mutation_notation:{mutation}")
        old, pos_text, new = match.groups()
        idx = int(pos_text) - 1
        if not 0 <= idx < len(seq):
            raise ValueError(f"mutation_out_of_range:{mutation}")
        observed = seq[idx]
        if observed != old:
            raise ValueError(
                f"mutation_source_mismatch:{mutation}:observed_{observed}"
            )
        seq[idx] = new
    return "".join(seq)


def _identity_expected_facts(identity: dict) -> tuple[int | None, str]:
    selected = identity.get("selected_sequence")
    selected = selected if isinstance(selected, dict) else {}
    length_value = selected.get("length")
    if length_value in (None, ""):
        length_value = identity.get("sequence_length")
    try:
        expected_length = int(length_value) if length_value not in (None, "") else None
    except (TypeError, ValueError):
        raise ValueError(f"identity_invalid_sequence_length:{length_value}") from None
    expected_hash = _normalize_sha256(
        selected.get("sha256")
        or identity.get("sequence_sha256")
        or identity.get("sequence_checksum")
    )
    return expected_length, expected_hash


def _validate_identity_sequence(identity: dict, sequence: str) -> str:
    normalized = _normalize_sequence(sequence)
    selected = identity.get("selected_sequence")
    selected = selected if isinstance(selected, dict) else {}
    source = identity.get("source")
    source = source if isinstance(source, dict) else {}
    derivation = identity.get("derivation")
    derivation = derivation if isinstance(derivation, dict) else {}
    role = str(selected.get("role") or "").lower()
    kind = str(selected.get("kind") or "").lower()
    record_role = str(source.get("record_role") or identity.get("record_role") or "").lower()
    if identity.get("schema_version") == "sequence_identity.v3":
        selection_status = str(identity.get("selection_status") or "pending").lower()
        if selection_status not in {"approved", "not_required"}:
            raise ValueError(
                f"identity_selection_not_approved:{selection_status or 'missing'}"
            )
        if role == "protein" and kind != "protein":
            raise ValueError("identity_kind_role_conflict:protein_role_requires_protein")
        if role in {"cds", "optimized_sequence"} and kind != "dna":
            raise ValueError(f"identity_kind_role_conflict:{role}_requires_dna")
        if identity.get("requires_sequence_confirmation") is True:
            raise ValueError("identity_sequence_confirmation_still_required")
    extracted_feature = bool(
        derivation.get("kind") == "extract_feature"
        and str(derivation.get("location") or "").strip()
    )
    if role == "whole_record" or (
        record_role == "whole_record"
        and (role != "cds" or not extracted_feature)
    ):
        raise ValueError(
            "identity_whole_record_requires_cds_extraction_before_optimization"
        )

    expected_length, expected_hash = _identity_expected_facts(identity)
    if expected_length is not None and len(normalized) != expected_length:
        raise ValueError(
            f"identity_length_conflict:expected_{expected_length}:observed_{len(normalized)}"
        )
    observed_hash = _normalize_sha256(_sequence_sha256(normalized))
    if expected_hash and expected_hash != observed_hash:
        raise ValueError(
            f"identity_sha256_conflict:expected_{expected_hash}:observed_{observed_hash}"
        )
    return normalized


def _identity_input_binding(input_val: str) -> dict:
    """Bind an optimization report to the exact approved V3 identity input."""

    if not os.path.isfile(input_val) or not input_val.lower().endswith(".json"):
        return {}
    try:
        payload = _strict_json_load(input_val)
    except Exception:
        return {}
    if not isinstance(payload, dict) or payload.get("schema_version") != "sequence_identity.v3":
        return {}
    selected = payload.get("selected_sequence")
    selected = selected if isinstance(selected, dict) else {}
    source = payload.get("source")
    source = source if isinstance(source, dict) else {}
    approval_receipt = _verify_identity_approval_receipt(input_val, payload)
    return {
        "schema_version": "dnachisel.identity_binding.v1",
        "identity_path": os.path.abspath(input_val),
        "identity_artifact_sha256": _file_sha256(input_val),
        "requested_target": payload.get("requested_target"),
        "selection_status": payload.get("selection_status"),
        "requires_sequence_confirmation": payload.get("requires_sequence_confirmation"),
        "selected_sequence_kind": selected.get("kind"),
        "selected_sequence_role": selected.get("role"),
        "selected_sequence_sha256": (
            "sha256:" + _normalize_sha256(selected.get("sha256"))
            if _normalize_sha256(selected.get("sha256"))
            else ""
        ),
        "source_accession": source.get("accession_version") or source.get("accession"),
        "approval_receipt": approval_receipt or None,
    }


def _identity_candidate_sequence(identity: dict, sequence: str, *, source_record: bool) -> str:
    """Resolve mutations once, then verify the selected identity facts."""

    normalized = _normalize_sequence(sequence)
    _, expected_hash = _identity_expected_facts(identity)
    if expected_hash and _normalize_sha256(_sequence_sha256(normalized)) == expected_hash:
        return _validate_identity_sequence(identity, normalized)
    derivation = identity.get("derivation")
    derivation = derivation if isinstance(derivation, dict) else {}
    if source_record and derivation.get("kind") == "extract_feature":
        try:
            expected_parent_length = int(derivation.get("parent_length"))
        except (TypeError, ValueError):
            raise ValueError("identity_derivation_parent_length_invalid") from None
        if len(normalized) != expected_parent_length:
            raise ValueError(
                "identity_derivation_parent_length_conflict:"
                f"expected_{expected_parent_length}:observed_{len(normalized)}"
            )
        expected_parent_hash = _normalize_sha256(derivation.get("parent_sha256"))
        if not re.fullmatch(r"[0-9a-f]{64}", expected_parent_hash):
            raise ValueError("identity_derivation_parent_sha256_invalid")
        observed_parent_hash = _normalize_sha256(_sequence_sha256(normalized))
        if observed_parent_hash != expected_parent_hash:
            raise ValueError(
                "identity_derivation_parent_sha256_conflict:"
                f"expected_{expected_parent_hash}:observed_{observed_parent_hash}"
            )
        try:
            normalized = extract_insdc_location(
                normalized,
                str(derivation.get("location") or ""),
            )
        except ValueError as exc:
            raise ValueError(f"identity_derivation_location_invalid:{exc}") from exc
    if source_record and identity.get("mutations_applied"):
        normalized = _apply_mutations(normalized, identity.get("mutations_applied"))
    return _validate_identity_sequence(identity, normalized)


def _parse_fasta(path: str) -> list[tuple[str, str]]:
    records: list[tuple[str, str]] = []
    header = ""
    parts: list[str] = []
    with open(path, encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith(">"):
                if header and parts:
                    records.append((header, _normalize_sequence("".join(parts))))
                header = line[1:].strip()
                parts = []
            else:
                parts.append(line)
    if header and parts:
        records.append((header, _normalize_sequence("".join(parts))))
    return records


def _sequence_from_fasta(path: str, accession: str = "") -> str:
    records = _parse_fasta(path)
    if accession:
        matches = [
            sequence
            for header, sequence in records
            if _accession_tokens(accession) & _accession_tokens(header)
        ]
        if len(matches) > 1:
            raise ValueError("selected_fasta_record_ambiguous")
        return matches[0] if matches else ""
    if len(records) == 1:
        return records[0][1]
    return ""


def _sequence_from_identity_json(path: str, identity: dict) -> str:
    source = identity.get("source")
    source = source if isinstance(source, dict) else {}
    accession = str(source.get("accession_version") or source.get("accession") or identity.get("source_accession") or "").strip()
    direct = _sequence_from_json(identity, accession=accession)
    if direct:
        return _identity_candidate_sequence(identity, direct, source_record=False)

    search_dir = os.path.dirname(os.path.abspath(path)) or "."
    target_slug = _slugify(
        identity.get("requested_target")
        or identity.get("requested_variant")
        or identity.get("source_accession")
    )
    identity_filename = os.path.basename(path)
    artifact_slug = ""
    for suffix in ("_sequence_identity_approved.json", "_sequence_identity.json"):
        if identity_filename.endswith(suffix):
            artifact_slug = identity_filename[: -len(suffix)]
            break
    fasta_patterns = []
    # The multi-source identity resolver writes the exact, reviewable sequence
    # to ``{gene_slug}_reference.fasta``.  Derive gene_slug from the identity
    # artifact name first: requested_target is display text and need not slugify
    # to the resolver's explicit --gene-slug value.
    for slug in dict.fromkeys(filter(None, (artifact_slug, target_slug))):
        fasta_patterns.extend(
            [
                os.path.join(search_dir, f"{slug}_sequences_selected.fasta"),
                os.path.join(search_dir, f"{slug}_reference.fasta"),
            ]
        )
    fasta_patterns.extend([
        os.path.join(search_dir, "sequences_selected.fasta"),
        os.path.join(search_dir, "*_sequences_selected.fasta"),
    ])
    seen: set[str] = set()
    for pattern in fasta_patterns:
        for candidate_path in sorted(glob.glob(pattern)):
            if candidate_path in seen:
                continue
            seen.add(candidate_path)
            try:
                sequence = _sequence_from_fasta(candidate_path, accession=accession)
            except Exception:
                continue
            if sequence:
                return _identity_candidate_sequence(identity, sequence, source_record=False)

    sibling_patterns = [
        os.path.join(search_dir, f"{target_slug}_uniprot_results.json"),
        os.path.join(search_dir, f"{target_slug}_ncbi_nucleotide_results.json"),
        os.path.join(search_dir, f"{target_slug}_ena_nucleotide_results.json"),
        os.path.join(search_dir, "uniprot_results.json"),
        os.path.join(search_dir, "*_uniprot_results.json"),
        os.path.join(search_dir, "*_ncbi_nucleotide_results.json"),
        os.path.join(search_dir, "*_ena_nucleotide_results.json"),
    ]
    for pattern in sibling_patterns:
        for candidate_path in sorted(glob.glob(pattern)):
            if candidate_path in seen:
                continue
            seen.add(candidate_path)
            try:
                with open(candidate_path, encoding="utf-8") as f:
                    payload = json.load(f)
            except Exception:
                continue
            sequence = _sequence_from_json(payload, accession=accession)
            if sequence:
                return _identity_candidate_sequence(identity, sequence, source_record=True)
    return ""


def read_sequences(input_val: str) -> dict:
    """Read sequences from FASTA/JSON files or treat as a raw sequence string."""
    if os.path.isfile(input_val):
        if input_val.lower().endswith(".json"):
            try:
                payload = _strict_json_load(input_val)
            except Exception as exc:
                raise ValueError(f"identity_json_invalid:{exc}") from exc
            if isinstance(payload, dict):
                _verify_identity_approval_receipt(input_val, payload)
                sequence = _sequence_from_identity_json(input_val, payload)
                if sequence:
                    seq_id = _slugify(
                        payload.get("requested_target")
                        or payload.get("requested_variant")
                        or payload.get("source_accession")
                    )
                    return {seq_id: sequence}

        sequences = {}
        try:
            from Bio import SeqIO
            with open(input_val, "r") as f:
                for record in SeqIO.parse(f, "fasta"):
                    sequences[record.id] = str(record.seq)
        except Exception:
            return {}
        return sequences
    else:
        # Treat as raw DNA sequence
        clean = input_val.strip().upper()
        if all(c in "ATCGN" for c in clean) and len(clean) >= 3:
            return {"input_sequence": clean}
        return {"input_sequence": input_val.strip()}


def _is_protein(sequence: str) -> bool:
    """Detect if sequence is protein (amino acids) rather than DNA."""
    dna_chars = set("ATCGN")
    upper = sequence.upper()
    non_dna = sum(1 for c in upper if c not in dna_chars)
    return non_dna > len(upper) * 0.1  # >10% non-DNA chars → protein


def _reverse_translate(protein_seq: str, organism: str) -> str:
    """Reverse-translate protein sequence to DNA using BioPython codon table."""
    from Bio.Data import CodonTable
    # Use standard codon table, pick most frequent codon per amino acid
    # This gives a starting point for DNAChisel to optimize
    table = CodonTable.unambiguous_dna_by_name["Standard"]
    reverse_table = {}
    for codon, aa in table.forward_table.items():
        if aa not in reverse_table:
            reverse_table[aa] = codon
    reverse_table["*"] = "TAA"  # stop codon

    dna = []
    for aa in protein_seq.upper():
        if aa in reverse_table:
            dna.append(reverse_table[aa])
        elif aa == "*":
            dna.append("TAA")
        else:
            dna.append("NNN")  # unknown
    return "".join(dna)


def _auto_translate_if_protein(sequences: dict, organism: str) -> dict:
    """If sequences are protein, reverse-translate them to DNA."""
    result = {}
    for seq_id, seq in sequences.items():
        if _is_protein(seq):
            dna = _reverse_translate(seq, organism)
            result[seq_id] = dna
        else:
            result[seq_id] = seq
    return result


def _protein_to_dna_derivation(
    source_sequence: str,
    dna_sequence: str,
    *,
    organism: str,
) -> dict | None:
    """Describe the exact protein→DNA edge consumed by optimization.

    A protein identity is not itself a DNA-design input.  When this script
    reverse-translates one, the optimization JSON becomes the explicit
    derivation artifact: it binds the approved protein hash to the derived DNA
    hash, length, host, and deterministic translation method.  DNA inputs have
    no such edge and therefore return ``None``.
    """

    if not _is_protein(source_sequence):
        return None
    normalized_source = _normalize_sequence(source_sequence)
    normalized_dna = _normalize_sequence(dna_sequence)
    return {
        "schema_version": "protein_to_dna_derivation.v1",
        "kind": "reverse_translation",
        "method": "standard_codon_table_first_codon.v1",
        "organism": organism,
        "source_protein_length": len(normalized_source),
        "source_protein_sha256": _sequence_sha256(normalized_source),
        "derived_dna_length": len(normalized_dna),
        "derived_dna_sha256": _sequence_sha256(normalized_dna),
    }


def _max_homopolymer_run(seq: str) -> int:
    """Longest single-base run in `seq` (e.g. GGGG -> 4). 0 for empty."""
    if not seq:
        return 0
    best = run = 1
    for i in range(1, len(seq)):
        if seq[i] == seq[i - 1]:
            run += 1
            if run > best:
                best = run
        else:
            run = 1
    return best


def optimize_one(seq_id: str, sequence: str, organism: str,
                 gc_min: float, gc_max: float, gc_window: int,
                 avoid_enzymes: list[str] | None = None,
                 homopolymer_len: int = 6) -> dict:
    """Optimize a single DNA sequence with graceful constraint degradation.

    Hard biological constraints (translation invariance + restriction-site
    removal, e.g. BsaI/BpiI) are ALWAYS enforced. The soft/tunable constraints
    (homopolymer avoidance, then GC-window) are relaxed one at a time only when
    the solver cannot satisfy the full set, so a single hard-to-solve sequence
    degrades to a clear per-sequence status instead of failing the whole batch.
    """
    from dnachisel import (
        DnaOptimizationProblem,
        AvoidPattern,
        EnforceGCContent,
        EnforceTranslation,
        CodonOptimize,
        Location,
    )

    seq_len = len(sequence)
    full_loc = Location(0, seq_len)
    enzymes = avoid_enzymes or ["BsaI_site", "BbsI_site", "BpiI_site", "BsmBI_site"]

    def _hard_constraints() -> list:
        # Translation + enzyme-site removal: never relaxed.
        cons = [EnforceTranslation(location=full_loc)]
        for enz in enzymes:
            cons.append(AvoidPattern(enz, location=full_loc))
        return cons

    def _build(include_gc: bool, include_homopolymer: bool) -> list:
        cons = _hard_constraints()
        if include_gc:
            cons.append(
                EnforceGCContent(
                    mini=gc_min, maxi=gc_max,
                    window=min(gc_window, seq_len) or seq_len, location=full_loc,
                )
            )
        if include_homopolymer and homopolymer_len > 0:
            for base in "ATGC":
                cons.append(AvoidPattern(pattern=base * homopolymer_len, location=full_loc))
        return cons

    # Relaxation ladder: try the full constraint set first, then drop the
    # homopolymer guard, then the GC-window guard. Hard constraints stay in
    # every attempt, so a returned sequence always preserves translation and
    # has the target enzyme sites removed.
    attempts = [
        {"include_gc": True, "include_homopolymer": True, "relaxed": []},
        {"include_gc": True, "include_homopolymer": False, "relaxed": ["homopolymer"]},
        {"include_gc": False, "include_homopolymer": False, "relaxed": ["homopolymer", "gc_content"]},
    ]

    last_error = ""
    for attempt in attempts:
        # Homopolymer relaxation only matters when it was actually requested.
        if "homopolymer" in attempt["relaxed"] and homopolymer_len <= 0:
            continue
        try:
            problem = DnaOptimizationProblem(
                sequence=sequence,
                constraints=_build(attempt["include_gc"], attempt["include_homopolymer"]),
                objectives=[CodonOptimize(species=organism)],
            )
            problem.resolve_constraints()
            problem.optimize()
            passed = problem.all_constraints_pass()
            opt_seq = problem.sequence
        except Exception as e:  # noqa: BLE001 — solver failure for THIS attempt only
            last_error = str(e)
            continue

        if not passed:
            # Hard constraints unsatisfiable even at this relaxation level; keep degrading.
            last_error = "Constraints not satisfied after solve"
            continue

        gc = (opt_seq.count("G") + opt_seq.count("C")) / len(opt_seq) if opt_seq else 0
        relaxed = list(attempt["relaxed"])
        warnings: list[str] = []
        max_run = _max_homopolymer_run(opt_seq)
        if "homopolymer" in relaxed and homopolymer_len > 0:
            warnings.append(
                f"homopolymer_constraint_relaxed:max_run_{max_run}"
                f"(target_max_{homopolymer_len - 1})"
            )
        if "gc_content" in relaxed:
            warnings.append(
                f"gc_window_constraint_relaxed:gc_{round(gc, 4)}"
                f"(target_{gc_min}-{gc_max})"
            )

        status = "optimized" if not relaxed else "optimized_with_relaxation"
        return {
            "id": seq_id,
            "status": status,
            "original_length": len(sequence),
            "optimized_length": len(opt_seq),
            "gc_content": round(gc, 4),
            "constraints_passed": True,
            "hard_constraints_enforced": ["EnforceTranslation"] + [f"AvoidPattern:{e}" for e in enzymes],
            "relaxed_constraints": relaxed,
            "max_homopolymer_run": max_run,
            "warnings": warnings,
            "optimized_sequence": opt_seq,
            "error": None,
        }

    # Every relaxation level failed (even translation + enzyme removal alone):
    # this is a genuine per-sequence failure, but it must not abort the batch.
    return {
        "id": seq_id,
        "status": "failed",
        "original_length": len(sequence),
        "optimized_length": 0,
        "gc_content": 0,
        "constraints_passed": False,
        "hard_constraints_enforced": [],
        "relaxed_constraints": [],
        "max_homopolymer_run": 0,
        "warnings": [],
        "optimized_sequence": "",
        "error": last_error or "Optimization failed for this sequence",
    }


def main():
    parser = argparse.ArgumentParser(
        description="Codon optimization with DNAChisel",
        allow_abbrev=False,
    )
    parser.add_argument("--input", required=True, help="DNA sequence or FASTA file path")
    parser.add_argument(
        "--organism",
        required=True,
        help="Explicitly confirmed target organism for the codon table (no default)",
    )
    parser.add_argument("--gc-min", type=float, default=0.3, help="Min GC content (default: 0.3)")
    parser.add_argument("--gc-max", type=float, default=0.7, help="Max GC content (default: 0.7)")
    parser.add_argument("--gc-window", type=int, default=100, help="GC window size in bp (default: 100)")
    parser.add_argument("--output", default="", help="Output FASTA file path (optional)")
    parser.add_argument(
        "--report",
        default="",
        help="Optional compatibility JSON report path; same compact summary as stdout.",
    )
    parser.add_argument("--avoid-enzymes", default="", help="Comma-separated enzyme sites to avoid (default: BsaI,BbsI,BpiI,BsmBI)")
    parser.add_argument("--homopolymer", type=int, default=6, help="Max homopolymer length to avoid (default: 6, 0 to disable)")
    parser.add_argument(
        "--seed",
        type=_parse_random_seed,
        default=_DEFAULT_RANDOM_SEED,
        help=(
            "NumPy/DNAChisel random seed for reproducible optimization "
            f"(default: {_DEFAULT_RANDOM_SEED})"
        ),
    )
    args = parser.parse_args()

    try:
        output_file, json_output_file = _prepare_output_paths(
            args.input,
            args.output,
            args.report,
        )
    except OutputPathPreflightError as exc:
        print(json.dumps({
            "status": "error",
            "error_type": exc.error_type,
            "error": str(exc),
            **exc.details,
            "retryable": True,
            "fallback_allowed": False,
            "output_files": {},
            "total_sequences": 0,
            "optimized_count": 0,
            "failed_count": 0,
            "results": [],
        }, ensure_ascii=False))
        sys.exit(2)

    _check_deps()
    seed_source = (
        "explicit_cli"
        if any(
            token == "--seed" or token.startswith("--seed=")
            for token in sys.argv[1:]
        )
        else "default_cli"
    )
    reproducibility = _seed_optimizer_rng(args.seed, source=seed_source)

    try:
        sequences = read_sequences(args.input)
        identity_binding = _identity_input_binding(args.input)
    except ValueError as exc:
        print(json.dumps({
            "status": "error",
            "error_type": "sequence_identity_conflict",
            "error": str(exc),
            "total_sequences": 0,
            "optimized_count": 0,
            "failed_count": 0,
            "results": [],
        }, ensure_ascii=False))
        sys.exit(1)
    if not sequences:
        # No input sequences → this is NOT a crash, it's a missing-input gate.
        # Return requires_input (exit 0) so the executor surfaces a
        # tool_requires_input review asking the user to paste/upload the
        # sequences, instead of a raw error or (worse) a false "done".
        print(json.dumps({
            "status": "requires_input",
            "error": f"No input sequence was found for optimization ({args.input}). Codon optimization requires the target DNA or protein sequence first.",
            "required_inputs": ["target DNA/protein sequence (FASTA) — paste or upload the sequence to assemble"],
            "total_sequences": 0, "optimized_count": 0, "failed_count": 0, "results": [],
        }, ensure_ascii=False))
        sys.exit(0)

    # Preserve the source facts before an optional protein -> DNA derivation.
    source_sequences = dict(sequences)
    sequences = _auto_translate_if_protein(sequences, args.organism)

    results = []
    for seq_id, seq in sequences.items():
        # Adjust gc_window if sequence is shorter than default window
        gc_window = min(args.gc_window, len(seq))
        avoid_enzymes = [e.strip() + "_site" if not e.strip().endswith("_site") else e.strip()
                         for e in args.avoid_enzymes.split(",") if e.strip()] or None
        r = optimize_one(seq_id, seq, args.organism, args.gc_min, args.gc_max, gc_window,
                         avoid_enzymes=avoid_enzymes, homopolymer_len=args.homopolymer)
        source_sequence = source_sequences[seq_id]
        r["source_sequence_kind"] = "protein" if _is_protein(source_sequence) else "dna"
        r["source_sequence_length"] = len(_normalize_sequence(source_sequence))
        r["source_sequence_sha256"] = _sequence_sha256(source_sequence)
        r["input_sequence_sha256"] = _sequence_sha256(seq)
        r["protein_to_dna_derivation"] = _protein_to_dna_derivation(
            source_sequence,
            seq,
            organism=args.organism,
        )
        r["output_sequence_sha256"] = (
            _sequence_sha256(r["optimized_sequence"])
            if r.get("optimized_sequence")
            else ""
        )
        results.append(r)

    optimized_count = sum(1 for r in results if r["constraints_passed"])
    failed_count = len(results) - optimized_count
    relaxed_count = sum(1 for r in results if r.get("relaxed_constraints"))

    # Write output FASTA if requested
    if output_file:
        os.makedirs(os.path.dirname(output_file) or ".", exist_ok=True)
        with open(output_file, "w") as f:
            for r in results:
                if r["constraints_passed"] and r["optimized_sequence"]:
                    f.write(f">{r['id']}\n{r['optimized_sequence']}\n")

    # Also write full JSON results alongside FASTA
    if json_output_file:
        full_output = {
            "schema_version": "dnachisel_optimization.v2",
            "total_sequences": len(results),
            "optimized_count": optimized_count,
            "failed_count": failed_count,
            "relaxed_count": relaxed_count,
            "organism": args.organism,
            "organism_source": "explicit_cli",
            "reproducibility": reproducibility,
            "identity_binding": identity_binding or None,
            "results": results,
            "sequence_lineage": [
                {
                    "id": result["id"],
                    "source_sequence_kind": result["source_sequence_kind"],
                    "source_sequence_sha256": result["source_sequence_sha256"],
                    "input_sequence_sha256": result["input_sequence_sha256"],
                    "output_sequence_sha256": result["output_sequence_sha256"],
                    "identity_selected_sequence_sha256": identity_binding.get(
                        "selected_sequence_sha256"
                    ),
                    "protein_to_dna_derivation": result.get(
                        "protein_to_dna_derivation"
                    ),
                }
                for result in results
            ],
            "output_file": output_file,
        }
        with open(json_output_file, "w") as f:
            json.dump(full_output, f, ensure_ascii=False, indent=2)

    # Stdout: compact summary (<2KB) — no full sequences
    brief_results = []
    for r in results:
        brief_results.append({
            "id": r["id"],
            "status": r.get("status"),
            "original_length": r["original_length"],
            "optimized_length": r["optimized_length"],
            "gc_content": r["gc_content"],
            "constraints_passed": r["constraints_passed"],
            "relaxed_constraints": r.get("relaxed_constraints") or [],
            "warnings": r.get("warnings") or [],
            "source_sequence_kind": r.get("source_sequence_kind"),
            "source_sequence_sha256": r.get("source_sequence_sha256"),
            "input_sequence_sha256": r.get("input_sequence_sha256"),
            "output_sequence_sha256": r.get("output_sequence_sha256"),
            "protein_to_dna_derivation": r.get("protein_to_dna_derivation"),
            "error": r.get("error"),
        })

    output_files = {}
    if output_file:
        output_files["fasta"] = output_file
    if json_output_file:
        output_files["json"] = json_output_file
    if args.report:
        output_files["report"] = args.report

    summary = {
        "status": "success" if optimized_count > 0 else "error",
        "summary": (
            f"Optimized {optimized_count}/{len(results)} sequences for {args.organism}"
            + (f" ({relaxed_count} needed soft-constraint relaxation)" if relaxed_count else "")
        ),
        "output_files": output_files,
        "metrics": {
            "total_sequences": len(results),
            "optimized_count": optimized_count,
            "failed_count": failed_count,
            "relaxed_count": relaxed_count,
        },
        "organism": args.organism,
        "organism_source": "explicit_cli",
        "reproducibility": reproducibility,
        "sequence_lineage": [
            {
                "id": result["id"],
                "source_sequence_kind": result["source_sequence_kind"],
                "source_sequence_sha256": result["source_sequence_sha256"],
                "input_sequence_sha256": result["input_sequence_sha256"],
                "output_sequence_sha256": result["output_sequence_sha256"],
                "identity_selected_sequence_sha256": identity_binding.get(
                    "selected_sequence_sha256"
                ),
                "protein_to_dna_derivation": result.get(
                    "protein_to_dna_derivation"
                ),
            }
            for result in results
        ],
        "identity_binding": identity_binding or None,
        "results_brief": brief_results,
        "error": (
            None if optimized_count > 0
            else "No sequence could satisfy the hard constraints (translation + enzyme-site removal)"
        ),
    }

    # If no output file, include full results in stdout (backward compat)
    if not output_file:
        summary["results"] = results
        del summary["results_brief"]

    if args.report:
        os.makedirs(os.path.dirname(args.report) or ".", exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)

    # Declare the exact bytes that can cross a later expert-review boundary.
    # ``output_files`` is intentionally retained for CLI compatibility, but a
    # path without a digest is not approval evidence.  The single-sequence
    # digest binds the optimized FASTA to downstream frame/vector design.
    output_artifacts = []
    successful_results = [
        result
        for result in results
        if result.get("constraints_passed") and result.get("optimized_sequence")
    ]
    optimized_sequence_sha256 = (
        successful_results[0].get("output_sequence_sha256")
        if len(successful_results) == 1
        else ""
    )
    if output_file and os.path.isfile(output_file):
        optimized_fasta_artifact = {
            "role": "optimized_sequence",
            "path": os.path.abspath(output_file),
            "sha256": _file_sha256(output_file),
            "schema_version": "optimized_sequence_fasta.v1",
        }
        if optimized_sequence_sha256:
            optimized_fasta_artifact["sequence_sha256"] = optimized_sequence_sha256
            optimized_fasta_artifact["record_id"] = successful_results[0].get("id")
        output_artifacts.append(optimized_fasta_artifact)
    if json_output_file and os.path.isfile(json_output_file):
        output_artifacts.append({
            "role": "optimization_report",
            "path": os.path.abspath(json_output_file),
            "sha256": _file_sha256(json_output_file),
            "schema_version": "dnachisel_optimization.v2",
            **(
                {"sequence_sha256": optimized_sequence_sha256}
                if optimized_sequence_sha256
                else {}
            ),
        })
    if args.report and os.path.isfile(args.report):
        output_artifacts.append({
            "role": "optimization_summary",
            "path": os.path.abspath(args.report),
            "sha256": _file_sha256(args.report),
            "schema_version": "dnachisel_optimization_summary.v1",
            **(
                {"sequence_sha256": optimized_sequence_sha256}
                if optimized_sequence_sha256
                else {}
            ),
        })
    if output_artifacts:
        summary["output_artifacts"] = output_artifacts

    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
