#!/usr/bin/env python3
"""Validate PCA primer design results.

Usage:
    python validate_primers.py --input /path/to/primer_design.json
"""

import argparse
import csv
import hashlib
import json
import math
import os
import re
import sys
from pathlib import Path


_REVIEW_CONTRACT_PATH = Path(__file__).resolve().parent.parent / "contracts" / "review_interactions.v1.json"
_REVIEW_CONTRACT_RELATIVE_PATH = "skills/primerize-pca/contracts/review_interactions.v1.json"
_REVIEW_CONTRACT_ID = "primerize-pca.review-interactions.v1"


def _review_interaction():
    content = _REVIEW_CONTRACT_PATH.read_bytes()
    payload = json.loads(content.decode("utf-8"))
    interaction = (payload.get("interactions") or {}).get("design_complete")
    if (
        payload.get("schema_version") != "skill_interaction_contract.v1"
        or payload.get("contract_id") != _REVIEW_CONTRACT_ID
        or payload.get("owner_skill") != "primerize-pca"
        or not isinstance(interaction, dict)
        or interaction.get("kind") != "review"
        or interaction.get("review_type") != "assembly_review"
    ):
        raise ValueError("pca_review_contract_invalid")
    binding = {
        "schema_version": "skill_interaction_binding.v1",
        "contract_id": _REVIEW_CONTRACT_ID,
        "interaction_id": "design_complete",
        "owner_skill": "primerize-pca",
        "path": _REVIEW_CONTRACT_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
    }
    return interaction, binding


def _find_overlap(a, b, min_len=8):
    """Find overlap length between suffix of a and prefix of b."""
    a, b = a.upper(), b.upper()
    for i in range(min(len(a), len(b)), min_len - 1, -1):
        if a[-i:] == b[:i]:
            return i
    return 0


def _revcomp(seq):
    """Reverse complement of a DNA sequence."""
    comp = {"A": "T", "T": "A", "G": "C", "C": "G"}
    return "".join(comp.get(c, c) for c in reversed(seq.upper()))


def _normalize_sequence(value):
    return re.sub(r"\s+", "", str(value or "")).upper()


def _normalize_checksum(value):
    digest = str(value or "").strip().lower()
    if digest.startswith("sha256:"):
        digest = digest.split(":", 1)[1]
    return digest


def _sequence_checksum(sequence):
    return "sha256:" + hashlib.sha256(
        _normalize_sequence(sequence).encode("ascii")
    ).hexdigest()


def _file_checksum(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _primer_direction(primer):
    explicit = str(primer.get("direction") or "").strip().upper()
    if explicit in {"F", "FORWARD"}:
        return "F"
    if explicit in {"R", "REVERSE"}:
        return "R"
    name = str(primer.get("name") or "").strip().upper()
    match = re.search(r"(?:^|[-_])(\d+)([FR])$", name)
    return match.group(2) if match else ""


def _primer_set_checksum(primers):
    canonical = "".join(
        "\t".join(
            [
                str(index),
                str(primer.get("name") or ""),
                _primer_direction(primer),
                _normalize_sequence(primer.get("sequence") or ""),
            ]
        )
        + "\n"
        for index, primer in enumerate(primers, start=1)
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _largest_overlap(left, right, min_length=8):
    for length in range(min(len(left), len(right)), min_length - 1, -1):
        if left[-length:] == right[:length]:
            return length
    return 0


def _reconstruct_target(primers, expected_length=0):
    directions = [_primer_direction(primer) for primer in primers]
    if any(not direction for direction in directions):
        return {"status": "insufficient", "reason": "primer_direction_missing", "sequence": ""}
    oriented = [
        _normalize_sequence(
            primer.get("annealing_sequence") or primer.get("sequence") or ""
        )
        if direction == "F"
        else _revcomp(
            primer.get("annealing_sequence") or primer.get("sequence") or ""
        )
        for primer, direction in zip(primers, directions, strict=True)
    ]
    has_coordinates = all(
        isinstance(primer.get("target_start"), int)
        and isinstance(primer.get("target_end"), int)
        for primer in primers
    )
    if has_coordinates:
        canvas_length = expected_length or max(int(p["target_end"]) for p in primers)
        canvas = [None] * canvas_length
        for primer, segment in zip(primers, oriented, strict=True):
            start = int(primer["target_start"])
            end = int(primer["target_end"])
            if start < 0 or end > canvas_length or end - start != len(segment):
                return {"status": "conflict", "reason": "primer_coordinate_length_conflict", "sequence": ""}
            for offset, base in enumerate(segment, start=start):
                if canvas[offset] not in (None, base):
                    return {"status": "conflict", "reason": f"primer_base_conflict_at_{offset}", "sequence": ""}
                canvas[offset] = base
        if any(base is None for base in canvas):
            return {"status": "conflict", "reason": "primer_coverage_gap", "sequence": ""}
        reconstructed = "".join(canvas)
    else:
        reconstructed = oriented[0]
        for segment in oriented[1:]:
            overlap = _largest_overlap(reconstructed, segment)
            if not overlap:
                return {"status": "conflict", "reason": "adjacent_oriented_oligos_do_not_overlap", "sequence": ""}
            reconstructed += segment[overlap:]
    if expected_length and len(reconstructed) != expected_length:
        return {
            "status": "conflict",
            "reason": f"reconstructed_length_{len(reconstructed)}_does_not_match_expected_{expected_length}",
            "sequence": reconstructed,
        }
    return {"status": "verified", "reason": "ordered_oligos_reconstruct_target", "sequence": reconstructed}


def _load_reference_sequence(value):
    if not value:
        return ""
    try:
        with open(value, encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        text = str(value)
    parts = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith(">")]
    return _normalize_sequence("".join(parts))


def _find_target_reverse_complement_overlap(a, b, min_len=8):
    """Find intended PCA overlap between suffix of a and prefix of reverse-complement(b)."""
    return _find_overlap(a, _revcomp(b), min_len=min_len)


def _find_source_reverse_complement_overlap(a, b, min_len=8):
    """Find intended PCA overlap between suffix of reverse-complement(a) and prefix of b."""
    return _find_overlap(_revcomp(a), b, min_len=min_len)


def _adjacent_overlap(a, b, min_len=8):
    """Return the strongest intended overlap for neighboring PCA primers."""
    candidates = [
        (_find_overlap(a, b, min_len=min_len), "same_orientation"),
        (_find_target_reverse_complement_overlap(a, b, min_len=min_len), "target_reverse_complement"),
        (_find_source_reverse_complement_overlap(a, b, min_len=min_len), "source_reverse_complement"),
    ]
    length, orientation = max(candidates, key=lambda item: item[0])
    return length, orientation if length else "none"


def _trim_intended_overlap(a, b, ov, orientation):
    """Remove expected adjacent PCA overlap before dimer-risk checks."""
    if ov <= 0:
        return a, b
    if orientation == "target_reverse_complement":
        return a[:-ov], b[:-ov]
    if orientation == "source_reverse_complement":
        return a[ov:], b[ov:]
    return a[:-ov], b[ov:]


def _orientation_counter():
    return {
        "same_orientation": 0,
        "target_reverse_complement": 0,
        "source_reverse_complement": 0,
    }


def _format_orientation_counts(counts):
    return {name: count for name, count in counts.items() if count}


def _max_complement_length(a, b):
    """Find the longest complementary stretch between a and reverse complement of b."""
    rc_b = _revcomp(b)
    a = a.upper()
    best = 0
    for i in range(len(a)):
        for j in range(len(rc_b)):
            k = 0
            while i + k < len(a) and j + k < len(rc_b) and a[i + k] == rc_b[j + k]:
                k += 1
            if k > best:
                best = k
    return best


def _hamming(a, b):
    """Hamming distance over the shorter length."""
    a, b = a.upper(), b.upper()
    n = min(len(a), len(b))
    return sum(a[i] != b[i] for i in range(n))


def _as_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _load_csv_design(path):
    primers = []
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            sequence = (row.get("sequence") or "").strip().upper()
            length = _as_int(row.get("length"), len(sequence))
            gc = _as_float(row.get("gc"), 0.0)
            if gc > 1.0:
                gc = gc / 100.0
            primers.append({
                "name": row.get("name") or f"P{len(primers) + 1}",
                "sequence": sequence,
                "length": length,
                "tm": _as_float(row.get("tm"), 0.0),
                "gc": gc,
            })
    return {
        "primers": primers,
        "gene_length": sum(p["length"] for p in primers),
        "source_format": "csv",
    }


def _load_design(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return _load_csv_design(path)


def _vector_homology_binding_check(data, primers, design_path, primer_set_sha256):
    provenance = data.get("provenance") or {}
    reference = provenance.get("vector_homology_junction")
    if not reference:
        construct_intent = data.get("construct_intent") or {}
        assembly_mode = str(
            data.get("assembly_mode")
            or (
                construct_intent.get("mode")
                if isinstance(construct_intent, dict)
                else ""
            )
            or "unknown"
        ).strip()
        vector_cloning = assembly_mode == "vector_cloning"
        return {
            "name": "vector_homology_binding",
            "pass": not vector_cloning,
            "severity": "error" if vector_cloning else "warning",
            "message": (
                "Vector-cloning design is missing hash-bound homology-junction provenance"
                if vector_cloning
                else "No vector homology tails requested for this primer design"
            ),
            "value": "missing" if vector_cloning else "not_requested",
            "threshold": "required only for a vector-cloning design",
        }
    if not isinstance(reference, dict):
        error = "vector junction provenance is not an object"
    else:
        raw_path = str(reference.get("path") or "")
        path = raw_path if os.path.isabs(raw_path) else os.path.join(
            os.path.dirname(os.path.abspath(design_path)), raw_path
        )
        try:
            with open(path, encoding="utf-8") as handle:
                junction = json.load(handle)
            expected_file_hash = _normalize_checksum(reference.get("sha256"))
            if not expected_file_hash or _normalize_checksum(_file_checksum(path)) != expected_file_hash:
                raise ValueError("junction artifact sha256 mismatch")
            junction_schema = str(junction.get("schema_version") or "")
            if junction_schema not in {
                "vector_homology_junction.v1",
                "vector_homology_junction.v2",
            }:
                raise ValueError("junction schema is unsupported")
            arms = junction.get("homology_arms") or {}
            left = _normalize_sequence((arms.get("left") or {}).get("sequence"))
            right = _normalize_sequence((arms.get("right") or {}).get("sequence"))
            first = primers[0]
            last = primers[-1]
            right_tail = _revcomp(right)
            binding = junction.get("primer_binding") or {}
            common_conflict = (
                len(primers) < 2
                or not 15 <= len(left) <= 20
                or not 15 <= len(right) <= 20
                or _primer_direction(first) != "F"
                or _primer_direction(last) != "R"
                or _normalize_checksum(binding.get("primer_set_sha256"))
                != _normalize_checksum(primer_set_sha256)
                or str((binding.get("first") or {}).get("name") or "")
                != str(first.get("name") or "")
                or str((binding.get("last") or {}).get("name") or "")
                != str(last.get("name") or "")
                or _normalize_checksum(
                    (binding.get("first") or {}).get("sequence_sha256")
                )
                != _normalize_checksum(_sequence_checksum(first.get("sequence")))
                or _normalize_checksum(
                    (binding.get("last") or {}).get("sequence_sha256")
                )
                != _normalize_checksum(_sequence_checksum(last.get("sequence")))
            )
            if junction_schema == "vector_homology_junction.v1":
                if (
                    common_conflict
                    or not _normalize_sequence(first.get("sequence")).startswith(left)
                    or not _normalize_sequence(last.get("sequence")).startswith(right_tail)
                    or _normalize_sequence(first.get("annealing_sequence"))
                    != _normalize_sequence(first.get("sequence"))[len(left) :]
                    or _normalize_sequence(last.get("annealing_sequence"))
                    != _normalize_sequence(last.get("sequence"))[len(right_tail) :]
                ):
                    raise ValueError("terminal primer tail/binding mismatch")
            else:
                assembly_target = data.get("assembly_target") or {}
                core_insert = data.get("core_insert") or {}
                junction_target = junction.get("assembly_target") or {}
                target_length = _as_int(assembly_target.get("length_bp"), 0)
                target_hash = _normalize_checksum(
                    assembly_target.get("sequence_sha256")
                )
                core_start = _as_int(core_insert.get("target_start_0_based"), -1)
                core_end = _as_int(core_insert.get("target_end_0_based"), -1)
                reconstruction = _reconstruct_target(
                    primers,
                    expected_length=target_length,
                )
                reconstructed = _normalize_sequence(reconstruction.get("sequence"))
                core = reconstructed[core_start:core_end] if core_start >= 0 else ""
                first_sequence = _normalize_sequence(first.get("sequence"))
                last_sequence = _normalize_sequence(last.get("sequence"))
                if (
                    common_conflict
                    or data.get("schema_version") != "primerize_pca.v2"
                    or binding.get("mode") != "target_encoded"
                    or assembly_target.get("scope") != "expected_post_pcr_insert"
                    or assembly_target.get("encoding_mode")
                    != "target_encoded_homology"
                    or reconstruction.get("status") != "verified"
                    or _normalize_checksum(_sequence_checksum(reconstructed))
                    != target_hash
                    or not reconstructed.startswith(left)
                    or not reconstructed.endswith(right)
                    or core_start != len(left)
                    or core_end != target_length - len(right)
                    or _normalize_checksum(_sequence_checksum(core))
                    != _normalize_checksum(core_insert.get("sequence_sha256"))
                    or _as_int(core_insert.get("length_bp"), 0) != len(core)
                    or _normalize_checksum(junction_target.get("sequence_sha256"))
                    != target_hash
                    or _as_int(junction_target.get("length_bp"), 0)
                    != target_length
                    or _normalize_checksum(binding.get("assembly_target_sha256"))
                    != target_hash
                    or _normalize_checksum(binding.get("core_insert_sha256"))
                    != _normalize_checksum(core_insert.get("sequence_sha256"))
                    or first.get("five_prime_tail") not in (None, "")
                    or last.get("five_prime_tail") not in (None, "")
                    or not first_sequence.startswith(left)
                    or not last_sequence.startswith(right_tail)
                    or first.get("target_start") != 0
                    or first.get("target_end") != len(first_sequence)
                    or last.get("target_start")
                    != target_length - len(last_sequence)
                    or last.get("target_end") != target_length
                    or first_sequence
                    != reconstructed[: len(first_sequence)]
                    or _revcomp(last_sequence)
                    != reconstructed[-len(last_sequence) :]
                ):
                    raise ValueError("target-encoded homology/core binding mismatch")
            error = ""
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            error = str(exc)
    return {
        "name": "vector_homology_binding",
        "pass": not error,
        "severity": "error",
        "message": (
            "Vector homology, core insert, physical target, and junction artifact are hash-bound"
            if not error
            else f"Vector homology binding conflict: {error}"
        ),
        "value": "verified" if not error else error,
        "threshold": (
            "exact junction file hash, full-target reconstruction, core/arm "
            "checksums, terminal primer names/sequences, and primer-set hash"
        ),
    }


def main():
    parser = argparse.ArgumentParser(description="Validate PCA primer design results")
    parser.add_argument("--input", required=True, help="Primer design JSON or primers CSV (absolute path)")
    parser.add_argument(
        "--design-json",
        default="",
        help="Compatibility argument: explicit primer design JSON when --input is a primers CSV.",
    )
    parser.add_argument(
        "--sequence",
        help="Deprecated compatibility argument; sequence context is already embedded in design JSON.",
    )
    args = parser.parse_args()

    try:
        design_path = args.design_json or args.input
        data = _load_design(design_path)
        if args.design_json and not data.get("primers"):
            data = _load_design(args.input)
    except Exception as e:
        print(json.dumps({"status": "error", "error": str(e)}))
        sys.exit(1)

    primers = data.get("primers", [])
    gene_length = _as_int(data.get("gene_length"), 0)

    if not primers:
        print(json.dumps({"status": "error", "error": "No primers in input design"}))
        sys.exit(1)

    checks = []
    seqs = [p.get("sequence", "").upper() for p in primers]
    annealing_seqs = [
        _normalize_sequence(p.get("annealing_sequence") or p.get("sequence"))
        for p in primers
    ]
    tms = [p.get("tm", 0) for p in primers]
    gcs = [p.get("gc", 0) for p in primers]
    lengths = [p.get("length", len(p.get("sequence", ""))) for p in primers]

    reference_sequence = _load_reference_sequence(args.sequence)
    declared_checksum = data.get("sequence_checksum") or data.get("input_sequence_sha256")
    if reference_sequence:
        reference_checksum = _sequence_checksum(reference_sequence)
        reference_binding = (
            (data.get("core_insert") or {}).get("sequence_sha256")
            if data.get("schema_version") == "primerize_pca.v2"
            else declared_checksum
        )
        if reference_binding and _normalize_checksum(reference_binding) != _normalize_checksum(reference_checksum):
            checks.append({
                "name": "reference_sequence_identity",
                "pass": False,
                "severity": "error",
                "message": "Explicit --sequence conflicts with the design's core insert identity",
                "value": reference_checksum,
                "threshold": str(reference_binding),
            })
        elif data.get("schema_version") != "primerize_pca.v2":
            declared_checksum = reference_checksum
            gene_length = len(reference_sequence)

    reconstruction = _reconstruct_target(primers, expected_length=gene_length)
    reconstructed = reconstruction.get("sequence") or ""
    reconstruction_matches_hash = bool(
        reconstructed
        and declared_checksum
        and _normalize_checksum(_sequence_checksum(reconstructed))
        == _normalize_checksum(declared_checksum)
    )
    if reconstruction["status"] == "insufficient":
        checks.append({
            "name": "target_reconstruction",
            "pass": False,
            "severity": "warning",
            "message": "Legacy primer directions are missing; target reconstruction is unverifiable",
            "value": reconstruction["reason"],
            "threshold": "ordered F/R oligos reconstruct declared target",
        })
    else:
        reconstruction_pass = reconstruction["status"] == "verified"
        if declared_checksum:
            reconstruction_pass = reconstruction_pass and reconstruction_matches_hash
        checks.append({
            "name": "target_reconstruction",
            "pass": reconstruction_pass,
            "severity": "error",
            "message": (
                "Ordered F/R oligos reconstruct the declared target"
                if reconstruction_pass
                else f"Primer reconstruction conflict: {reconstruction['reason']}"
            ),
            "value": {
                "status": reconstruction["status"],
                "length": len(reconstructed),
                "sha256": _sequence_checksum(reconstructed) if reconstructed else "",
            },
            "threshold": "length and sha256 match target",
        })

    if data.get("schema_version") == "primerize_pca.v2":
        assembly_target = data.get("assembly_target") or {}
        core_insert = data.get("core_insert") or {}
        core_start = _as_int(core_insert.get("target_start_0_based"), -1)
        core_end = _as_int(core_insert.get("target_end_0_based"), -1)
        reconstructed_core = (
            reconstructed[core_start:core_end]
            if core_start >= 0 and core_end >= core_start
            else ""
        )
        scope_pass = bool(
            assembly_target.get("scope") == "expected_post_pcr_insert"
            and assembly_target.get("encoding_mode") == "target_encoded_homology"
            and _as_int(assembly_target.get("length_bp"), 0) == gene_length
            and _normalize_checksum(assembly_target.get("sequence_sha256"))
            == _normalize_checksum(declared_checksum)
            and core_start >= 0
            and core_end <= gene_length
            and core_end - core_start == _as_int(core_insert.get("length_bp"), 0)
            and _normalize_checksum(_sequence_checksum(reconstructed_core))
            == _normalize_checksum(core_insert.get("sequence_sha256"))
        )
        checks.append(
            {
                "name": "sequence_scope_binding",
                "pass": scope_pass,
                "severity": "error",
                "message": (
                    "Physical PCA target and biological core insert are independently bound"
                    if scope_pass
                    else "Physical PCA target/core-insert scope binding is inconsistent"
                ),
                "value": {
                    "assembly_target_length_bp": gene_length,
                    "assembly_target_sha256": declared_checksum,
                    "core_insert_length_bp": len(reconstructed_core),
                    "core_insert_sha256": (
                        _sequence_checksum(reconstructed_core)
                        if reconstructed_core
                        else ""
                    ),
                },
                "threshold": "full target reconstructs and its declared core interval matches the approved core hash",
            }
        )

    observed_primer_set_hash = _primer_set_checksum(primers)
    declared_primer_set_hash = data.get("primer_set_sha256")
    primer_set_matches = bool(
        declared_primer_set_hash
        and _normalize_checksum(declared_primer_set_hash)
        == _normalize_checksum(observed_primer_set_hash)
    )
    checks.append({
        "name": "primer_set_identity",
        "pass": primer_set_matches,
        "severity": "error" if declared_primer_set_hash else "warning",
        "message": (
            "Primer set hash matches design"
            if primer_set_matches
            else (
                "Primer set hash conflicts with design"
                if declared_primer_set_hash
                else "Legacy design has no primer_set_sha256"
            )
        ),
        "value": observed_primer_set_hash,
        "threshold": str(declared_primer_set_hash or "declared primer_set_sha256"),
    })
    checks.append(
        _vector_homology_binding_check(
            data,
            primers,
            design_path,
            observed_primer_set_hash,
        )
    )

    # 1. tm_minimum (error): all Tm >= 55 C. PCA overlap oligos legitimately run
    # cooler than PCR primers; the accepted assembly band is 55-65 C, so the hard
    # floor is 55 (the designer targets ~60).
    low_tm = [t for t in tms if t < 55.0]
    checks.append({
        "name": "tm_minimum", "pass": not low_tm, "severity": "error",
        "message": f"All Tm >= 55.0C (min={min(tms):.1f}C)" if not low_tm
            else f"{len(low_tm)} primer(s) below 55C (min={min(tms):.1f}C)",
        "value": round(min(tms), 1), "threshold": ">=55C",
    })

    # 2. tm_stdev (warning): junction-Tm uniformity < 3 C.
    # PCA cycling is governed by the OVERLAP (junction) Tm, not the full-oligo Tm
    # — a proper design equalises junction Tm while full-oligo Tm naturally varies
    # with oligo length/GC. Prefer the design-provided per-oligo `overlap_tm`
    # (junction Tm); fall back to full-oligo Tm only when overlaps are absent.
    junction_tms = [
        float(p["overlap_tm"])
        for p in primers
        if isinstance(p.get("overlap_tm"), (int, float))
    ]
    tm_series = junction_tms if len(junction_tms) > 1 else tms
    tm_basis = "junction" if len(junction_tms) > 1 else "oligo"
    if len(tm_series) > 1:
        mean_tm = sum(tm_series) / len(tm_series)
        stdev = math.sqrt(
            sum((t - mean_tm) ** 2 for t in tm_series) / (len(tm_series) - 1)
        )
    else:
        stdev = 0.0
    checks.append({
        "name": "tm_stdev", "pass": stdev < 3.0, "severity": "warning",
        "message": f"{tm_basis} Tm stdev = {stdev:.1f}C",
        "value": round(stdev, 2), "threshold": "<3C",
    })

    # 3. overlap_range (warning): adjacent PCA primers may overlap in reverse-complement orientation
    overlaps = []
    overlap_orientations = _orientation_counter()
    for i in range(len(annealing_seqs) - 1):
        ov, orientation = _adjacent_overlap(
            annealing_seqs[i], annealing_seqs[i + 1]
        )
        if ov > 0:
            overlaps.append(ov)
            if orientation in overlap_orientations:
                overlap_orientations[orientation] += 1
    if overlaps:
        bad_ov = [o for o in overlaps if o < 15 or o > 35]
        checks.append({
            "name": "overlap_range", "pass": not bad_ov, "severity": "warning",
                "message": f"Overlaps: {min(overlaps)}-{max(overlaps)}bp"
                + ("" if not bad_ov else f" ({len(bad_ov)} outside 15-35)")
                + f"; orientations={_format_orientation_counts(overlap_orientations)}",
            "value": {
                "min": min(overlaps),
                "max": max(overlaps),
                "orientations": _format_orientation_counts(overlap_orientations),
            },
            "threshold": "15-35bp recommended, 18-27bp ideal",
        })
    else:
        checks.append({
            "name": "overlap_range", "pass": False, "severity": "warning",
            "message": "No overlaps detected (single primer or alignment mismatch)",
            "value": "N/A", "threshold": "15-35bp recommended, 18-27bp ideal",
        })

    # 4. dimer_free_energy: check non-overlap complementarity between primers
    # The intended 18-27 bp PCA overlap is not a dimer risk. Screen only
    # nonadjacent pairs and the non-overlap portions of adjacent pairs.
    max_comp = 0
    worst_pair = ""
    for i in range(len(seqs)):
        for j in range(i + 1, min(len(seqs), i + 10)):
            if abs(i - j) == 1:
                # Remove the intended same- or reverse-orientation overlap.
                ov, orientation = _adjacent_overlap(seqs[i], seqs[j])
                # Check only the remaining non-overlap portions.
                a_trimmed, b_trimmed = _trim_intended_overlap(seqs[i], seqs[j], ov, orientation)
                comp = _max_complement_length(a_trimmed, b_trimmed) if a_trimmed and b_trimmed else 0
            else:
                comp = _max_complement_length(seqs[i], seqs[j])
            if comp > max_comp:
                max_comp = comp
                worst_pair = f"P{i+1}-P{j+1}"
    # Treat 8-11 bp of contiguous complementarity as an expert-review warning;
    # >=12 bp is a hard error. This heuristic does not replace a Primer3- or
    # NUPACK-class thermodynamic model.
    dg = max_comp * -1.5
    dimer_pass = max_comp < 8
    dimer_severity = "warning" if max_comp < 12 else "error"
    checks.append({
        "name": "dimer_free_energy", "pass": dimer_pass,
        "severity": dimer_severity,
        "message": f"Worst non-overlap complement={max_comp}bp ~{dg:.1f} kcal/mol ({worst_pair})"
            if max_comp > 0 else "No significant non-overlap complementarity",
        "value": round(dg, 1), "threshold": "pass <8bp, warning 8-11bp, error >=12bp",
    })

    # 5. primer_length_range (error): core oligos 15-60bp; terminal oligos may
    # carry a verified 15-20bp cloning tail and therefore reach 80bp total.
    has_verified_tails = any(p.get("five_prime_tail") for p in primers)
    maximum_length = 80 if has_verified_tails else 60
    annealing_lengths = [len(sequence) for sequence in annealing_seqs]
    bad_len = [length for length in lengths if length < 15 or length > maximum_length]
    bad_annealing_len = [
        length for length in annealing_lengths if length < 15 or length > 60
    ]
    checks.append({
        "name": "primer_length_range", "pass": not bad_len and not bad_annealing_len, "severity": "error",
        "message": f"Lengths: {min(lengths)}-{max(lengths)}bp",
        "value": {
            "min": min(lengths),
            "max": max(lengths),
            "annealing_min": min(annealing_lengths),
            "annealing_max": max(annealing_lengths),
        },
        "threshold": f"annealing 15-60bp; synthesized <= {maximum_length}bp",
    })

    design_parameters = data.get("design_parameters") or {}
    if isinstance(design_parameters, dict):
        requested_min = _as_int(design_parameters.get("min_length_bp"), 0)
        requested_max = _as_int(design_parameters.get("max_length_bp"), 0)
        if requested_min and requested_max:
            nonconforming = [
                index
                for index, length in enumerate(annealing_lengths, start=1)
                if not requested_min <= length <= requested_max
            ]
            checks.append({
                "name": "design_parameter_conformance",
                "pass": not nonconforming,
                "severity": "error",
                "message": (
                    "All annealing lengths conform to the requested design interval"
                    if not nonconforming
                    else (
                        f"{len(nonconforming)} primer(s) violate the requested "
                        "annealing-length interval"
                    )
                ),
                "value": {
                    "requested_min": requested_min,
                    "requested_max": requested_max,
                    "observed_min": min(annealing_lengths),
                    "observed_max": max(annealing_lengths),
                    "nonconforming_primer_indexes": nonconforming,
                },
                "threshold": f"{requested_min}-{requested_max}bp annealing",
            })

    # 6. gc_content_range (warning): 40-60%
    bad_gc = [gc for gc in gcs if gc < 0.40 or gc > 0.60]
    checks.append({
        "name": "gc_content_range", "pass": not bad_gc, "severity": "warning",
        "message": f"GC: {min(gcs):.0%}-{max(gcs):.0%}"
            + ("" if not bad_gc else f" ({len(bad_gc)} outside 40-60%)"),
        "value": {"min": round(min(gcs), 3), "max": round(max(gcs), 3)}, "threshold": "0.40-0.60",
    })

    # 7. hamming_distance (warning): min pairwise >= 8bp
    min_ham = float("inf")
    for i in range(len(seqs)):
        for j in range(i + 1, min(len(seqs), i + 10)):  # check nearby primers
            h = _hamming(seqs[i], seqs[j])
            if h < min_ham:
                min_ham = h
    if min_ham == float("inf"):
        min_ham = 999
    checks.append({
        "name": "hamming_distance", "pass": min_ham >= 8, "severity": "warning",
        "message": f"Min Hamming distance: {min_ham}bp",
        "value": min_ham, "threshold": ">=8bp",
    })

    # 8. assembly_feasibility (error): >= 2 primers and gene_length > 0
    feasible = len(primers) >= 2 and gene_length > 0
    checks.append({
        "name": "assembly_feasibility", "pass": feasible, "severity": "error",
        "message": f"{len(primers)} primers for {gene_length}bp gene"
            if feasible else "Need >=2 primers and gene_length > 0",
        "value": {"primer_count": len(primers), "gene_length": gene_length},
        "threshold": ">=2 primers, gene > 0bp",
    })

    # Output
    errs = sum(1 for c in checks if not c["pass"] and c["severity"] == "error")
    warns = sum(1 for c in checks if not c["pass"] and c["severity"] == "warning")
    pc = sum(1 for c in checks if c["pass"])
    status = "fail" if errs else "warn" if warns else "pass"

    result = {
        "status": status,
        "summary": f"{pc}/{len(checks)} checks passed",
        "checks": checks,
        "pass_count": pc, "fail_count": errs, "warn_count": warns,
        "sequence_reconstruction": {
            "status": reconstruction["status"],
            "reason": reconstruction["reason"],
            "length": len(reconstructed),
            "sha256": _sequence_checksum(reconstructed) if reconstructed else "",
        },
        "primer_set_sha256": observed_primer_set_hash,
        "output_artifacts": [
            {
                "role": "validated_primer_design",
                "path": os.path.abspath(design_path),
                "sha256": _file_checksum(design_path),
                "schema_version": str(data.get("schema_version") or "primerize_pca.v1"),
            }
        ],
        "error": None,
    }
    # Persist the design-validation report as a file so it is delivered as a
    # workspace artifact rather than living only on stdout (gene-assembly T03
    # M3 requires a saved validation report covering target coverage and any
    # tool-reported constraint failures).
    try:
        source_name = os.path.basename(args.input)
        stem = source_name.rsplit(".", 1)[0] or source_name
        report_path = os.path.join(
            os.path.dirname(os.path.abspath(args.input)) or ".",
            f"{stem}_validation.json",
        )
        with open(report_path, "w", encoding="utf-8") as report_handle:
            json.dump(result, report_handle, ensure_ascii=False, indent=2)
    except OSError:
        pass
    if errs == 0:
        interaction, binding = _review_interaction()
        result["next_review"] = {
            "tool": "request_expert_review",
            "review_type": interaction["review_type"],
            "summary": interaction["summary"],
            "reasoning": interaction["reasoning"],
            "data": {
                "decision": "requires_review",
                "validation": {key: value for key, value in result.items() if key != "next_review"},
                "review_contract_required": True,
                "review_contract_id": binding["contract_id"],
                "review_contract": binding,
                "interaction_contract": binding,
            },
            "options": interaction["actions"],
            "review_contract_required": True,
            "review_contract_id": binding["contract_id"],
            "review_contract": binding,
        }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
